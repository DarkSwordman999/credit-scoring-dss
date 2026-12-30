"""Isolated engineering workload, NOT ML research and NOT real applicants.

Run from the repository root with backend dependencies installed:
  python backend/loadtest/report_scale_benchmark.py --counts 10000 100000 --output /tmp/report-scale.json

Optional PostgreSQL: explicitly use a local disposable test cluster, env
CREDITDSS_REPORT_SCALE_TEST_ADMIN_URL=postgresql+psycopg://...@127.0.0.1:PORT/postgres
and --postgresql. A uniquely named empty database is created and removed.
No application-configured database or remote authority is ever used.
"""
import argparse
import hashlib
import io
import json
import os
import platform
import statistics
import subprocess
import sys
import tempfile
import time
import types
import uuid
from datetime import date, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))
from sqlalchemy import create_engine, event, insert, text
from sqlalchemy.engine import make_url
from creditdss import db, migrate
from creditdss.config import get_settings
from creditdss.models import Application, Client, Decision, Employment, Loan, Product, ScoringResult, User
from creditdss.services import reports, xlsx, pdf
from openpyxl import load_workbook
from openpyxl.utils.datetime import from_excel, to_excel
from openpyxl.compat.strings import safe_string
from alembic import command

BASE = "e7cd161"
DAY = date(2024, 2, 29)
START = datetime(2024, 2, 29)
MODES = ("applications", "decisions", "portfolio", "pdf", "xlsx")


def _previous(name, base):
    path = f"backend/creditdss/services/{name}.py"
    code = subprocess.check_output(["git", "show", f"{base}:{path}"], cwd=ROOT)
    module = types.ModuleType(f"creditdss.services._before_{name}")
    module.__file__ = str(ROOT / path)
    exec(compile(code, module.__file__, "exec"), module.__dict__)
    return module


def _hash(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True, default=str, ensure_ascii=False,
                                     separators=(",", ":")).encode()).hexdigest()


def _normalized_cells(values):
    # OOXML may omit trailing empty cells, without displayed content changes.
    values = list(values)
    while values and values[-1][0] is None:
        values.pop()
    if values and values[0][0] == "Сформирован":
        values = [("Сформирован", "s"), ("<timestamp>", "s")]
    return [(int(v) if type(v) is float and v.is_integer() else v, kind) for v, kind in values]


def _xlsx_hash(data):
    book = load_workbook(io.BytesIO(data), read_only=True, data_only=False)
    h = hashlib.sha256()
    count = 0
    try:
        for sh in book:
            h.update((sh.title + "\n").encode())
            for row in sh.iter_rows():
                values = _normalized_cells((c.value, c.data_type) for c in row)
                h.update((_hash(values) + "\n").encode())
                count += 1
    finally:
        book.close()
    return h.hexdigest(), count


def _xlsx_reference_hash(rep):
    """Independent expected workbook cells computed from the old JSON report.

    This is used only when the old writer exceeds its measured time budget.
    It does not claim that a previous XLSX file was fully generated.
    """
    h = hashlib.sha256()
    count = 0
    def cell(v):
        if isinstance(v, str):
            return v, "s"
        if isinstance(v, datetime):
            return from_excel(float(safe_string(to_excel(v)))), "d"  # actual serialized Excel precision
        if isinstance(v, date):
            return from_excel(float(safe_string(to_excel(v)))), "d"
        if type(v) is bool:
            return v, "b"
        return round(v, 2) if isinstance(v, float) else v, "n"
    def sheet(name, rows):
        nonlocal count
        h.update((name + "\n").encode())
        for row in rows:
            h.update((_hash(_normalized_cells(cell(v) for v in row)) + "\n").encode())
            count += 1
    sheet("Итоги", [[rep["title"]], *rep["meta"], ["Сформирован", "<timestamp>"], *rep["summary"]])
    for t in rep["tables"]:
        sheet(t["title"], [t["headers"], *t["rows"]])
    return h.hexdigest(), count


def _rss():
    try:
        import resource
        value = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        return value / (1024 if platform.system() != "Darwin" else 1024**2)
    except ImportError:
        return None


