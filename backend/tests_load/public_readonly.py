import json,os
from collections import Counter
from urllib.parse import urlparse
from locust import HttpUser,task,between,events
counts=Counter()
@events.request.add_listener
def tally(name=None,response=None,**kw): counts[(name,str(response.status_code) if response is not None else "transport")]+=1
@events.quitting.add_listener
def write(environment,**kw):
    with open(os.environ["LOAD_COUNTS"],"w") as f:json.dump({f"{k[0]}|{k[1]}":v for k,v in counts.items()},f)
class Public(HttpUser):
    wait_time=between(.35,.75)
    def on_start(self):
        if os.getenv("CREDITDSS_DISPOSABLE_LOAD_TEST") != "1" or urlparse(self.host or "").hostname != "127.0.0.1":
            raise RuntimeError("Only an explicitly disposable loopback test server is allowed")
    @task(4)
    def read(self):
        with self.client.get("/api/public-demo",name="public-read",catch_response=True) as r:
            if r.status_code==200:r.success()
            else:r.failure(f"unexpected HTTP {r.status_code}")
    @task(2)
    def deny(self):
        with self.client.post("/api/applications",json={"test":True},headers={"Authorization":"Bearer bogus"},name="public-mutation",catch_response=True) as r:
            if r.status_code==403:r.success()
            else:r.failure(f"unexpected HTTP {r.status_code}")
