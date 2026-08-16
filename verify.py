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

import envfile

envfile.load()

import db

BASE = os.environ.get("CASPIAN_BASE_URL", "https://api.trycaspianai.com")
KEY = os.environ.get("CASPIAN_API_KEY")
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120 Safari/537.36")


def _fetch_page(after_seq):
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


def fetch_events(after_seq):
    """Paginate until the gateway has nothing newer — a capped single page
    must never masquerade as a missing event."""
    seen, cur = [], after_seq
    while True:
        batch = _fetch_page(cur)
        if not batch:
            return seen
        seen.extend(batch)
        top = max((e.get("seq", cur) for e in batch), default=cur)
        if top <= cur:
            return seen
        cur = top


def main(mid=1):
    if not KEY:
        print("verify: CASPIAN_API_KEY is not set — check [1] runs offline, but "
              "checks [2] and [3] re-fetch from the gateway. Copy .env.example "
              "to .env and fill it.")
        return 1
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
    synthetic = len(rows) - len(chained)
    if not chained:
        print("[2] no gateway-anchored rows — nothing is externally verifiable "
              "for this matter")
        fails += 1
        print("\nVERDICT:", "1 CHECK FAILED ✗")
        return 1
    lo = min(s for s, _, _ in chained) - 1
    gateway = {e.get("seq"): e.get("id") for e in fetch_events(lo)}
    missing = [(s, k) for s, eid, k in chained
               if gateway.get(s) != eid]
    print(f"[2] gateway re-fetch: {len(chained) - len(missing)}/{len(chained)} "
          f"chained events confirmed on /v1/events"
          f" ({synthetic} synthetic rows carry no gateway anchor and are covered"
          f" by the local chain only)"
          + (f" — MISSING/MISMATCH: {missing}" if missing else ""))
    fails += 1 if missing else 0

    admissions = [s for s, _, k in chained if k in ("claim_submitted", "claim_matched")]
    replies = [s for s, _, k in chained if k == "client_reply"]
    if admissions and replies:
        a_max, r_min = max(admissions), min(replies)
        ok3 = a_max < r_min
        print(f"[3] independence: last claim admitted at seq {a_max}, first client "
              f"REPLY at seq {r_min} -> "
              + ("claims PRECEDE the client's first reply ✓" if ok3
                 else "ORDER VIOLATION ✗"))
        fails += 0 if ok3 else 1
    else:
        print(f"[3] independence: admissions={admissions} replies={replies} "
              f"(client has not replied yet — nothing to compare)")

    print("\nVERDICT:", "VERIFIED ✓" if fails == 0 else f"{fails} CHECK(S) FAILED ✗")
    return 0 if fails == 0 else 1


if __name__ == "__main__":
    sys.exit(main(int(sys.argv[1]) if len(sys.argv) > 1 else 1))
