"""Import leads from an Excel workbook or CSV into Harvey's pipeline.

The importer is deliberately just a front door to the same stages Harvey
already runs: it writes companies and prospects into SQLite, and the next
heartbeat profiles their websites, writes the sequence, stages it in the
Outbox and handles the replies. Nothing in the pipeline is bypassed.

Only addresses Harvey can deliver to are written as ``verified``/``risky``;
everything else stays ``guess``/``invalid`` and is never emailed. A spreadsheet
may carry its own ``email_status`` column (trusted when present), and anything
missing is checked with the verifier already configured in ``.env``.
"""

from __future__ import annotations

import asyncio
import csv
import io
import json
import logging
import re
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from collections import Counter
from dataclasses import dataclass, field, replace
from pathlib import Path
from urllib.parse import urlparse

from harvey.models.company import Company
from harvey.models.prospect import COMPANY_INBOX_SOURCE, Prospect
from harvey.state import FREE_MAIL_DOMAINS, WRITABLE_EMAIL_STATUSES

logger = logging.getLogger("harvey.lead_import")

MAX_FILE_BYTES = 10 * 1024 * 1024
MAX_ROWS = 5000
MAX_VERIFY = 500
VERIFY_CONCURRENCY = 5
SAMPLE_ROWS = 5
ERROR_ROWS = 20

# A warmup/pipeline status column is not an email verdict; only these words
# count when the spreadsheet supplies its own email status.
# Keys are already normalised the same way _normalise() does it: lower case,
# punctuation collapsed to single spaces. "Catch-all" therefore arrives here
# as "catch all".
STATUS_WORDS = {
    "verified": "verified", "safe": "verified", "valid": "verified",
    "deliverable": "verified", "ok": "verified", "yes": "verified",
    "true": "verified", "1": "verified",
    "risky": "risky", "catch all": "risky", "catchall": "risky",
    "accept all": "risky", "acceptall": "risky",
    "guess": "guess", "unknown": "guess", "unverified": "guess",
    "pending": "guess", "not verified": "guess",
    "invalid": "invalid", "bad": "invalid", "undeliverable": "invalid",
    "bounced": "invalid", "bounce": "invalid", "disposable": "invalid",
    "spam trap": "invalid", "spamtrap": "invalid", "do not mail": "invalid",
}

GENERIC_INBOXES = {
    "info", "hello", "hi", "contact", "contacts", "support", "help",
    "sales", "team", "office", "admin", "administrator", "orders",
    "billing", "accounts", "accounting", "marketing", "service",
    "services", "enquiries", "inquiries", "inquiry", "mail",
    "email", "shop", "store", "care", "customercare", "customerservice",
    "press", "media", "partners", "partnerships", "jobs", "careers",
}

SOCIAL_HOSTS = {
    "linkedin.com", "www.linkedin.com", "facebook.com", "www.facebook.com",
    "instagram.com", "www.instagram.com", "twitter.com", "x.com",
    "www.twitter.com", "tiktok.com", "www.tiktok.com", "youtube.com",
    "www.youtube.com", "linktr.ee", "www.linktr.ee",
}

_HEADER_ALIASES: dict[str, tuple[str, ...]] = {
    "company": (
        "company", "company name", "business", "business name", "brand",
        "brand name", "organization", "organisation", "org", "account",
        "account name", "employer",
    ),
    "website": (
        "website", "web site", "site", "url", "company website", "web",
        "homepage", "company url", "website url",
    ),
    "domain": ("domain", "company domain", "email domain", "website domain"),
    "first_name": ("first name", "firstname", "given name", "first"),
    "last_name": ("last name", "lastname", "surname", "family name", "last"),
    "full_name": (
        "full name", "contact name", "contact", "name", "person",
        "person name", "lead name",
    ),
    "title": (
        "title", "job title", "role", "job role", "position", "designation",
    ),
    "email": (
        "email", "email address", "e-mail", "e-mail address", "work email",
        "business email", "email id", "mail", "direct email",
    ),
    "email_status": (
        "email status", "email verification", "verification",
        "verification status", "email verified", "verified",
    ),
    "linkedin_url": (
        "linkedin", "linkedin url", "linkedin profile", "linkedin profile url",
        "linkedin link",
    ),
    "location": (
        "location", "city", "state", "country", "address", "region", "hq",
        "headquarters", "based in",
    ),
    "industry": ("industry", "sector", "niche", "category", "vertical"),
    "company_size": (
        "company size", "employees", "employee count", "headcount", "size",
        "number of employees",
    ),
    "phone": ("phone", "phone number", "telephone", "mobile", "cell", "whatsapp"),
    "notes": (
        "notes", "note", "comments", "comment", "personalization",
        "personalization notes", "research notes", "remarks",
    ),
    "company_description": (
        "company description", "company about", "about company", "description",
        "about",
    ),
}

