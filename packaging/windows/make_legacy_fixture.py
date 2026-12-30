"""Create a disposable old-schema test fixture (no production data, no ML)."""
from datetime import date, datetime
import argparse
from contextlib import chdir
import hashlib
import json
import os
from pathlib import Path
import tempfile
import zipfile

LEGACY_PASSWORD = "Fixture-Legacy-2026"  # intentionally public test-only credential
LEGACY_LOGIN = "fixture_legacy_officer"
DOCUMENT_NAME = "1" * 32 + ".pdf"
DOCUMENT = b"%PDF-1.4\ncontrolled legacy attachment fixture\n%%EOF\n"


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("output", type=Path, help="new ZIP file, never overwrite")
    args = p.parse_args()
    output = args.output.resolve()
    if output.exists() or not output.parent.is_dir():
        p.error("new output in existing fixture directory required")
    with tempfile.TemporaryDirectory(prefix="creditdss-old-fixture-") as temp, chdir(temp):
        root = Path(temp)  # never load a working checkout's .env
        for key in list(os.environ):
            if key.upper().startswith("CREDITDSS_"):
                os.environ.pop(key)
        os.environ["CREDITDSS_ENVIRONMENT"] = "development"
        os.environ["CREDITDSS_DATA_DIR"] = str(root / "data")
        from alembic import command
        from alembic.script import ScriptDirectory
        from sqlalchemy import MetaData, create_engine
        from creditdss import migrate
        from creditdss.security import hash_password

        documents = root / "data" / "documents"
        documents.mkdir(parents=True)
        db_path = root / "data" / "creditdss.db"
        url = f"sqlite:///{db_path.as_posix()}"
        cfg = migrate.alembic_config(url)
        head = ScriptDirectory.from_config(cfg).get_current_head()
        command.upgrade(cfg, "0005")  # actual additive migration history, not fake schema stamp
        eng = create_engine(url)
        m = MetaData()
        m.reflect(eng)
        stamp = datetime(2026, 1, 1, 12, 0)
        with eng.begin() as conn:
            conn.execute(m.tables["users"].insert(), [
                dict(id=41, login=LEGACY_LOGIN, full_name="Проверочный специалист", role="credit_officer",
                     active=True, password_hash=hash_password(LEGACY_PASSWORD), created_at=stamp),
                dict(id=42, login="fixture_legacy_reviewer", full_name="Проверочный сотрудник", role="underwriter",
                     active=True, password_hash=hash_password(LEGACY_PASSWORD), created_at=stamp)])
            conn.execute(m.tables["clients"].insert(), dict(id=31, last_name="ИсторическаяПроверка", first_name="Тест",
                middle_name="", birth_date=date(1985, 1, 1), passport_series="0000", passport_number="000001",
                passport_issued=date(2010, 1, 1), citizenship="РФ", reg_address="Тестовая фикстура", phone="", email="", created_at=stamp))
            conn.execute(m.tables["employments"].insert(), dict(id=32, client_id=31, employment_type="employee",
                employer="Fixture", position="Fixture", experience_months=60, income_confirmed=120000, created_at=stamp))
            conn.execute(m.tables["products"].insert(), dict(id=1, name="Тестовый старый продукт", min_amount=10000,
                max_amount=500000, min_term=3, max_term=60, base_rate=15.0, active=True))
            conn.execute(m.tables["applications"].insert(), dict(id=43, number="FIXTURE-WIN-000043", client_id=31,
                product_id=1, employment_id=32, amount=125000, term_months=24, purpose="Тест старой схемы", channel="office",
                marital_status="single", dependents=0, education="higher", housing="own", status="rejected", officer_id=41,
                created_at=stamp, registered_at=stamp, decided_at=stamp, updated_at=stamp))
            conn.execute(m.tables["scoring_results"].insert(), dict(id=44, application_id=43, created_at=stamp,
                pd=.25, score=400, risk_class="E", pdn=.2, stop_factors=[], factors=[], features={}, recommendation="reject",
                fallback=True, duration_ms=0))
            conn.execute(m.tables["decisions"].insert(), dict(id=45, application_id=43, user_id=42, stage="underwriter",
                recommendation="reject", outcome="reject", comment="Исторический тест", created_at=stamp))
            conn.execute(m.tables["documents"].insert(), dict(id=46, application_id=43, kind="Тестовый документ",
                filename="Диагностика.pdf", content_type="application/pdf", size=len(DOCUMENT), stored_name=DOCUMENT_NAME,
                uploaded_by=41, uploaded_at=stamp))
            conn.execute(m.tables["audit_log"].insert(), dict(id=47, created_at=stamp, user_id=41, user_login=LEGACY_LOGIN,
                action="Проверка старого аудита", entity="application", entity_id="FIXTURE-WIN-000043", changes={}))
        eng.dispose()
        (documents / DOCUMENT_NAME).write_bytes(DOCUMENT)
        metadata = {"fixture_only": True, "source_schema": "0005", "expected_head": head, "application_id": 43,
                    "number": "FIXTURE-WIN-000043", "amount": 125000, "status": "rejected", "score_id": 44,
                    "decision_id": 45, "document_id": 46, "stored_name": DOCUMENT_NAME,
                    "document_sha256": hashlib.sha256(DOCUMENT).hexdigest(), "audit_id": 47,
                    "db_sha256": hashlib.sha256(db_path.read_bytes()).hexdigest()}
        with zipfile.ZipFile(output, "x", compression=zipfile.ZIP_DEFLATED) as z:
            z.write(db_path, "data/creditdss.db")
            z.write(documents / DOCUMENT_NAME, f"data/documents/{DOCUMENT_NAME}")
            z.writestr("metadata.json", json.dumps(metadata, ensure_ascii=False, sort_keys=True))
        print(f"Disposable fixture from schema 0005 to {head}: {output.name}")


if __name__ == "__main__":
    main()
