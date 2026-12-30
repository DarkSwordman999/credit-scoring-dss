from datetime import date
from pathlib import Path
import sqlite3

import db
import logic
from app import app
from terms import validate_terms

PRODUCT = dict(min_amount=10500, max_amount=20000, min_term=6, max_term=36, rate=10)
ANKETA = dict(age=40, term=12, amount=10500, income=120000, experience=120, payments=0,
              max_dpd=0, current_dpd=0, inquiries=0, history_months=120)


def test_basic_same_grid_invariant_and_reason():
    r = logic.evaluate(ANKETA, PRODUCT)
    assert r["risk_class"] == "A" and r["recommendation"] == "reject"
    assert r["rec_amount"] is r["rec_rate"] is None and "пересечении" in r["recommendation_reason"]
    r = logic.evaluate(dict(ANKETA, amount=12345.67), PRODUCT)
    assert r["recommendation"] == "approve" and r["rec_amount"] == 12000
    assert validate_terms(dict(PRODUCT, base_rate=PRODUCT["rate"]), r["rec_amount"], ANKETA["term"], r["rec_rate"],
                          requested_amount=12345.67, require_grid=True) is None


def _logged_client(file, monkeypatch):
    monkeypatch.setitem(app.config, "DATABASE", str(file))
    c = app.test_client()
    with c.session_transaction() as sess:
        sess["user"] = "admin"
    return c


def test_basic_persists_reason_and_rejects_bad_product(tmp_path, monkeypatch):
    file = tmp_path / "basic.db"
    db.create_tables(file)
    with db.connect(file) as s:
        s.execute("INSERT INTO products(name,min_amount,max_amount,min_term,max_term,rate) VALUES ('Тест',10500,20000,6,36,10)")
    c = _logged_client(file, monkeypatch)
    form = {"product_id":"1", "amount":"10500", "term":"12", "income":"120000", "experience":"120",
            "birth_date":f"{date.today().year-40}-01-01", "last_name":"Тест", "first_name":"Тест", "middle_name":"",
            "passport_series":"7012", "passport_number":"123456", "phone":"+70000000000", "consent":"on",
            "payments":"0", "history_months":"120"}
    r = c.post("/new", data=form, follow_redirects=True)
    assert r.status_code == 200 and "пересечении" in r.get_data(as_text=True)
    with db.connect(file) as s:
        row = s.execute("SELECT recommendation,rec_amount,recommendation_reason FROM applications").fetchone()
        assert row["recommendation"] == "reject" and row["rec_amount"] is None
        assert row["recommendation_reason"]
    for name, low, high, rate in (("no grid","10500","10999.99","10"),("bad rate","1000","20000","100"),
                                  ("nonfinite","1000","20000","nan")):
        r = c.post("/products", data={"name":name,"min_amount":low,"max_amount":high,"min_term":6,"max_term":36,"rate":rate}, follow_redirects=True)
        assert r.status_code == 200
    with db.connect(file) as s:
        assert s.execute("SELECT COUNT(*) FROM products").fetchone()[0] == 1


def test_existing_basic_database_migration_retains_rows(tmp_path):
    file = tmp_path / "old.db"
    old = Path(db.SCHEMA).read_text(encoding="utf-8")
    old = "\n".join(line for line in old.splitlines() if "recommendation_reason" not in line)
    with sqlite3.connect(file) as s:
        s.executescript(old)
        s.execute("INSERT INTO products(name,min_amount,max_amount,min_term,max_term,rate) VALUES ('Тест',1000,20000,6,36,10)")
        s.execute("INSERT INTO clients(last_name,first_name,birth_date,passport) VALUES ('Тест','Тест','1980-01-01','7012 123456')")
        s.execute("INSERT INTO applications(client_id,product_id,created_at,amount,term,income,experience,pdn,recommendation,status) VALUES (1,1,'2026-01-01',10000,12,120000,60,.2,'reject','rejected')")
    db.create_tables(file)
    db.create_tables(file)  # idempotent
    with db.connect(file) as s:
        row = s.execute("SELECT id,amount,status,recommendation_reason FROM applications").fetchone()
        assert tuple(row) == (1,10000.0,"rejected",None)


def test_basic_direct_evaluation_invalid_request_fails_closed():
    for patch in ({"term": 0}, {"term": 37}, {"term": 12.5}, {"amount": 10000}, {"amount": float("nan")}):
        r = logic.evaluate(dict(ANKETA, **patch), PRODUCT)
        assert r["recommendation"] == "reject" and r["recommendation_reason"]
        assert r["rec_amount"] is r["rec_rate"] is r["pdn"] is r["pd"] is None
        assert r["stop_factor"] is None