# Longest aliases first, so "company size" isn't mistaken for "company".
_ALIAS_LOOKUP: list[tuple[str, str]] = sorted(
    ((alias, canonical) for canonical, aliases in _HEADER_ALIASES.items()
     for alias in aliases),
    key=lambda pair: len(pair[0]),
    reverse=True,
)
_SINGLE_GENERIC_WORDS = {"company", "email", "name", "title", "status",
                         "size", "web", "url", "site", "role", "contact",
                         "business", "brand", "organization", "organisation",
                         "account", "person", "about"}


class LeadImportError(Exception):
    """A file Harvey cannot read, or a sheet without the columns it needs."""


@dataclass
class LeadRow:
    line: int
    company: str = ""
    domain: str = ""
    website: str = ""
    company_description: str = ""
    first_name: str = ""
    last_name: str = ""
    title: str = ""
    email: str = ""
    email_status: str = ""
    linkedin_url: str = ""
    location: str = ""
    industry: str = ""
    company_size: str = ""
    phone: str = ""
    notes: str = ""
    is_inbox: bool = False
    problem: str = ""


@dataclass
class ParsedFile:
    filename: str
    sheet: str
    sheets: list[str]
    headers: list[str]
    mapping: dict[str, str]          # canonical field -> source header
    rows: list[LeadRow] = field(default_factory=list)
    problems: list[dict] = field(default_factory=list)
    unmapped: list[str] = field(default_factory=list)


def _normalise(value: str) -> str:
    value = (value or "").replace("&", " and ")
    value = re.sub(r"[^A-Za-z0-9]+", " ", value.lower())
    return " ".join(value.split())


def _map_headers(headers: list[str]) -> tuple[dict[str, int], dict[str, str], list[str]]:
    """Map canonical fields to column indexes.

    Exact aliases win; then a header containing all words of a multi-word
    alias (so "Email Address (Work)" still maps to email). Single generic
    words only match exactly, which keeps "Company Size" away from company
    and "First Name" away from full_name.
    """
    indexes: dict[str, int] = {}
    names: dict[str, str] = {}
    used: set[int] = set()
    normalised = [_normalise(h) for h in headers]

    for alias, canonical in _ALIAS_LOOKUP:
        if canonical in indexes:
            continue
        for i, header in enumerate(normalised):
            if i in used or not header:
                continue
            if header == alias:
                indexes[canonical] = i
                names[canonical] = headers[i]
                used.add(i)
                break

    for alias, canonical in _ALIAS_LOOKUP:
        if canonical in indexes:
            continue
        words = set(alias.split())
        if len(words) < 2 or alias in _SINGLE_GENERIC_WORDS:
            continue
        for i, header in enumerate(normalised):
            if i in used or not header:
                continue
            if words.issubset(set(header.split())):
                indexes[canonical] = i
                names[canonical] = headers[i]
                used.add(i)
                break

    unmapped = [h for i, h in enumerate(headers) if i not in used and normalised[i]]
    return indexes, names, unmapped


def _cell(row: list[str], indexes: dict[str, int], field: str) -> str:
    idx = indexes.get(field)
    if idx is None or idx >= len(row):
        return ""
    return (row[idx] or "").strip()


def _clean_website(value: str) -> tuple[str, str]:
    """Return (website, domain) from a website or domain cell."""
    raw = (value or "").strip()
    if not raw:
        return "", ""
    if "://" not in raw:
        raw = "https://" + raw
    try:
        parsed = urlparse(raw)
    except ValueError:
        return "", ""
    host = (parsed.hostname or "").strip().lower().strip(".")
    if host.startswith("www."):
        host = host[4:]
    if not host or "." not in host:
        return "", ""
    if host in SOCIAL_HOSTS or any(host.endswith("." + s) for s in SOCIAL_HOSTS):
        return "", ""
    if _looks_like_free_mail(host):
        return "", ""
    return raw, host


def _looks_like_free_mail(host: str) -> bool:
    host = (host or "").lower().strip(".")
    return host in FREE_MAIL_DOMAINS or any(
        host.endswith("." + d) for d in FREE_MAIL_DOMAINS)


def _domain_from_email(email: str) -> str:
    domain = (email or "").partition("@")[2].strip().lower().strip(".")
    return "" if _looks_like_free_mail(domain) else domain


def _company_from_domain(domain: str) -> str:
    parts = [p for p in (domain or "").lower().split(".") if p]
    if not parts:
        return ""
    label = parts[-2] if len(parts) > 1 else parts[0]
    if label in {"co", "com", "org", "net", "ac", "gov"} and len(parts) > 2:
        label = parts[-3]
    name = re.sub(r"[-_]+", " ", label).strip()
    return " ".join(word.capitalize() for word in name.split())