def worker(version, mode, base):
    url = os.environ["CREDITDSS_SCALE_INTERNAL_URL"]
    db.configure(url)
    rmod, pmod, xmod = ((_previous("reports", base), _previous("pdf", base), _previous("xlsx", base))
                       if version == "before" else (reports, pdf, xlsx))
    selects = 0
    def count(conn, cursor, statement, params, context, executemany):
        nonlocal selects
        if statement.lstrip().upper().startswith(("SELECT", "WITH")):
            selects += 1
    event.listen(db.engine(), "before_cursor_execute", count)
    rss_before = _rss()
    begin = time.perf_counter()
    payload = None
    try:
        with db.session() as s, reports.snapshot(s):
            kind = "applications" if mode in ("pdf", "xlsx", "xlsx_reference") else mode
            kwargs = {}
            if version == "after":
                kwargs = {"detail_limit": pdf.MAX_ROWS if mode == "pdf" else None, "detail_stream": mode == "xlsx"}
            rep = rmod.build(s, kind, DAY, DAY, masked=True, **kwargs)
            if mode == "pdf":
                payload = pmod.build(rep["title"], rep["meta"] + [(k, str(v)) for k, v in rep["summary"]], rep["tables"])
            elif mode == "xlsx":
                payload = xmod.build_tables(rep["title"], rep["meta"], rep["summary"], rep["tables"])
        duration = time.perf_counter() - begin
        peak = _rss()
        if mode == "pdf":
            # PDF binary differs by creation timestamp; compare exact logical
            # content and caption count, check that real PDF bytes are produced.
            assert payload.startswith(b"%PDF")
            for t in rep["tables"]:
                rows = t["rows"]
                if len(rows) > pdf.MAX_ROWS:
                    t["total_rows"] = len(rows)
                    t["rows"] = rows[:pdf.MAX_ROWS]
            digest, count_rows = _hash(rep), sum(len(t["rows"]) for t in rep["tables"])
        elif mode == "xlsx":
            digest, count_rows = _xlsx_hash(payload)
        elif mode == "xlsx_reference":
            digest, count_rows = _xlsx_reference_hash(rep)
        else:
            digest, count_rows = _hash(rep), sum(len(t["rows"]) for t in rep["tables"])
        return {"seconds": duration, "peak_rss_mib": peak, "rss_before_mib": rss_before, "selects": selects,
                "logical_sha256": digest, "output_rows_including_headers_when_xlsx": count_rows,
                "file_bytes": len(payload) if payload else None}
    finally:
        event.remove(db.engine(), "before_cursor_execute", count)
        db.engine().dispose()


def seed(url, n):
    command.upgrade(migrate.alembic_config(url), "head")
    eng = db.make_engine(url)
    with eng.begin() as conn:
        # Explicit fixture IDs; only finished applications so active-client
        # guard remains intact (no disabling constraints, triggers or policies).
        conn.execute(insert(Client), [{"id": 1, "last_name": "EngineeringFixture", "first_name": "Only", "birth_date": date(1980, 1, 1),
                                      "passport_series": "0000", "passport_number": "000000"}])
        conn.execute(insert(Employment), [{"id": 1, "client_id": 1}])
        conn.execute(insert(Product), [{"id": i, "name": f"Fixture product {i}", "min_amount": 10_000, "max_amount": 300_000,
                                       "min_term": 1, "max_term": 60, "base_rate": 12.0} for i in range(1, 4)])
        conn.execute(insert(User), [{"id": i, "login": f"fixture_{i}", "full_name": f"Fixture {i}", "role": "underwriter"}
                                    for i in range(1, 5)])
        for start in range(1, n + 1, 1000):
            apps, scoring, decisions, loans = [], [], [], []
            for i in range(start, min(start + 1000, n + 1)):
                status = ("issued", "rejected", "client_refused")[i % 3]
                at = START + timedelta(microseconds=i)
                approval = "reject" if status == "rejected" else "approve"
                apps.append({"id": i, "number": f"FIX-{i:08d}", "client_id": 1, "employment_id": 1,
                             "product_id": i % 3 + 1, "amount": 100_000 + i % 11 / 100,
                             "term_months": 24, "status": status, "created_at": at,
                             "decided_at": at + timedelta(minutes=i % 85), "channel": "online" if i % 2 else "office"})
                scoring.append({"id": i * 2, "application_id": i, "risk_class": "B" if i % 2 else "A",
                                "recommendation": approval, "features": {"fixture": "not_training_data"}})
                if i % 8 == 0:
                    scoring[-1]["risk_class"] = "E"
                    scoring.append({"id": i * 2 + 1, "application_id": i, "risk_class": "A", "recommendation": approval,
                                    "features": {"fixture": "repeated_evaluation"}})
                decisions.append({"id": i, "application_id": i, "user_id": i % 4 + 1, "stage": "underwriter",
                                  "outcome": approval, "recommendation": "approve", "created_at": at})
                if status == "issued":
                    loans.append({"id": i, "application_id": i, "contract_number": f"FIX-{i:08d}", "issued_at": DAY,
                                  "amount": 100_000, "term_months": 24, "rate": 12.0,
                                  "max_dpd_12m": 90 if i % 7 == 0 else 0,
                                  "outcome_observed_through": date(2025, 2, 28) if i % 2 else None})
            conn.execute(insert(Application), apps)
            conn.execute(insert(ScoringResult), scoring)
            conn.execute(insert(Decision), decisions)
            if loans:
                conn.execute(insert(Loan), loans)
    eng.dispose()


