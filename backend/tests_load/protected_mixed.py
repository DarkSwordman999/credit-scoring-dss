import os, json
from urllib.parse import urlparse
from collections import Counter
from locust import HttpUser, task, between, events
from factories import application_body
counts=Counter()
seen={}
@events.request.add_listener
def response_count(name=None,response=None,exception=None,**kw):
    counts[(name,str(response.status_code) if response is not None else "transport")] += 1
@events.quitting.add_listener
def save_counts(environment,**kw):
    with open(os.environ["LOAD_COUNTS"],"w") as f: json.dump({"responses": {f"{k[0]}|{k[1]}":v for k,v in counts.items()}, "confirmed_app_ids": len(set(seen.values())), "unique_keys": len(seen), "replay_mismatch": counts[("mismatch","0")]},f)
shared=application_body(client={"passport_number":"990001"})
# Every worker retries precisely the same operation. The same client with a new key must conflict.
class Mixed(HttpUser):
    wait_time=between(.35,.75)
    def on_start(self):
        if os.getenv("CREDITDSS_DISPOSABLE_LOAD_TEST") != "1" or urlparse(self.host or "").hostname != "127.0.0.1":
            raise RuntimeError("Only an explicitly disposable loopback test server is allowed")
        self.headers={"Authorization":"Bearer "+os.environ["OFFICER_TOKEN"]}
    def create(self,name,body,key,allowed):
        with self.client.post("/api/applications",json=body,headers={**self.headers,"Idempotency-Key":key},name=name,catch_response=True,timeout=15) as r:
            if r.status_code not in allowed: r.failure(f"unexpected HTTP {r.status_code}"); return
            if r.status_code==200:
                aid=r.json()["id"]
                if key in seen and seen[key]!=aid: counts[("mismatch","0")]+=1; r.failure("idempotency mismatch"); return
                seen[key]=aid
            r.success()
    @task(8)
    def read(self):
        with self.client.get("/api/applications?size=20",headers=self.headers,name="read-applications",catch_response=True,timeout=15) as r:
            if r.status_code==200:r.success()
            else:r.failure(f"unexpected HTTP {r.status_code}")
    @task(2)
    def unique(self):
        body=application_body()
        self.create("unique-create",body,"load-unique-"+body["client"]["passport_number"]+"-0001",(200,))
    @task(2)
    def replay(self):
        self.create("same-idempotency-key",shared,"load-shared-stable-key-0001",(200,))
    @task(1)
    def conflict(self):
        # pre-created by harness before start, ensuring expected HTTP 409
        self.create("duplicate-client-conflict",shared,"load-conflict-"+str(id(self))+"-0001",(409,))
    @task(1)
    def denied(self):
        with self.client.post("/api/applications",json=shared,headers={"Authorization":"Bearer "+os.environ["ANALYST_TOKEN"]},name="analyst-forbidden",catch_response=True,timeout=15) as r:
            if r.status_code==403:r.success()
            else:r.failure(f"unexpected HTTP {r.status_code}")