def _split_name(full: str) -> tuple[str, str]:
    full = " ".join((full or "").split())
    if not full:
        return "", ""
    if "," in full:
        last, _, first = full.partition(",")
        return first.strip(), last.strip()
    parts = full.split()
    if len(parts) == 1:
        return parts[0], ""
    return parts[0], " ".join(parts[1:])


def _name_from_email(email: str) -> tuple[str, str]:
    local = (email or "").partition("@")[0].lower().split("+", 1)[0]
    if not local or local in GENERIC_INBOXES:
        return "", ""
    if not re.search(r"[._-]", local):
        return "", ""
    parts = [p for p in re.split(r"[._-]+", local) if p and not p.isdigit()]
    if not parts:
        return "", ""
    if len(parts) == 1:
        return parts[0].capitalize(), ""
    return parts[0].capitalize(), " ".join(p.capitalize() for p in parts[1:])


def _status(value: str) -> str:
    key = _normalise(value)
    return STATUS_WORDS.get(key, "")


def _inbox_email(email: str) -> bool:
    local = (email or "").partition("@")[0].split("+", 1)[0]
    return local.strip().lower() in GENERIC_INBOXES


def _external_id(company: str, domain: str, location: str) -> str:
    if domain:
        return ""
    slug = re.sub(r"[^a-z0-9]+", "-", (company or "").lower()).strip("-")
    place = re.sub(r"[^a-z0-9]+", "-", (location or "").lower()).strip("-")
    return f"import:{slug or 'company'}:{place or 'unknown'}"


def _build_row(
    line: int,
    raw: list[str],
    indexes: dict[str, int],
) -> LeadRow:
    row = LeadRow(line=line)
    row.company = _cell(raw, indexes, "company")
    row.website, row.domain = _clean_website(_cell(raw, indexes, "website"))
    supplied_domain = _cell(raw, indexes, "domain")
    if supplied_domain:
        _, supplied = _clean_website(supplied_domain)
        if supplied:
            row.domain = supplied
            if not row.website:
                row.website = f"https://{supplied}"
    row.company_description = _cell(raw, indexes, "company_description")
    row.first_name = _cell(raw, indexes, "first_name")
    row.last_name = _cell(raw, indexes, "last_name")
    full_name = _cell(raw, indexes, "full_name")
    if full_name and not (row.first_name or row.last_name):
        row.first_name, row.last_name = _split_name(full_name)
    row.title = _cell(raw, indexes, "title")
    row.email = _cell(raw, indexes, "email").strip().lower()
    row.email_status = _status(_cell(raw, indexes, "email_status"))
    row.linkedin_url = _cell(raw, indexes, "linkedin_url")
    row.location = _cell(raw, indexes, "location")
    row.industry = _cell(raw, indexes, "industry")
    row.company_size = _cell(raw, indexes, "company_size")
    row.phone = _cell(raw, indexes, "phone")
    row.notes = _cell(raw, indexes, "notes")

    if not row.email:
        row.problem = "no email address"
        return row
    if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", row.email):
        row.problem = "invalid email address"
        return row

    if not row.domain:
        row.domain = _domain_from_email(row.email)
        if row.domain:
            row.website = f"https://{row.domain}"
    if not row.company:
        row.company = _company_from_domain(row.domain)
    if not row.company:
        row.problem = "no company name (and no domain to derive one)"
        return row

    # Infer a name from a human-looking address before deciding whether this
    # is a company inbox. Otherwise "jane@acme.com" with no name column would
    # be filed as "the team" at Acme.
    if not row.first_name and not row.last_name:
        row.first_name, row.last_name = _name_from_email(row.email)

    row.is_inbox = _inbox_email(row.email) or not (row.first_name or row.last_name)
    if row.is_inbox:
        row.first_name = ""
        row.last_name = ""
        # A role address has no person's title; "Team" keeps the greeting
        # honest even when the sheet put a job title in the same row.
        row.title = "Team"
        if not row.company:
            row.company = "the team"
    return row


# ── Reading the file ──────────────────────────────────────────────────


def _decode_text(data: bytes) -> str:
    for encoding in ("utf-8-sig", "utf-16", "cp1252", "latin-1"):
        try:
            return data.decode(encoding)
        except (UnicodeDecodeError, LookupError):
            continue
    return data.decode("utf-8", errors="replace")


def _read_csv(data: bytes) -> list[list[str]]:
    text = _decode_text(data)
    if not text.strip():
        return []
    sample = text[:8192]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",;\t|")
    except csv.Error:
        dialect = csv.excel
    return [row for row in csv.reader(io.StringIO(text), dialect)
            if any((cell or "").strip() for cell in row)]


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _col_index(ref: str) -> int:
    letters = "".join(ch for ch in (ref or "") if ch.isalpha())
    if not letters:
        return -1
    index = 0
    for ch in letters.upper():
        index = index * 26 + (ord(ch) - 64)
    return index - 1


