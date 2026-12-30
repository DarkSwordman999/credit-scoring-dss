"""Regression: page length must not trigger one query per applicant."""
import pytest
from sqlalchemy import event

from creditdss import db


@pytest.mark.demo
@pytest.mark.parametrize("role", ["head", "analyst", "officer"])
def test_application_page_query_count_and_role_view(client, login, role):
    headers = login(role)
    captured = []
    def collect(conn, cursor, statement, params, context, many):
        if statement.lstrip().upper().startswith("SELECT"):
            captured.append(statement)
    event.listen(db.engine(), "before_cursor_execute", collect)
    try:
        small = client.get("/api/applications", headers=headers, params={"size": 1})
        small_count = len(captured)
        captured.clear()
        large = client.get("/api/applications", headers=headers, params={"size": 100})
        large_count = len(captured)
    finally:
        event.remove(db.engine(), "before_cursor_execute", collect)
    assert small.status_code == large.status_code == 200
    a, b = small.json(), large.json()
    assert a["total"] == b["total"] >= 100
    assert len(b["items"]) == 100
    assert a["items"][0] == b["items"][0]
    assert small_count == large_count == 6, (small_count, large_count)
    if role == "analyst":
        assert all("***" in item["client"] for item in b["items"])
        assert all(item["reason"] in ("", "***") for item in b["items"])
