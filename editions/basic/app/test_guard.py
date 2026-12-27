"""Функциональный тест транзакции; не обучающие данные."""
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from threading import Barrier
import sqlite3

import db
from app import app


def test_active_application_guard(tmp_path, monkeypatch):
    file = tmp_path / "basic.db"
    db.create_tables(file)
    with db.connect(file) as s:
        s.execute("INSERT INTO products(name,min_amount,max_amount,min_term,max_term,rate) VALUES ('Тест',1000,1000000,1,60,15)")
    monkeypatch.setitem(app.config, "DATABASE", str(file))
    form = {"product_id":"1", "amount":"100000", "term":"12", "income":"100000", "experience":"36",
            "birth_date":"1985-01-01", "last_name":"Тест", "first_name":"Тест", "middle_name":"",
            "passport_series":"7012", "passport_number":"123456", "phone":"+70000000000",
            "consent":"on", "payments":"0"}
    gate = Barrier(2)
    def submit(_):
        with app.test_client() as c:
            with c.session_transaction() as sess:
                sess["user"] = "admin"
            gate.wait(timeout=10)
            return c.post("/new", data=form).status_code
    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(submit, range(2))) == [302, 409]
    with db.connect(file) as s:
        assert s.execute("SELECT COUNT(*) FROM applications").fetchone()[0] == 1
        assert s.execute("SELECT COUNT(*) FROM clients").fetchone()[0] == 1
        s.execute("UPDATE applications SET status='rejected'")
    with app.test_client() as c:
        with c.session_transaction() as sess:
            sess["user"] = "admin"
        assert c.post("/new", data=form).status_code == 302
    with db.connect(file) as s:
        assert s.execute("SELECT COUNT(*) FROM applications").fetchone()[0] == 2
