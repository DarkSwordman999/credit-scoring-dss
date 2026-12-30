"""20 concurrent authenticated registry readers on a 100k engineering fixture.

No real borrowers, training data, or model-quality claims. Requires explicit
loopback PostgreSQL *disposable* admin URL; creates and drops one uniquely
named database. Does not use any application-configured database or remote API.

CREDITDSS_REGISTRY_SCALE_TEST_ADMIN_URL=postgresql+psycopg://agent@127.0.0.1:PORT/postgres \
  python backend/loadtest/registry_scale_benchmark.py --output /tmp/registry.json
"""
import argparse
import asyncio
from collections import Counter
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import platform
import secrets
import socket
import statistics
import subprocess
import sys
import tempfile
import time
import uuid

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))
import httpx
import jwt
from sqlalchemy import create_engine, event, insert, text
from sqlalchemy.engine import make_url
from creditdss import migrate
from creditdss.models import User, Product
from creditdss.scoring import engine, features, scorecard, stopfactors
from alembic import command

SEED = 20261230
USERS = 20
SIZE = 50
START = datetime(2024, 2, 29)
STATUS_NAMES = {"draft":"Черновик", "collecting":"Сбор данных", "review":"На рассмотрении", "committee":"На кредитном комитете", "issued":"Выдана", "rejected":"Отклонена", "client_refused":"Отказ клиента"}
STATUSES = tuple(STATUS_NAMES)
PATH = "/api/applications?page=1&size=50"


