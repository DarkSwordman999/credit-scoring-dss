"""Public HTTP-level check for explicit cursor paging + audited full report."""
from datetime import date

from test_applications import create


def _table(payload):
    return next(t for t in payload["tables"] if t["title"] == "Заявки")


def test_report_detail_cursor_opt_in_and_default_complete(client, login):
    for _ in range(5):
        create(client, login, client={"last_name": "PRIVACYFIXTURE"})
    h = login("head")
    params = {"date_from": date.today().isoformat(), "date_to": date.today().isoformat()}
    full = client.get("/api/reports/applications", params=params, headers=h)
    assert full.status_code == 200 and len(_table(full.json())["rows"]) == 5
    assert "next_cursor" not in _table(full.json()) and "PRIVACYFIXTURE" not in full.text
    rows = []
    cursor_params = {"detail_limit": 2}
    for _ in range(3):
        page = client.get("/api/reports/applications", params={**params, **cursor_params}, headers=h)
        assert page.status_code == 200, page.text
        details = _table(page.json())
        assert details["total_rows"] == 5
        assert page.json()["summary"] == full.json()["summary"]
        rows.extend(details["rows"])
        cursor = details["next_cursor"]
        if cursor is None:
            break
        cursor_params.update({"detail_after_at": cursor["created_at"], "detail_after_id": cursor["id"]})
    assert rows == _table(full.json())["rows"] and cursor is None
    # Explicit paging never creates a silent limit for workbook/PDF or other reports.
    for extra in ({"detail_limit": 2, "format": "xlsx"}, {"detail_after_id": 1},
                  {"detail_limit": 2, "detail_after_at": date.today().isoformat()+"T00:00:00Z",
                   "detail_after_id": 1}, {"detail_limit": 2, "detail_after_at": date.today().isoformat()}):
        assert client.get("/api/reports/applications", params={**params, **extra}, headers=h).status_code == 422
    assert client.get("/api/reports/decisions", params={**params, "detail_limit": 2}, headers=h).status_code == 422
    # Head's explicit full paged preview retains auditing and correlation.
    opened = client.get("/api/reports/applications", params={**params, "detail_limit": 2, "full_data": True}, headers=h)
    assert opened.status_code == 200 and opened.headers.get("X-Export-ID")
    assert "PRIVACYFIXTURE" in opened.text
    assert client.get("/api/reports/applications", params={**params, "detail_limit": 2, "full_data": True},
                      headers=login("analyst")).status_code == 403