def _shared_strings(zf: zipfile.ZipFile) -> list[str]:
    try:
        raw = zf.read("xl/sharedStrings.xml")
    except KeyError:
        return []
    root = ET.fromstring(raw)
    values: list[str] = []
    for si in root:
        if _local(si.tag) != "si":
            continue
        values.append("".join(_local_text(t) for t in si.iter()
                              if _local(t.tag) == "t"))
    return values


def _local_text(node: ET.Element) -> str:
    return node.text or ""


def _workbook_sheets(zf: zipfile.ZipFile) -> list[tuple[str, str, str]]:
    """Return (name, target, state) for every sheet, in workbook order."""
    try:
        workbook = ET.fromstring(zf.read("xl/workbook.xml"))
        rels_raw = zf.read("xl/_rels/workbook.xml.rels")
    except KeyError as e:
        raise LeadImportError("This workbook has no readable sheet data.") from e

    rels: dict[str, str] = {}
    for rel in ET.fromstring(rels_raw):
        rid = rel.attrib.get("Id") or rel.attrib.get("id") or ""
        target = rel.attrib.get("Target") or rel.attrib.get("target") or ""
        if rid:
            rels[rid] = target

    sheets: list[tuple[str, str, str]] = []
    for sheet in workbook.iter():
        if _local(sheet.tag) != "sheet":
            continue
        name = sheet.attrib.get("name") or ""
        state = sheet.attrib.get("state") or "visible"
        rid = ""
        for key, value in sheet.attrib.items():
            if _local(key) == "id":
                rid = value
                break
        target = rels.get(rid, "")
        if not target:
            continue
        if target.startswith("/"):
            target = target.lstrip("/")
        elif not target.startswith("xl/"):
            target = "xl/" + target
        target = target.replace("\\", "/")
        sheets.append((name, target, state))
    return sheets


def _read_xlsx(data: bytes, sheet: str = "") -> tuple[list[str], list[list[str]], str]:
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as e:
        raise LeadImportError(
            "That file isn't a valid .xlsx workbook. Save it as .xlsx or .csv."
        ) from e

    with zf:
        sheets = _workbook_sheets(zf)
        if not sheets:
            raise LeadImportError("The workbook has no worksheets.")
        names = [name for name, _, _ in sheets]
        chosen = None
        if sheet:
            wanted = sheet.strip().lower()
            for entry in sheets:
                if entry[0].strip().lower() == wanted:
                    chosen = entry
                    break
            if chosen is None:
                raise LeadImportError(
                    f"Sheet {sheet!r} not found. This workbook has: {', '.join(names)}."
                )
        else:
            chosen = next((entry for entry in sheets if entry[2] == "visible"), sheets[0])
        name, target, _ = chosen
        try:
            raw = zf.read(target)
        except KeyError as e:
            raise LeadImportError(f"Sheet {name!r} has no readable data.") from e
        strings = _shared_strings(zf)

        root = ET.fromstring(raw)
        rows: list[list[str]] = []
        for row in root.iter():
            if _local(row.tag) != "row":
                continue
            values: dict[int, str] = {}
            for cell in row:
                if _local(cell.tag) != "c":
                    continue
                ref = cell.attrib.get("r") or ""
                col = _col_index(ref)
                if col < 0:
                    col = len(values)
                ctype = (cell.attrib.get("t") or "").lower()
                value = ""
                for child in cell:
                    tag = _local(child.tag)
                    if tag == "v":
                        value = child.text or ""
                    elif tag == "is":
                        value = "".join(_local_text(t) for t in child.iter()
                                        if _local(t.tag) == "t")
                if ctype == "s":
                    try:
                        value = strings[int(value)]
                    except (ValueError, IndexError):
                        value = ""
                elif ctype == "b":
                    value = "TRUE" if value.strip() == "1" else "FALSE"
                values[col] = (value or "").strip()
            if any((value or "").strip() for value in values.values()):
                width = max(values) + 1
                rows.append([values.get(i, "") for i in range(width)])
        return names, rows, name


def _pick_header(rows: list[list[str]]) -> tuple[list[str], list[list[str]], int]:
    """Find the header row, tolerating a title row above it.

    Returns the headers, the data rows below it, and the 1-based line number
    of the header (so a problem can point at the spreadsheet row a person
    would actually see in Excel).
    """
    candidates = [(i, row) for i, row in enumerate(rows[:12])
                  if any((cell or "").strip() for cell in row)]
    if not candidates:
        raise LeadImportError("The file is empty.")

    best_index, best_score = candidates[0][0], -1
    for index, row in candidates:
        normalised = {_normalise(cell) for cell in row if (cell or "").strip()}
        score = 0
        for alias, _ in _ALIAS_LOOKUP:
            if alias in normalised:
                score += 2 if " " in alias else 1
        if score > best_score:
            best_index, best_score = index, score
    if best_score < 2:
        best_index = candidates[0][0]

    headers = [(cell or "").strip() for cell in rows[best_index]]
    while headers and not headers[-1]:
        headers.pop()
    body = rows[best_index + 1:]
    return headers, body, best_index + 1