def digest(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def seed_fixture(url, n):
    command.upgrade(migrate.alembic_config(url), "head")
    eng = create_engine(url)
    t0 = time.perf_counter()
    snapshot = {"schema":1,"input_sha256":"0"*64,"fallback":False,
                "product":{"base_rate":18,"min_amount":30000,"max_amount":3000000,"min_term":6,"max_term":84},
                "params":scorecard.default_params(), "policy":{"classes":engine.DEFAULT_CLASSES,
                    "stop_factors":[dict(zip(("code","description","rule","threshold","active"), r)) for r in stopfactors.DEFAULTS],
                    "matrix":[dict(zip(("risk_class","pdn_from","pdn_to","decision","amount_factor","rate_add"), r)) for r in engine.DEFAULT_MATRIX]}}
    f = features.build({"as_of":"2024-02-29","application":{"amount":100000,"term_months":24,"channel":"office","dependents":1},
                        "client":{"birth_date":"1980-01-01","citizenship":"РФ"},"employment":{"employment_type":"employee","income_confirmed":60000,"experience_months":60},
                        "product":{"base_rate":18},"report":{"found":True,"monthly_payments":10000},"abs":{"salary_project":False},"checks":{"passport":True,"stoplist":True,"rosfin":True}})
    # The complete heavy JSON shapes are deliberate: the registry must not be
    # benchmarked on artificially empty feature/evaluation snapshots. Their
    # contents are technical fixtures, not a validated historical calculation.
    snap_json=json.dumps(snapshot, ensure_ascii=False)
    feat_json=json.dumps(f, ensure_ascii=False)
    factors_json=json.dumps([{"label":"Fixture factor","bin":"safe","effect":"risk_down","points":10}],ensure_ascii=False)
    with eng.begin() as s:
        s.execute(insert(User), [{"id":i,"login":f"fixture_reader_{i:02d}","full_name":f"Fixture reader {i:02d}","role":"head"} for i in range(1,21)]+
                  [{"id":i,"login":f"fixture_officer_{i:02d}","full_name":f"Fixture officer {i:02d}","role":"credit_officer"} for i in range(21,26)])
        s.execute(insert(Product), [{"id":i,"name":f"Fixture product {i}","min_amount":30000,"max_amount":3000000,"min_term":6,"max_term":84,"base_rate":18} for i in range(1,4)])
        p={"n":n,"seed":SEED,"at":START,"snapshot":snap_json,"features":feat_json,"factors":factors_json}
        s.execute(text('''INSERT INTO clients(id,last_name,first_name,middle_name,birth_date,passport_series,passport_number,citizenship,reg_address,phone,email,created_at)
                          SELECT i,'EngineeringFixture','Only-'||lpad(i::text,6,'0'),'','1980-01-01'::date,'0000',lpad(i::text,6,'0'),'РФ','','','',:at
                          FROM generate_series(1,:n) i'''),p)
        s.execute(text('''INSERT INTO employments(id,client_id,employment_type,employer,position,experience_months,income_confirmed,created_at)
                          SELECT i,i,'employee','Fixture only','No customer',60,60000,:at FROM generate_series(1,:n) i'''),p)
        s.execute(text('''INSERT INTO applications(id,number,client_id,product_id,employment_id,amount,term_months,purpose,channel,marital_status,dependents,education,housing,status,officer_id,created_at,registered_at,decided_at,updated_at)
                          SELECT i,'FIX-'||lpad(i::text,8,'0'),i,(i+:seed)%3+1,i,100000+(i%11)/100.0,24,'engineering fixture',
                          CASE WHEN i%2=0 THEN 'office' ELSE 'online' END,'single',1,'secondary','own',
                          (ARRAY['draft','collecting','review','committee','issued','rejected','client_refused'])[(i+:seed)%7+1],
                          (i+:seed)%5+21,:at+i*interval '1 microsecond',
                          CASE WHEN (i+:seed)%7<>0 THEN :at+i*interval '1 microsecond' ELSE NULL END,
                          CASE WHEN (i+:seed)%7 IN(4,5,6) THEN :at+i*interval '1 microsecond'+interval '1 minute' ELSE NULL END,
                          :at+i*interval '1 microsecond' FROM generate_series(1,:n) i'''),p)
        s.execute(text('''INSERT INTO scoring_results(id,application_id,created_at,pd,score,risk_class,pdn,stop_factors,factors,features,policy_snapshot,evaluation_snapshot,recommendation,rec_amount,rec_term,rec_rate,fallback,duration_ms)
                          SELECT a.id*3+r,a.id,a.created_at+r*interval '1 second',CASE WHEN r=1 THEN .035 ELSE .04 END,
                          CASE WHEN r=1 THEN 610 ELSE 600 END,CASE WHEN r=1 THEN 'A' ELSE 'B' END,.35,'[]'::json,CAST(:factors AS json),CAST(:features AS json),
                          NULL,CAST(:snapshot AS json),CASE WHEN a.status='rejected' THEN 'reject' ELSE 'approve' END,
                          CASE WHEN a.status='rejected' THEN NULL ELSE 100000 END,CASE WHEN a.status='rejected' THEN NULL ELSE 24 END,
                          CASE WHEN a.status='rejected' THEN NULL ELSE 18 END,false,5
                          FROM applications a CROSS JOIN generate_series(0,1) r
                          WHERE a.status NOT IN('draft','collecting') AND (r=0 OR a.id%5=0)'''),p)
        s.execute(text('''INSERT INTO decisions(id,application_id,user_id,stage,recommendation,outcome,amount,term_months,rate,comment,refusal_reason_code,created_at)
                          SELECT a.id,a.id,(a.id+:seed)%20+1,'underwriter',CASE WHEN a.status='rejected' THEN 'reject' ELSE 'approve' END,
                          CASE WHEN a.status='rejected' THEN 'reject' WHEN a.status='committee' THEN 'committee' ELSE 'approve' END,
                          CASE WHEN a.status='rejected' THEN NULL ELSE a.amount END,CASE WHEN a.status='rejected' THEN NULL ELSE 24 END,
                          CASE WHEN a.status='rejected' THEN NULL ELSE 18 END,CASE WHEN a.status='issued' THEN 'Fixture approval note' ELSE '' END,
                          NULL,a.created_at+interval '1 minute' FROM applications a WHERE a.status IN('issued','rejected','committee')'''),p)
        s.execute(text('''INSERT INTO loans(id,application_id,contract_number,issued_at,amount,term_months,rate,status,max_dpd_12m,updated_at)
                          SELECT a.id,a.id,'FIX-LOAN-'||a.id,:at::date,a.amount,24,18,'active',0,:at FROM applications a WHERE a.status='issued' '''.replace(':at::date','CAST(:at AS date)')),p)
    with eng.connect().execution_options(isolation_level="AUTOCOMMIT") as c:
        c.execute(text("ANALYZE"))
        metadata={"database_version":c.execute(text("SHOW server_version")).scalar_one(),
                  "database_bytes":c.execute(text("SELECT pg_database_size(current_database())")).scalar_one(),
                  "counts":{table:c.execute(text(f"SELECT count(*) FROM {table}")).scalar_one() for table in ("applications","clients","employments","scoring_results","decisions","loans","application_active_clients")},
                  "relation_bytes":{table:c.execute(text("SELECT pg_total_relation_size(:t)"),{"t":table}).scalar_one() for table in ("applications","scoring_results","decisions","clients")},
                  "evaluation_snapshot_utf8_bytes":len(snap_json.encode()), "feature_vector_utf8_bytes":len(feat_json.encode()),
                  "seed_seconds":time.perf_counter()-t0}
    eng.dispose()
    return metadata


def expected(n):
    """Independent exact page contract built from fixture identities and rules."""
    items=[]
    for i in range(n,n-SIZE,-1):
        status=STATUSES[(i+SEED)%7]
        at=START+timedelta(microseconds=i)
        scored=status not in ("draft","collecting")
        latest=i%5==0
        decision={"issued":"approve","committee":"committee","rejected":"reject"}.get(status)
        summary=("Причина исторического решения не зафиксирована" if status=="rejected" else
                 "Fixture approval note" if status=="issued" else "Снижают риск: Fixture factor: safe" if scored else "")
        items.append({"id":i,"number":f"FIX-{i:08d}","created_at":at.isoformat(),"status":status,"status_name":STATUS_NAMES[status],
                      "client_id":i,"client":f"EngineeringFixture Only-{i:06d}","product":f"Fixture product {(i+SEED)%3+1}",
                      "amount":round(100000+(i%11)/100,2),"term_months":24,"channel":"office" if i%2==0 else "online",
                      "risk_class":("A" if latest else "B") if scored else None,"pd":(.035 if latest else .04) if scored else None,
                      "score":(610 if latest else 600) if scored else None,"pdn":.35 if scored else None,
                      "recommendation":("reject" if status=="rejected" else "approve") if scored else None,
                      "officer":f"Fixture officer {(i+SEED)%5+21:02d}","decided_at":(at+timedelta(minutes=1)).isoformat() if status in ("issued","rejected","client_refused") else None,
                      "loan_status":"active" if status=="issued" else None,"decision":decision,
                      "decided_by":f"Fixture reader {(i+SEED)%20+1:02d}" if decision else "", "decision_stage":"underwriter" if decision else None,
                      "reason":summary})
    return {"total":n,"items":items}


def server(port):
    # Only the benchmark entry point adds the diagnostic header. The deployed
    # application remains unchanged, with the same auth and route handlers.
    from creditdss import db
    from creditdss.main import app
    from creditdss.config import get_settings
    import uvicorn
    url=make_url(get_settings().db_url)
    if url.host not in ("127.0.0.1","localhost","::1") or not (url.database or "").startswith("registry_fixture_"):
        raise RuntimeError("Not an isolated fixture database")
    bucket=ContextVar("benchmark_sql", default=None)
    @event.listens_for(db.engine(),"before_cursor_execute")
    def count(conn,cursor,statement,parameters,context,executemany):
        target=bucket.get()
        if target is not None:
            target[0]+=1
            if statement.lstrip().upper().startswith(("SELECT","WITH")):
                target[1]+=1
    class CountSQL:
        async def __call__(self,scope,receive,send):
            if scope.get("type")!="http" or scope.get("method")!="GET" or scope.get("path")!="/api/applications":
                return await app(scope,receive,send)
            n=[0,0]
            token=bucket.set(n)
            async def wrapped(message):
                if message["type"]=="http.response.start":
                    message={**message,"headers":[*message.get("headers",[]),(b"x-engineering-sql",f"{n[0]},{n[1]}".encode())]}
                await send(message)
            try:
                await app(scope,receive,wrapped)
            finally:
                bucket.reset(token)
    uvicorn.run(CountSQL(),host="127.0.0.1",port=port,workers=1,access_log=False,log_level="warning")


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1",0))
        return sock.getsockname()[1]


def rss(pid):
    try:
        for line in Path(f"/proc/{pid}/status").read_text().splitlines():
            if line.startswith("VmRSS:"):
                return int(line.split()[1])/1024
    except (OSError,ValueError):
        return None
    return None


def percentile(values,p):
    return sorted(values)[math.ceil(p*len(values))-1] if values else None


async def run_readers(base, tokens, wanted, per_user, pid):
    durations=[]; successful=[]; statuses=Counter(); counts=Counter(); hash_counts=Counter(); errors=Counter(); first_error=None; mismatch=None
    samples=[]; stop=False; gate=asyncio.Event()
    async def monitor():
        while not stop:
            v=rss(pid)
            if v is not None: samples.append(v)
            await asyncio.sleep(.05)
    async def read(user):
        nonlocal first_error,mismatch
        async with httpx.AsyncClient(base_url=base,headers={"Authorization":"Bearer "+tokens[user]},
                                     timeout=httpx.Timeout(10),trust_env=False,limits=httpx.Limits(max_connections=1,max_keepalive_connections=1)) as c:
            await gate.wait()
            for _ in range(per_user):
                t0=time.perf_counter()
                try:
                    r=await c.get(PATH)
                    duration=(time.perf_counter()-t0)*1000
                    durations.append(duration); statuses[str(r.status_code)]+=1
                    if r.status_code!=200:
                        errors[f"http_{r.status_code}"]+=1
                        continue
                    try:
                        data=r.json(); got=digest(data); hash_counts[got]+=1
                        counts[r.headers.get("x-engineering-sql","missing")]+=1
                        if data!=wanted:
                            errors["logical_mismatch"]+=1
                            if mismatch is None:
                                mismatch={"total":data.get("total"),"expected_total":wanted["total"],"n_items":len(data.get("items",[]))}
                                for actual,exp in zip(data.get("items",[]),wanted["items"]):
                                    if actual!=exp:
                                        mismatch["first_item_difference"]={k:[exp.get(k),actual.get(k)] for k in set(exp)|set(actual) if exp.get(k)!=actual.get(k)}
                                        break
                        else:
                            successful.append(duration)
                    except (ValueError,TypeError) as e:
                        errors["invalid_json"]+=1
                        if first_error is None:first_error=type(e).__name__
                except httpx.TimeoutException as e:
                    durations.append((time.perf_counter()-t0)*1000); errors["timeout"]+=1
                    if first_error is None:first_error=type(e).__name__
                except httpx.HTTPError as e:
                    durations.append((time.perf_counter()-t0)*1000); errors["transport_error"]+=1
                    if first_error is None:first_error=type(e).__name__
    tasks=[asyncio.create_task(read(i)) for i in range(USERS)]
    m=asyncio.create_task(monitor()); await asyncio.sleep(.1)
    before=rss(pid); t0=time.perf_counter(); gate.set(); await asyncio.gather(*tasks)
    seconds=time.perf_counter()-t0; stop=True; await m
    return {"users":USERS,"requests_per_user":per_user,"attempts":len(durations),"exact_success":len(successful),
            "elapsed_s":seconds,"rps":len(durations)/seconds,"successful_rps":len(successful)/seconds,
            "http_statuses":dict(statuses),"errors":dict(errors),"first_error_type":first_error,"first_mismatch":mismatch,
            "all_attempt_latency_ms":{"p50":percentile(durations,.5),"p95":percentile(durations,.95),"p99":percentile(durations,.99),"max":max(durations,default=None)},
            "exact_success_latency_ms":{"p50":percentile(successful,.5),"p95":percentile(successful,.95),"p99":percentile(successful,.99)},
            "response_hashes":dict(hash_counts),"sql_per_http_200_total_select":dict(counts),
            "server_rss_mib":{"before":before,"peak_sampled":max(samples,default=None),"after":rss(pid)}}


def main(args):
    admin_url=make_url(os.environ["CREDITDSS_REGISTRY_SCALE_TEST_ADMIN_URL"])
    if admin_url.get_backend_name()!="postgresql" or admin_url.host not in ("127.0.0.1","localhost","::1") or admin_url.database!="postgres":
        raise RuntimeError("Explicit disposable loopback PostgreSQL admin URL only")
    admin=create_engine(admin_url,isolation_level="AUTOCOMMIT")
    name="registry_fixture_"+uuid.uuid4().hex[:12]
    with admin.connect() as c:c.execute(text(f"CREATE DATABASE {name}"))
    url=admin_url.set(database=name).render_as_string(hide_password=False)
    try:
        meta=seed_fixture(url,args.count)
        print("seed complete",meta["counts"],file=sys.stderr,flush=True)
        wanted=expected(args.count)
        port=free_port(); base=f"http://127.0.0.1:{port}"
        secret=secrets.token_urlsafe(48)
        tokens=[jwt.encode({"sub":str(i),"role":"head","exp":datetime.now(timezone.utc)+timedelta(hours=1)},secret,algorithm="HS256") for i in range(1,USERS+1)]
        env={k:v for k,v in os.environ.items() if not k.startswith("CREDITDSS_")}
        with tempfile.TemporaryDirectory(prefix="credit-registry-scale-") as temp, open(Path(temp)/"server.log","wb") as log:
            env.update(CREDITDSS_DATABASE_URL=url,CREDITDSS_DATA_DIR=temp,CREDITDSS_SECRET_KEY=secret,CREDITDSS_RATE_LIMIT_ENABLED="false",CREDITDSS_SCHEDULER_ENABLED="false",CREDITDSS_PUBLIC_READ_ONLY="false",CREDITDSS_SCORING_URL="",CREDITDSS_ENVIRONMENT="development")
            proc=subprocess.Popen([sys.executable,__file__,"--server",str(port)],cwd=ROOT,env=env,stdout=log,stderr=log)
            try:
                with httpx.Client(base_url=base,trust_env=False,timeout=1) as c:
                    for _ in range(200):
                        if proc.poll() is not None: raise RuntimeError("Fixture server stopped")
                        try:
                            if c.get("/api/health").status_code==200:break
                        except httpx.HTTPError:pass
                        time.sleep(.1)
                    else:raise RuntimeError("Fixture server not ready")
                warm=asyncio.run(run_readers(base,tokens,wanted,1,proc.pid))
                if warm["errors"] or warm["exact_success"]!=USERS:
                    print(json.dumps(warm,ensure_ascii=False),file=sys.stderr)
                    raise RuntimeError("Warmup exact page/health validation failed")
                runs=[]
                for i in range(args.repeats):
                    trial=asyncio.run(run_readers(base,tokens,wanted,args.requests_per_user,proc.pid))
                    runs.append(trial)
                    print(f"run {i+1}: p95={trial['all_attempt_latency_ms']['p95']:.1f}ms; RPS={trial['rps']:.1f}; errors={trial['errors']}",file=sys.stderr,flush=True)
                    time.sleep(.3)
                record={"workload":"deterministic_engineering_fixture_not_ml_not_real_applicants","commit":subprocess.check_output(["git","rev-parse","HEAD"],cwd=ROOT,text=True).strip(),
                        "working_tree_diff_sha256":hashlib.sha256(subprocess.check_output(["git","diff","--","backend/creditdss/api/applications.py"],cwd=ROOT)).hexdigest(),
                        "seed":SEED,"path":PATH,"users":USERS,"closed_loop_no_think_time":True,"rate_limit":"disabled_in_fixture_only","timeout_seconds":10,
                        "host":{"platform":platform.platform(),"logical_cpus":os.cpu_count(),"python":platform.python_version(),"mem_total_kib":int(Path('/proc/meminfo').read_text().splitlines()[0].split()[1]) if Path('/proc/meminfo').exists() else None},
                        "fixture":meta,"expected_page_sha256":digest(wanted),"warmup":warm,"runs":runs,
                        "acceptance_p95_ms":1000,"acceptance_passed":all(not r["errors"] and r["exact_success"]==USERS*args.requests_per_user and r["all_attempt_latency_ms"]["p95"]<=1000 for r in runs)}
                args.output.write_text(json.dumps(record,ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
            finally:
                proc.terminate()
                try:proc.wait(timeout=15)
                except subprocess.TimeoutExpired:proc.kill();proc.wait()
    finally:
        with admin.connect() as c:c.execute(text(f"DROP DATABASE {name} WITH (FORCE)"))
        admin.dispose()


if __name__=="__main__":
    parser=argparse.ArgumentParser();parser.add_argument("--server",type=int);parser.add_argument("--count",type=int,default=100000,choices=(10000,100000));parser.add_argument("--repeats",type=int,default=3);parser.add_argument("--requests-per-user",type=int,default=20);parser.add_argument("--output",type=Path);args=parser.parse_args()
    if args.server is not None:server(args.server)
    elif args.output is None or not 1<=args.repeats<=3 or not 1<=args.requests_per_user<=50:parser.error("bounded repeats / requests and output required")
    else:main(args)
