import os,sys,json,time,statistics
from concurrent.futures import ThreadPoolExecutor
from alembic import command
from sqlalchemy import event,text
from sqlalchemy.engine import make_url
from creditdss import migrate,db,audit,audit_chain
from creditdss.models import AuditLog
mode=sys.argv[1]
url=os.environ["CREDITDSS_DATABASE_URL"]
target=make_url(url)
if (os.getenv("CREDITDSS_DISPOSABLE_LOAD_TEST")!="1" or target.host!="127.0.0.1"
        or target.database!=f"creditdss_bench_{mode}" or mode not in ("old","chain")):
    raise RuntimeError("Only a new named local disposable PostgreSQL benchmark DB is allowed")
if mode=="old":
    command.upgrade(migrate.alembic_config(url),"0005")
    event.remove(AuditLog,"before_insert",audit_chain._lock_head)
    event.remove(AuditLog,"after_insert",audit_chain._append)
else:migrate.upgrade(url)
db.configure(url)
with db.engine().connect() as con:
    if con.execute(text("select count(*) from audit_log")).scalar_one() != 0:
        raise RuntimeError("The audit benchmark DB must be empty")
def event_commit(i):
    start=time.perf_counter()
    with db.session() as s:
        audit.log(s,None,"Benchmark transaction","lab",i,{"value":[0,1]})
        s.commit()
    return (time.perf_counter()-start)*1000
results=[]
for nworkers in (1,8,32):
    n=600
    start=time.perf_counter()
    with ThreadPoolExecutor(max_workers=nworkers) as pool:
        times=list(pool.map(event_commit,range(n)))
    elapsed=time.perf_counter()-start
    times.sort()
    results.append({"workers":nworkers,"n":n,"rps":round(n/elapsed,2),"p50_ms":round(statistics.median(times),2),"p95_ms":round(times[int(n*.95)-1],2),"p99_ms":round(times[int(n*.99)-1],2),"elapsed_s":round(elapsed,2)})
with db.engine().connect() as con:
    count=con.execute(text("select count(*) from audit_log")).scalar_one()
    assert count==1800
    integrity=audit_chain.verify(con) if mode!="old" else {"note":"legacy 0005, no chain"}
    if mode!="old": assert integrity["valid"] and integrity["chained_count"]==count
print(json.dumps({"mode":mode,"results":results,"count":count,"integrity":integrity}))