def _parse(data: bytes, filename: str, sheet: str = "",
           max_bytes: int = MAX_FILE_BYTES) -> ParsedFile:
    if len(data) > max_bytes:
        raise LeadImportError(
            f"That file is larger than {max_bytes // (1024 * 1024)} MB. "
            "Split it, or import a CSV."
        )
    suffix = Path(filename or "").suffix.lower()
    if suffix in {".xlsx", ".xlsm"}:
        names, raw_rows, chosen = _read_xlsx(data, sheet)
    elif suffix in {".csv", ".tsv", ".txt"}:
        names, chosen = [], "CSV"
        raw_rows = _read_csv(data)
    elif suffix == ".xls":
        raise LeadImportError(
            "Old .xls workbooks aren't supported. Open it in Excel and save as "
            ".xlsx or .csv, then import again."
        )
    else:
        raise LeadImportError("Use an .xlsx or .csv file.")

    if not raw_rows:
        raise LeadImportError("The file has no data rows.")

    headers, body, header_line = _pick_header(raw_rows)
    if not headers:
        raise LeadImportError("The file has no header row.")

    indexes, mapping, unmapped = _map_headers(headers)
    if "company" not in indexes and "website" not in indexes and "domain" not in indexes:
        raise LeadImportError(
            "No company or website column found. Add a column named "
            "'Company' or 'Website'."
        )
    if "email" not in indexes:
        raise LeadImportError(
            "No email column found. Add a column named 'Email' (one lead per row)."
        )

    if len(body) > MAX_ROWS:
        raise LeadImportError(
            f"The file has {len(body)} data rows; the limit is {MAX_ROWS}. "
            "Split it into smaller files."
        )

    parsed = ParsedFile(
        filename=Path(filename or "import").name,
        sheet=chosen,
        sheets=names,
        headers=headers,
        mapping=mapping,
        unmapped=unmapped,
    )
    seen_emails: set[str] = set()
    seen_linkedins: set[str] = set()
    for offset, raw in enumerate(body, start=header_line + 1):
        if not any((cell or "").strip() for cell in raw):
            continue  # blank spacer row, not a lead
        row = _build_row(offset, raw, indexes)
        if not row.problem and row.email in seen_emails:
            row.problem = "duplicate email in this file"
        if not row.problem and row.linkedin_url:
            linkedin = row.linkedin_url.strip().lower()
            if linkedin in seen_linkedins:
                row.problem = "duplicate LinkedIn URL in this file"
        if not row.problem:
            seen_emails.add(row.email)
            if row.linkedin_url:
                seen_linkedins.add(row.linkedin_url.strip().lower())
        if row.problem:
            parsed.problems.append({"line": row.line, "reason": row.problem,
                                    "email": row.email, "company": row.company})
        else:
            parsed.rows.append(row)
    return parsed


def read_table(data: bytes, filename: str, sheet: str = "",
               max_bytes: int = MAX_FILE_BYTES) -> ParsedFile:
    """Parse a workbook/CSV without touching the database."""
    return _parse(data, filename, sheet, max_bytes=max_bytes)


# ── Verification ──────────────────────────────────────────────────────


async def check_verifier(env) -> dict:
    """What the spreadsheet's blank statuses will be checked with.

    Reoon's balance is read without spending a credit, so the dashboard can
    say "0 credits" before an import that would otherwise leave everyone a
    guess. ZeroBounce/Hunter are reported as configured; their credit
    endpoints differ enough that guessing would be worse than saying nothing.
    """
    reoon = (getattr(env, "reoon_api_key", "") or "").strip()
    zerobounce = (getattr(env, "zerobounce_api_key", "") or "").strip()
    hunter = (getattr(env, "hunter_api_key", "") or "").strip()
    if reoon:
        # urllib, not httpx: httpx logs the full request URL at INFO, and this
        # URL carries the API key. The balance endpoint itself is free.
        def _balance() -> dict:
            query = urllib.parse.urlencode({"key": reoon})
            url = ("https://emailverifier.reoon.com/api/v1/"
                   f"check-account-balance/?{query}")
            with urllib.request.urlopen(url, timeout=6) as response:
                return json.loads(response.read().decode("utf-8"))

        try:
            data = await asyncio.to_thread(_balance)
            remaining = (int(data.get("remaining_daily_credits") or 0)
                         + int(data.get("remaining_instant_credits") or 0))
            return {"provider": "reoon", "remaining": remaining,
                    "status": data.get("api_status") or "unknown"}
        except (OSError, ValueError, TypeError):
            pass
        return {"provider": "reoon", "remaining": None, "status": "unknown"}
    if zerobounce:
        return {"provider": "zerobounce", "remaining": None, "status": "configured"}
    if hunter:
        return {"provider": "hunter", "remaining": None, "status": "configured"}
    return {"provider": "", "remaining": 0, "status": "missing"}


