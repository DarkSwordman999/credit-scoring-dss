
"""Exercise five authenticated CreditDSS role scenarios on a synthetic test instance."""
import argparse
import json
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from getpass import getpass
from threading import Barrier
from time import perf_counter, sleep
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen

SCENARIOS = {
    "admin": ["/api/admin/users", "/api/admin/audit?limit=20", "/api/admin/settings"],
    "officer": ["/api/applications?size=5", "/api/clients?size=5", "/api/applications/dictionaries"],
    "underwriter": ["/api/applications?status=review&size=5", "/api/clients?size=5", "/api/applications/dictionaries"],
    "head": ["/api/applications?status=committee&size=5", "/api/reports", "/api/admin/audit?limit=20"],
    "analyst": ["/api/models", "/api/reports", "/api/data/tables/clients?size=5"],
}
ROLE_CODES = {"officer": "credit_officer", "analyst": "risk_analyst"}
SEARCH = "QA O'Connor"


def run_role(base, prefix, alias, password, barrier, rounds):
    samples = []

    def request(method, path, *, token=None, data=None, expected=200):
        headers = {"Accept": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        if data:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        start = perf_counter()
        status = None
        payload = None
        try:
            with urlopen(Request(base + path, data=data, headers=headers, method=method), timeout=25) as response:
                status = response.status
                payload = json.load(response)
        except HTTPError as exc:
            with exc:
                status = exc.code
        except (URLError, TimeoutError, ValueError):
            pass
        samples.append({"method": method, "path": path, "status": status, "expected": expected,
                        "ms": round((perf_counter() - start) * 1000, 1),
                        "ok": status == expected and (expected != 200 or payload is not None)})
        return payload

    login = f"{prefix}{alias}"
    barrier.wait()
    started = datetime.now(timezone.utc).isoformat()
    result = request("POST", "/api/auth/token", data=urlencode({"username": login, "password": password}).encode())
    if not result or not result.get("access_token"):
        return {"role": alias, "started": started, "finished": datetime.now(timezone.utc).isoformat(),
                "role_verified": False, "samples": samples}
    token = result["access_token"]
    identity = request("GET", "/api/auth/me", token=token)
    verified = bool(identity and identity.get("role") == ROLE_CODES.get(alias, alias))
    for cycle in range(rounds):
        for path in SCENARIOS[alias]:
            request("GET", path, token=token)
        if cycle + 1 < rounds:
            sleep(1)
    if alias == "officer":
        request("GET", "/api/clients?" + urlencode({"q": SEARCH}), token=token)
        request("GET", "/api/admin/users", token=token, expected=403)
    if alias == "admin":
        request("GET", "/api/applications", token=token, expected=403)
    return {"role": alias, "started": started, "finished": datetime.now(timezone.utc).isoformat(),
            "role_verified": verified, "samples": samples}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("url")
    parser.add_argument("--prefix", default="")
    parser.add_argument("--rounds", type=int, choices=range(1, 4), default=3)
    args = parser.parse_args()
    base = args.url.rstrip("/")
    url = urlsplit(base)
    local = url.scheme == "http" and url.hostname in ("localhost", "127.0.0.1", "::1")
    if (url.scheme != "https" and not local) or not url.hostname or url.path or url.query or url.fragment or url.username:
        parser.error("Provide the HTTPS origin of the authorised test instance or local HTTP on loopback")
    passwords = {r: os.getenv(f"CREDIT_QA_{r.upper()}_PASSWORD") or getpass(f"{args.prefix}{r} password: ")
                 for r in SCENARIOS}
    barrier = Barrier(len(SCENARIOS))
    with ThreadPoolExecutor(max_workers=len(SCENARIOS)) as pool:
        futures = [pool.submit(run_role, base, args.prefix, alias, password, barrier, args.rounds)
                   for alias, password in passwords.items()]
        results = [f.result() for f in futures]
    print(json.dumps(results, ensure_ascii=False, indent=2))
    return any(not row["role_verified"] or not all(sample["ok"] for sample in row["samples"]) for row in results)


if __name__ == "__main__":
    raise SystemExit(main())

