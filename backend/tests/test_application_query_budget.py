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


@pytest.mark.demo
def test_list_and_client_summary_project_only_latest_score(client, session, login):
    from creditdss.models import Application, ScoringResult
    candidate = (session.query(Application).join(ScoringResult, ScoringResult.application_id == Application.id)
                 .order_by(Application.id.desc()).first())
    old = (session.query(ScoringResult).filter_by(application_id=candidate.id)
           .order_by(ScoringResult.id.desc()).first())
    # Technical fixture: new result has a different class and bulky immutable
    # history; only the newest summary and its explanation should be visible.
    new_class = "E" if old.risk_class != "E" else "A"
    latest = ScoringResult(application_id=candidate.id, risk_class=new_class, pd=.91, score=333., pdn=.35,
                           recommendation="reject", stop_factors=[], factors=[{"label":"Fixture latest", "bin":"latest", "effect":"risk_up"}],
                           features={"fixture":"x"*10000}, evaluation_snapshot={"fixture":"y"*10000})
    session.add(latest); session.commit()
    headers = login("head")
    captured = []
    def collect(conn, cursor, statement, params, context, many):
        if statement.lstrip().upper().startswith("SELECT"):
            captured.append(statement.lower())
    event.listen(db.engine(), "before_cursor_execute", collect)
    try:
        r = client.get("/api/applications", headers=headers, params={"q":candidate.number,"risk_class":new_class})
        assert r.status_code == 200 and r.json()["total"] == 1, r.text
        item=r.json()["items"][0]
        assert item["id"] == candidate.id and item["pd"] == .91 and item["score"] == 333 and item["risk_class"] == new_class
        assert client.get("/api/applications", headers=headers, params={"q":candidate.number,"risk_class":old.risk_class}).json()["total"] == 0
        c = client.get(f"/api/clients/{candidate.client_id}", headers=headers)
        assert c.status_code == 200, c.text
        item2=next(row for row in c.json()["applications"] if row["id"]==candidate.id)
        assert item2 == item
    finally:
        event.remove(db.engine(), "before_cursor_execute", collect)
    list_queries = [q for q in captured if "scoring_results" in q and "scoring_results.stop_factors" in q]
    assert list_queries and all("evaluation_snapshot" not in q and "scoring_results.features" not in q and "policy_snapshot" not in q for q in list_queries)