def _risky_allowed(config) -> bool:
    """Whether the sender may deliver to catch-all (``risky``) addresses."""
    email = getattr(getattr(config, "channels", None), "email", None)
    return bool(getattr(email, "send_to_risky", False))


def _hold_risky(rows: list[LeadRow], config) -> int:
    """Keep catch-alls out of the Writer when sending to them is disabled.

    ``guess`` is the honest label: the address exists but is not deliverable
    under the current settings, so it is stored and never emailed. The count
    is reported so the import doesn't silently lose them.
    """
    if _risky_allowed(config):
        return 0
    held = 0
    for row in rows:
        if row.email_status == "risky":
            row.email_status = "guess"
            held += 1
    return held


async def _verify_rows(rows: list[LeadRow], env, limit: int) -> None:
    """Fill in email_status for rows that need a verdict, in place."""
    from harvey.integrations.email_finder import verify_published_address

    pending = [row for row in rows if not row.email_status][:max(0, limit)]
    if not pending:
        return
    sem = asyncio.Semaphore(VERIFY_CONCURRENCY)

    async def one(row: LeadRow):
        async with sem:
            try:
                return await verify_published_address(row.email, env)
            except Exception as e:  # a verifier outage is not an import failure
                logger.warning("import: verification failed for %s: %s", row.email, e)
                return "guess"

    results = await asyncio.gather(*(one(row) for row in pending))
    for row, verdict in zip(pending, results):
        row.email_status = verdict or "guess"


# ── Reporting and writing ─────────────────────────────────────────────


def _summary(parsed: ParsedFile, dry_run: bool) -> dict:
    statuses = Counter(row.email_status or "to verify" for row in parsed.rows)
    return {
        "ok": True,
        "dry_run": dry_run,
        "filename": parsed.filename,
        "sheet": parsed.sheet,
        "sheets": parsed.sheets,
        "headers": parsed.headers,
        "mapping": parsed.mapping,
        "unmapped_headers": parsed.unmapped,
        "rows_read": len(parsed.rows) + len(parsed.problems),
        "rows_ready": len(parsed.rows),
        "rows_skipped": len(parsed.problems),
        "problems": parsed.problems[:ERROR_ROWS],
        "statuses": dict(statuses),
        "sample": [
            {"company": r.company, "contact": f"{r.first_name} {r.last_name}".strip()
             or "the team", "title": r.title, "email": r.email,
             "email_status": r.email_status or "to verify"}
            for r in parsed.rows[:SAMPLE_ROWS]
        ],
    }


