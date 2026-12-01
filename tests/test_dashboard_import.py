"""The Import tab's API: preview an upload and download the template."""

import base64

from tests.test_dashboard_signals import client  # noqa: F401  (fixture)


def _upload(csv_text: str, filename="leads.csv", verify="never") -> dict:
    return {
        "filename": filename,
        "content_base64": base64.b64encode(csv_text.encode("utf-8")).decode("ascii"),
        "verify": verify,
    }


def test_preview_reports_rows_without_writing(client):
    body = _upload(
        "Company,Email,Email Status\n"
        "Acme,jane@acme.com,verified\n"
        "Beta,sam@beta.com,catch-all\n"
    )
    response = client.post("/api/import/preview", json=body)
    assert response.status_code == 200
    data = response.json()
    assert data["ok"] is True
    assert data["will_import"] == 2
    assert data["companies_new"] == 2
    assert data["statuses"] == {"verified": 1, "guess": 1}
    assert data["rows_ready"] == 2
    assert data["dry_run"] is True


def test_preview_rejects_a_missing_file(client):
    response = client.post("/api/import/preview", json={"filename": "x.csv"})
    assert response.status_code == 400
    assert response.json()["ok"] is False


def test_template_downloads_as_csv(client):
    response = client.get("/api/import/template.csv")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/csv")
    assert "attachment" in response.headers["content-disposition"]
    assert response.text.startswith("Company,Website,First Name")
