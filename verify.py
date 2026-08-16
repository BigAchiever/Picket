"""Independent verification of a PICKET matter against the Caspian gateway.

Proves three things a JSON file on the operator's disk cannot prove alone:
  1. the local hash chain is intact (any edit breaks it at the exact row);
  2. every chained event REALLY happened on the gateway — each (seq, event_id)
     pair is re-fetched from /v1/events, a log PICKET does not control;
  3. every claim was admitted at a gateway seq BEFORE the client's first reply
     — the coalition provably formed before the counterparty knew it existed.

Run: .venv/bin/python verify.py [matter_id]
"""
import os, sys, json, urllib.request
from pathlib import Path

for _l in Path(".env").read_text().splitlines() if Path(".env").exists() else []:
    if "=" in _l and not _l.startswith("#"):
        k, v = _l.split("=", 1)
        if v.strip():
            os.environ.setdefault(k.strip(), v.strip())

import db

BASE = os.environ.get("CASPIAN_BASE_URL", "https://api.trycaspianai.com")
KEY = os.environ["CASPIAN_API_KEY"]
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120 Safari/537.36")


def fetch_events(after_seq):
    r = urllib.request.Request(f"{BASE}/v1/events?after_seq={after_seq}",
                               headers={"Authorization": f"Bearer {KEY}",
                                        "User-Agent": UA})
    d = json.load(urllib.request.urlopen(r, timeout=30))
    if isinstance(d, dict):
        for k in ("items", "data", "events"):
            if k in d and isinstance(d[k], list):
                return d[k]
        return []
    return d


def main(mid=1):
    rows = db.ledger_rows(mid)
    if not rows:
        print(f"no ledger for matter {mid}")
        return 1
    fails = 0

    ok, bad = db.ledger_verify(mid)
    print(f"[1] local hash chain ({len(rows)} rows): "
          + ("INTACT" if ok else f"BROKEN at row {bad}"))
    fails += 0 if ok else 1

    chained = [(r["caspian_seq"], r["caspian_event_id"], r["kind"])
               for r in rows if r["caspian_seq"]]
    lo = min(s for s, _, _ in chained) - 1
    gateway = {e.get("seq"): e.get("id") for e in fetch_events(lo)}
    missing = [(s, k) for s, eid, k in chained
               if gateway.get(s) != eid]
    print(f"[2] gateway re-fetch: {len(chained) - len(missing)}/{len(chained)} "
          f"chained events confirmed on /v1/events"
          + (f" — MISSING/MISMATCH: {missing}" if missing else ""))
    fails += 1 if missing else 0

    admissions = [s for s, _, k in chained if k in ("claim_submitted", "claim_matched")]
    replies = [s for s, _, k in chained if k == "client_reply"]
    if admissions and replies:
        a_max, r_min = max(admissions), min(replies)
        ok3 = a_max < r_min
        print(f"[3] independence: last claim admitted at seq {a_max}, first client "
              f"contact at seq {r_min} -> "
              + ("claims PRECEDE client contact ✓" if ok3 else "ORDER VIOLATION ✗"))
        fails += 0 if ok3 else 1
    else:
        print(f"[3] independence: admissions={admissions} replies={replies} "
              f"(client has not replied yet — nothing to compare)")

    print("\nVERDICT:", "VERIFIED ✓" if fails == 0 else f"{fails} CHECK(S) FAILED ✗")
    return 0 if fails == 0 else 1


if __name__ == "__main__":
    sys.exit(main(int(sys.argv[1]) if len(sys.argv) > 1 else 1))