async def preview_import(
    data: bytes,
    filename: str,
    sheet: str = "",
    verify: str = "missing",
    state=None,
    env=None,
    config=None,
    max_bytes: int = MAX_FILE_BYTES,
) -> dict:
    """Parse and check a file without writing or spending verifier credits."""
    if verify not in {"missing", "always", "never"}:
        raise LeadImportError("verify must be one of: missing, always, never.")
    parsed = _parse(data, filename, sheet, max_bytes=max_bytes)
    if verify == "never":
        # Show the statuses the import would actually write.
        for row in parsed.rows:
            row.email_status = row.email_status or "guess"

    if state is not None and parsed.rows:
        emails = [r.email for r in parsed.rows]
        on_file = await state.existing_prospect_emails(emails)
        linkedins = [r.linkedin_url for r in parsed.rows if r.linkedin_url]
        on_linkedin = await state.existing_prospect_linkedins(linkedins)
        fresh_rows = [
            r for r in parsed.rows
            if r.email not in on_file
            and not (r.linkedin_url
                     and r.linkedin_url.strip().lower() in on_linkedin)
        ]
    else:
        fresh_rows = list(parsed.rows)

    risky_held = 0
    if not _risky_allowed(config):
        risky_held = sum(1 for r in fresh_rows if r.email_status == "risky")
        for row in parsed.rows:
            if row.email_status == "risky":
                row.email_status = "guess"
    report = _summary(replace(parsed, rows=fresh_rows), dry_run=True)
    report["rows_read"] = len(parsed.rows) + len(parsed.problems)
    report["verify"] = verify
    report["risky_held"] = risky_held
    report["verifier"] = await check_verifier(env) if env is not None else None
    report["duplicates_in_db"] = len(parsed.rows) - len(fresh_rows)
    report["will_import"] = len(fresh_rows)
    report["to_verify"] = (
        len(fresh_rows) if verify == "always"
        else sum(1 for r in fresh_rows if not r.email_status)
    )

    domains = [r.domain for r in fresh_rows if r.domain]
    external_ids = [_external_id(r.company, r.domain, r.location)
                    for r in fresh_rows]
    if state is not None and fresh_rows:
        existing_domains = await state.existing_company_domains(domains)
        existing_external = await state.existing_company_external_ids(external_ids)
        existing_keys = set(existing_domains) | set(existing_external)
        seen: set[str] = set()
        new_companies = 0
        for row in fresh_rows:
            key = row.domain or _external_id(row.company, row.domain, row.location)
            if key and key not in existing_keys and key not in seen:
                new_companies += 1
            seen.add(key)
        report["companies_new"] = new_companies
        report["companies_existing"] = len(seen) - new_companies
    else:
        report["companies_new"] = len({r.domain or _external_id(
            r.company, r.domain, r.location) for r in fresh_rows})
        report["companies_existing"] = 0

    warnings: list[str] = []
    if parsed.unmapped:
        warnings.append(
            "Unrecognised columns were ignored: " + ", ".join(parsed.unmapped[:8]))
    if verify == "always":
        warnings.append(
            "Every address will be re-checked; the spreadsheet's Email Status "
            "column will be ignored.")
    if report.get("risky_held"):
        warnings.append(
            f"{report['risky_held']} catch-all address(es) will be held as guess "
            "because send_to_risky is off; they will not be emailed. Turn it on "
            "in Settings if you want Harvey to send to them.")
    if report["to_verify"] and report.get("verifier"):
        verifier = report["verifier"]
        if verifier.get("status") == "missing":
            warnings.append(
                "No email verifier is configured. Addresses without a status "
                "column will import as guess and won't be emailed.")
        elif verifier.get("remaining") == 0:
            warnings.append(
                f"The {verifier.get('provider')} verifier has 0 credits. "
                "Addresses without a status column will import as guess. "
                "Top it up, or add an Email Status column.")
    if report.get("duplicates_in_db"):
        warnings.append(
            f"{report['duplicates_in_db']} row(s) are already in Harvey (same "
            "email or LinkedIn URL) and will be skipped.")
    if report["to_verify"] > MAX_VERIFY:
        warnings.append(
            f"One import checks at most {MAX_VERIFY} addresses. The other "
            f"{report['to_verify'] - MAX_VERIFY} will import as guess; split "
            "the file to verify all of them.")
    report["warnings"] = warnings
    return report