def _case(n, args, folder, on_progress=None):
    admin = None
    db_name = None
    if args.postgresql:
        raw = os.environ.get("CREDITDSS_REPORT_SCALE_TEST_ADMIN_URL", "")
        u = make_url(raw)
        if u.get_backend_name() != "postgresql" or u.host not in ("localhost", "127.0.0.1", "::1") or u.database != "postgres":
            raise SystemExit("Use a disposable local PostgreSQL cluster with explicit postgres admin database")
        admin = create_engine(u, isolation_level="AUTOCOMMIT")
        db_name = "report_scale_" + uuid.uuid4().hex[:12]
        with admin.connect() as c:
            c.execute(text(f"CREATE DATABASE {db_name}"))
        url = u.set(database=db_name).render_as_string(hide_password=False)
    else:
        url = f"sqlite:///{Path(folder) / f'fixture_{n}.db'}"
    try:
        seed(url, n)
        eng = create_engine(url)
        with eng.connect() as conn:
            version = conn.execute(text("SHOW server_version" if args.postgresql else "SELECT sqlite_version()")).scalar_one()
        eng.dispose()
        result = {"applications": n, "modes": {}, "database_version": version}
        for mode in args.modes:
            repeats = 1 if mode in ("pdf", "xlsx") else args.repeats
            values = {}
            for version in ("before", "after"):
                if version == "before" and mode == "xlsx" and n == 10_000 and args.reuse_legacy_xlsx_10k:
                    raw = args.reuse_legacy_xlsx_10k.read_bytes()
                    previous = json.loads(raw)
                    candidate = next((c["modes"]["xlsx"] for c in previous["cases"] if c["applications"] == n), None)
                    if (previous["workload"] != "deterministic_engineering_fixture_not_ml_not_real_applicants"
                            or previous["baseline_commit"] != subprocess.check_output(["git", "rev-parse", args.baseline], cwd=ROOT, text=True).strip()
                            or previous["engine"] != ("postgresql" if args.postgresql else "sqlite")
                            or candidate is None or not candidate["logical_equal"] or candidate["comparison"] != "actual_outputs"
                            or candidate["before"]["median_seconds"] is None):
                        raise RuntimeError("Wrong or incomplete baseline workbook evidence; refusing to reuse")
                    values["before"] = {**candidate["before"], "reused_evidence_sha256": hashlib.sha256(raw).hexdigest(),
                                        "reused_evidence_name": args.reuse_legacy_xlsx_10k.name}
                    continue
                runs = []
                timeout_s = args.large_legacy_xlsx_timeout if n >= 100_000 and mode == "xlsx" and version == "before" else None
                for _ in range(repeats):
                    begin = time.perf_counter()
                    try:
                        p = subprocess.run([sys.executable, __file__, "--worker", version, mode, "--baseline", args.baseline],
                            env={**os.environ, "CREDITDSS_SCALE_INTERNAL_URL": url}, capture_output=True, text=True, check=True,
                            timeout=timeout_s)
                        runs.append(json.loads(p.stdout))
                    except subprocess.TimeoutExpired:
                        runs.append({"status": "timeout", "wall_seconds_at_least": time.perf_counter() - begin,
                                     "budget_seconds": timeout_s})
                completed = [r for r in runs if "seconds" in r]
                values[version] = {"runs": runs, "median_seconds": statistics.median(r["seconds"] for r in completed) if completed else None,
                    "max_peak_rss_mib": max((r["peak_rss_mib"] for r in completed if r["peak_rss_mib"] is not None), default=None)}
            if mode == "xlsx" and values["before"]["median_seconds"] is None:
                p = subprocess.run([sys.executable, __file__, "--worker", "before", "xlsx_reference", "--baseline", args.baseline],
                    env={**os.environ, "CREDITDSS_SCALE_INTERNAL_URL": url}, capture_output=True, text=True, check=True)
                values["before_json_expected_cells"] = json.loads(p.stdout)
                hashes = {values["before_json_expected_cells"]["logical_sha256"], *[r["logical_sha256"] for r in values["after"]["runs"]]}
                values["comparison"] = "expected_cells_from_legacy_report_vs_actual_new_xlsx; old_xlsx_timed_out"
            else:
                hashes = {r["logical_sha256"] for v in values.values() for r in v["runs"]}
                values["comparison"] = "actual_outputs" if mode == "xlsx" else "exact_logical_report"
            values["logical_equal"] = len(hashes) == 1
            result["modes"][mode] = values
            if on_progress:
                on_progress(result)
            old_seconds = values["before"]["median_seconds"]
            before_text = f"{old_seconds:.3f}s" if old_seconds is not None else f"timeout>{args.large_legacy_xlsx_timeout}s"
            print(f"{n} {mode}: equal={values['logical_equal']} before={before_text} after={values['after']['median_seconds']:.3f}s", flush=True)
            if not values["logical_equal"]:
                raise RuntimeError(f"Logical comparison failed: {n} {mode}; {hashes}")
        return result
    finally:
        if admin and db_name:
            with admin.connect() as c:
                c.execute(text(f"DROP DATABASE IF EXISTS {db_name} WITH (FORCE)"))
            admin.dispose()


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--counts", nargs="+", type=int, default=[10_000, 100_000])
    p.add_argument("--postgresql", action="store_true")
    p.add_argument("--repeats", type=int, default=3)
    p.add_argument("--modes", nargs="+", choices=MODES, default=MODES)
    p.add_argument("--baseline", default=BASE)
    p.add_argument("--large-legacy-xlsx-timeout", type=int, default=60, help="actual old-writer timeout at >=100k rows")
    p.add_argument("--reuse-legacy-xlsx-10k", type=Path, help="optionally reuse a verified actual old 10k XLSX case on identical deterministic workload; new workbook is still generated and compared")
    p.add_argument("--output", type=Path)
    p.add_argument("--worker", nargs=2, metavar=("VERSION", "MODE"))
    args = p.parse_args()
    if args.worker:
        print(json.dumps(worker(*args.worker, args.baseline), sort_keys=True))
        return
    if not args.output or args.output.exists() or any(not 1 <= n <= 500_000 for n in args.counts) or not 1 <= args.repeats <= 10 or not 1 <= args.large_legacy_xlsx_timeout <= 600:
        p.error("new output, counts 1..500000 and repeats 1..10 required")
    with tempfile.TemporaryDirectory(prefix="creditdss-report-benchmark-") as tmp:
        # Prevent source configuration/credentials from participating.
        os.environ["CREDITDSS_DATA_DIR"] = tmp
        os.environ["CREDITDSS_DATABASE_URL"] = ""
        get_settings.cache_clear()
        data = {"workload": "deterministic_engineering_fixture_not_ml_not_real_applicants", "baseline": args.baseline,
                "engine": "postgresql" if args.postgresql else "sqlite", "python": platform.python_version(),
                "platform": platform.platform(), "cpu_count": os.cpu_count(), "cases": [], "status": "running",
                "baseline_commit": subprocess.check_output(["git", "rev-parse", args.baseline], cwd=ROOT, text=True).strip(),
                "after_source_sha256": {name: hashlib.sha256((ROOT / f"backend/creditdss/services/{name}.py").read_bytes()).hexdigest()
                                        for name in ("reports", "pdf", "xlsx")}}
        def save():
            with args.output.open("w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2, sort_keys=True)
                f.write("\n")
        with args.output.open("x", encoding="utf-8") as f:
            f.write("{}\n")
        try:
            for n in args.counts:
                data["cases"].append({"applications": n, "modes": {}})
                def on_progress(case):
                    data["cases"][-1] = case
                    save()
                on_progress(_case(n, args, tmp, on_progress))
            data["status"] = "completed"
        except BaseException:
            data["status"] = "incomplete"
            raise
        finally:
            save()


if __name__ == "__main__":
    main()
