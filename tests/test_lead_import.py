"""The lead importer: parsing, dedup, verification policy and writing."""

import io
import zipfile
from types import SimpleNamespace
from xml.sax.saxutils import escape

import pytest
import pytest_asyncio

from harvey.lead_import import (
    import_leads, preview_import, read_table, template_csv,
)
from harvey.models.company import Company
from harvey.models.prospect import Prospect
from harvey.state import StateManager


@pytest_asyncio.fixture
async def state(tmp_path):
    sm = StateManager(str(tmp_path / "import.db"))
    await sm.init_db()
    return sm


def _config(send_to_risky=False):
    return SimpleNamespace(
        channels=SimpleNamespace(email=SimpleNamespace(send_to_risky=send_to_risky)))


def _csv(*rows):
    buffer = io.StringIO()
    import csv
    writer = csv.writer(buffer)
    for row in rows:
        writer.writerow(row)
    return buffer.getvalue().encode("utf-8")


def _xlsx(rows):
    """A minimal .xlsx with inline strings, enough for the stdlib reader."""
    def cell(ref, value):
        if value == "":
            return ""
        return (f'<c r="{ref}" t="inlineStr"><is><t>{escape(str(value))}'
                "</t></is></c>")

    def col(i):
        name = ""
        i += 1
        while i:
            i, rem = divmod(i - 1, 26)
            name = chr(65 + rem) + name
        return name

    sheet_rows = []
    for r, row in enumerate(rows, start=1):
        cells = "".join(cell(f"{col(c)}{r}", value)
                        for c, value in enumerate(row))
        sheet_rows.append(f'<row r="{r}">{cells}</row>')
    sheet = ('<?xml version="1.0" encoding="UTF-8"?>'
             '<worksheet xmlns="http://schemas.openxmlformats.org/'
             'spreadsheetml/2006/main"><sheetData>'
             + "".join(sheet_rows) + "</sheetData></worksheet>")
    workbook = ('<?xml version="1.0" encoding="UTF-8"?>'
                '<workbook xmlns="http://schemas.openxmlformats.org/'
                'spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/'
                'officeDocument/2006/relationships"><sheets>'
                '<sheet name="Leads" sheetId="1" r:id="rId1"/>'
                "</sheets></workbook>")
    rels = ('<?xml version="1.0" encoding="UTF-8"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/'
            'relationships"><Relationship Id="rId1" Type="http://schemas.'
            'openxmlformats.org/officeDocument/2006/relationships/worksheet" '
            'Target="worksheets/sheet1.xml"/></Relationships>')
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as zf:
        zf.writestr("xl/workbook.xml", workbook)
        zf.writestr("xl/_rels/workbook.xml.rels", rels)
        zf.writestr("xl/worksheets/sheet1.xml", sheet)
    return out.getvalue()


def test_template_is_import_ready():
    text = template_csv()
    assert text.splitlines()[0].startswith("Company,Website,First Name")
    parsed = read_table(text.encode(), "template.csv")
    assert len(parsed.rows) == 1
    assert parsed.rows[0].email == "jane@acme.com"
    assert parsed.rows[0].email_status == "verified"


def test_csv_mapping_and_normalisation():
    data = _csv(
        ["Company Name", "Website URL", "Contact Name", "Job Title",
         "Email Address", "Verification Status", "LinkedIn Profile", "Notes"],
        ["Acme Inc", "acme.com", "Jane Doe", "Founder", "Jane@Acme.com",
         "Catch-all", "https://linkedin.com/in/janedoe", "Met at expo"],
        ["Beta LLC", "https://beta.com", "", "", "hello@beta.com",
         "do_not_mail", "", ""],
        ["", "", "", "", "no-company@gmail.com", "verified", "", ""],
        ["", "", "", "", "not-an-email", "verified", "", ""],
        ["Gamma", "gamma.com", "Sam", "CEO", "sam@gamma.com", "verified", "", ""],
        ["Gamma duplicate", "gamma2.com", "Sam", "CEO", "sam@gamma.com",
         "verified", "", ""],
    )
    parsed = read_table(data, "leads.csv")

    assert [r.company for r in parsed.rows] == ["Acme Inc", "Beta LLC", "Gamma"]
    acme = parsed.rows[0]
    assert acme.email == "jane@acme.com"
    assert acme.email_status == "risky"
    assert acme.first_name == "Jane" and acme.last_name == "Doe"
    assert acme.notes == "Met at expo"
    assert parsed.rows[1].is_inbox
    assert parsed.rows[1].title == "Team"
    assert parsed.rows[1].email_status == "invalid"
    assert parsed.rows[2].company == "Gamma"

    reasons = " | ".join(p["reason"] for p in parsed.problems)
    assert "no company name" in reasons
    assert "invalid email address" in reasons
    assert "duplicate email in this file" in reasons


def test_name_from_email_and_generic_inbox():
    data = _csv(
        ["Company", "Email", "Email Status"],
        ["Acme", "jane.doe@acme.com", "verified"],
        ["Acme", "info@acme.com", "verified"],
        ["Acme", "sales@acme.com", "verified"],
    )
    parsed = read_table(data, "leads.csv")
    assert [r.is_inbox for r in parsed.rows] == [False, True, True]
    assert parsed.rows[0].first_name == "Jane"
    assert parsed.rows[1].title == "Team"