async def import_leads(
    data: bytes,
    filename: str,
    sheet: str = "",
    verify: str = "missing",
    source: str = "",
    max_verify: int = MAX_VERIFY,
    max_bytes: int = MAX_FILE_BYTES,
    state=None,
    env=None,
    config=None,
) -> dict:
    """Write a workbook/CSV into companies and prospects.

    ``verify``: "missing" (check only rows without a status column), "always"
    (check every address) or "never" (trust the sheet; blanks become guess).
    """
    if state is None:
        from harvey.state import StateManager
        state = StateManager()
        await state.init_db()
    if env is None:
        from harvey.config import load_env
        env = load_env()

    parsed = _parse(data, filename, sheet, max_bytes=max_bytes)
    if verify not in {"missing", "always", "never"}:
        raise LeadImportError("verify must be one of: missing, always, never.")

    # Dedup before verifying: a duplicate address costs a credit to check and
    # is then thrown away. LinkedIn is a second unique key in the schema.
    emails = [r.email for r in parsed.rows]
    on_file = await state.existing_prospect_emails(emails)
    linkedins = [r.linkedin_url for r in parsed.rows if r.linkedin_url]
    on_linkedin = await state.existing_prospect_linkedins(linkedins)
    fresh_rows = [
        r for r in parsed.rows
        if r.email not in on_file
        and not (r.linkedin_url and r.linkedin_url.strip().lower() in on_linkedin)
    ]
    duplicates = len(parsed.rows) - len(fresh_rows)

    verification_limited = 0
    if verify == "always":
        for row in fresh_rows:
            row.email_status = ""
        verification_limited = max(0, len(fresh_rows) - max_verify)
        await _verify_rows(fresh_rows, env, max_verify)
    elif verify == "missing":
        missing = [r for r in fresh_rows if not r.email_status]
        verification_limited = max(0, len(missing) - max_verify)
        if missing:
            await _verify_rows(missing, env, max_verify)
    else:  # never
        for row in fresh_rows:
            row.email_status = row.email_status or "guess"

    risky_held = _hold_risky(fresh_rows, config)

    source = (source or "").strip() or (
        "import:excel" if Path(parsed.filename).suffix.lower() in {".xlsx", ".xlsm"}
        else "import:csv")

    domains = [r.domain for r in fresh_rows if r.domain]
    existing_domains = await state.existing_company_domains(domains)
    external_ids = [_external_id(r.company, r.domain, r.location)
                    for r in fresh_rows]
    existing_external = await state.existing_company_external_ids(external_ids)
    existing_keys = set(existing_domains) | set(existing_external)

    run_id = await state.start_run(
        "import", provider=source,
        params={"file": parsed.filename, "sheet": parsed.sheet,
                "verify": verify, "rows": len(fresh_rows)},
    )

    companies: dict[str, str] = {}
    created_companies = existing_companies = created_prospects = 0
    statuses: Counter = Counter()
    errors: list[str] = []

    for row in fresh_rows:
        key = row.domain or _external_id(row.company, row.domain, row.location)
        company_id = companies.get(key)
        if not company_id:
            try:
                company = Company(
                    name=row.company,
                    domain=row.domain,
                    website=row.website,
                    description=row.company_description,
                    industry=row.industry,
                    company_size=row.company_size,
                    location=row.location,
                    phone=row.phone,
                    source=source,
                    source_url=parsed.filename,
                    external_id=_external_id(row.company, row.domain, row.location),
                )
                was_existing = key in existing_keys
                company_id = await state.add_company(company)
                companies[key] = company_id
                if was_existing:
                    existing_companies += 1
                else:
                    created_companies += 1
                    existing_keys.add(key)
                # The user chose this lead. The US-brand filter must never
                # delete a company that came in through an import.
                await state.set_setting(f"imported_company:{company_id}",
                                        parsed.filename)
            except Exception as e:
                errors.append(f"line {row.line}: could not save company: {e}")
                continue

        prospect = Prospect(
            company_id=company_id,
            first_name=row.first_name,
            last_name=row.last_name,
            email=row.email,
            email_verified=row.email_status == "verified",
            email_status=row.email_status or "guess",
            phone=row.phone,
            linkedin_url=row.linkedin_url,
            title=row.title or ("Team" if row.is_inbox else ""),
            source=COMPANY_INBOX_SOURCE if row.is_inbox else source,
            source_url=parsed.filename,
            status="new",
            score=50,
            personalization_notes=row.notes,
            company=row.company,
            industry=row.industry,
            company_size=row.company_size,
        )
        try:
            await state.add_prospect(prospect)
            created_prospects += 1
            statuses[prospect.email_status] += 1
        except Exception as e:
            errors.append(f"line {row.line}: could not save {row.email}: {e}")

    await state.finish_run(run_id, "completed" if not errors else "completed_with_errors",
                           records=created_prospects, error="; ".join(errors[:3]))
    details = {
        "file": parsed.filename,
        "companies_new": created_companies,
        "companies_existing": existing_companies,
        "prospects": created_prospects,
        "duplicates": duplicates,
        "risky_held": risky_held,
        "statuses": dict(statuses),
    }
    await state.log_action(action_type="import", agent="import", details=details)
    logger.info("Import %s: %s", parsed.filename, details)

    report = _summary(parsed, dry_run=False)
    report["rows_ready"] = len(fresh_rows)
    report.update({
        "companies_new": created_companies,
        "companies_existing": existing_companies,
        "prospects_created": created_prospects,
        "duplicates_in_db": duplicates,
        "statuses": dict(statuses),
        "errors": errors[:ERROR_ROWS],
        "writable": sum(statuses[s] for s in WRITABLE_EMAIL_STATUSES),
        "verification_limited": verification_limited,
        "risky_held": risky_held,
        "source": source,
        "run_id": run_id,
    })
    report["warnings"] = []
    if risky_held:
        report["warnings"].append(
            f"{risky_held} catch-all address(es) were held as guess because "
            "send_to_risky is off; they will not be emailed.")
    if verification_limited:
        report["warnings"].append(
            f"{verification_limited} address(es) were left unchecked because one "
            f"import verifies at most {max_verify}; they imported as guess and "
            "won't be emailed. Re-import them in a smaller file to verify.")
    report["message"] = (
        f"Imported {created_prospects} contact(s) from {parsed.filename}. "
        f"{report['writable']} have a deliverable email; the Writer picks them "
        "up on the next heartbeat."
    )
    return report


def template_csv() -> str:
    """A blank, import-ready sheet with the columns Harvey understands."""
    headers = [
        "Company", "Website", "First Name", "Last Name", "Title", "Email",
        "Email Status", "LinkedIn URL", "Location", "Industry",
        "Company Size", "Notes",
    ]
    sample = [
        "Acme Inc", "https://acme.com", "Jane", "Doe", "Founder",
        "jane@acme.com", "verified", "https://linkedin.com/in/janedoe",
        "Austin, TX", "D2C skincare", "20", "Sells vegan skincare online",
    ]
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(headers)
    writer.writerow(sample)
    return buffer.getvalue()