def test_xlsx_reads_first_visible_sheet():
    data = _xlsx([
        ["Company", "Website", "First Name", "Last Name", "Title", "Email",
         "Email Status"],
        ["Acme", "acme.com", "Jane", "Doe", "Founder", "jane@acme.com",
         "verified"],
    ])
    parsed = read_table(data, "leads.xlsx")
    assert parsed.sheet == "Leads"
    assert len(parsed.rows) == 1
    assert parsed.rows[0].company == "Acme"
    assert parsed.rows[0].email == "jane@acme.com"


@pytest.mark.asyncio
async def test_import_writes_companies_prospects_and_dedupes(state):
    data = _csv(
        ["Company", "Website", "First Name", "Last Name", "Title", "Email",
         "Email Status", "LinkedIn URL"],
        ["Acme", "acme.com", "Jane", "Doe", "Founder", "jane@acme.com",
         "verified", "https://linkedin.com/in/jane"],
        ["Acme", "acme.com", "John", "Roe", "CTO", "john@acme.com",
         "verified", ""],
        ["Beta", "beta.com", "Sam", "Lee", "Owner", "sam@beta.com",
         "risky", ""],
        ["Beta", "beta.com", "Ana", "Kim", "Owner", "ana@beta.com", "",
         ""],
    )
    report = await import_leads(
        data, "leads.csv", verify="never", state=state, env=SimpleNamespace(),
        config=_config(send_to_risky=False),
    )

    assert report["companies_new"] == 2
    assert report["prospects_created"] == 4
    assert report["statuses"] == {"verified": 2, "guess": 2}
    assert report["writable"] == 2
    assert report["risky_held"] == 1
    assert report["duplicates_in_db"] == 0

    imported = await state.get_prospect_by_email("sam@beta.com")
    assert imported is not None and imported.email_status == "guess"
    company = await state.get_company_by_domain("beta.com")
    assert company is not None
    assert await state.get_setting(f"imported_company:{company.id}") == "leads.csv"

    again = await import_leads(
        data, "leads.csv", verify="never", state=state, env=SimpleNamespace(),
        config=_config(send_to_risky=False),
    )
    assert again["prospects_created"] == 0
    assert again["duplicates_in_db"] == 4
    assert again["companies_new"] == 0


@pytest.mark.asyncio
async def test_import_verifies_only_missing_and_skips_duplicate_linkedin(
        state, monkeypatch):
    calls = []

    async def fake_verify(email, env=None):
        calls.append(email)
        return "verified"

    monkeypatch.setattr(
        "harvey.integrations.email_finder.verify_published_address", fake_verify)

    first = Prospect(first_name="Jane", last_name="Doe", title="Founder",
                     email="jane@acme.com", linkedin_url="https://linkedin.com/in/jane")
    await state.add_prospect(first)

    data = _csv(
        ["Company", "Website", "First Name", "Last Name", "Title", "Email",
         "Email Status", "LinkedIn URL"],
        ["Acme", "acme.com", "Jane", "Doe", "Founder", "jane@acme.com",
         "verified", "https://linkedin.com/in/jane"],
        ["Acme", "acme.com", "Ana", "Kim", "Founder", "ana@acme.com", "",
         "https://linkedin.com/in/ana"],
    )
    report = await import_leads(
        data, "leads.csv", verify="missing", state=state, env=SimpleNamespace(),
        config=_config(send_to_risky=True),
    )
    assert calls == ["ana@acme.com"]
    assert report["duplicates_in_db"] == 1
    assert report["prospects_created"] == 1
    assert report["statuses"] == {"verified": 1}


@pytest.mark.asyncio
async def test_preview_reports_policy_without_writing(state):
    data = _csv(
        ["Company", "Email", "Email Status"],
        ["Acme", "jane@acme.com", "verified"],
        ["Acme", "catch@acme.com", "catch-all"],
        ["Beta", "dup@acme.com", "verified"],
    )
    await state.add_prospect(Prospect(first_name="Dup", last_name="Row",
                                      title="Owner", email="dup@acme.com"))

    report = await preview_import(
        data, "leads.csv", verify="never", state=state,
        config=_config(send_to_risky=False),
    )
    assert report["ok"] is True
    assert report["will_import"] == 2
    assert report["duplicates_in_db"] == 1
    assert report["risky_held"] == 1
    assert report["statuses"] == {"verified": 1, "guess": 1}
    assert any("catch-all" in w for w in report["warnings"])
    assert await state.get_prospect_by_email("jane@acme.com") is None


@pytest.mark.asyncio
async def test_brand_filter_never_touches_imported_company(state, monkeypatch):
    from harvey import brand_filter

    imported = Company(name="Imported", domain="imported.com", website="https://imported.com")
    imported_id = await state.add_company(imported)
    await state.set_setting(f"imported_company:{imported_id}", "leads.csv")
    await state.add_company(Company(name="Ordinary", domain="ordinary.com",
                                    website="https://ordinary.com"))

    async def fetch_none(client, sem, url):
        return None

    monkeypatch.setattr(brand_filter, "_fetch", fetch_none)
    result = await brand_filter.filter_companies(state, None)

    domains = {r["domain"] for r in result["results"]}
    assert "imported.com" not in domains
    assert "ordinary.com" in domains
    assert result["removed"] == 1
