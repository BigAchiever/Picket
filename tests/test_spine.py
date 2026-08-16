"""Phase 1 acceptance: synthetic Caspian events -> correct rows + intact chain.

Run: .venv/bin/python tests/test_spine.py
No network. No Featherless key needed (deterministic paths only).
"""
import os, sys, json

os.environ["PICKET_DB"] = "test_spine.db"
os.environ.pop("FEATHERLESS_API_KEY", None)
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if os.path.exists("test_spine.db"):
    os.remove("test_spine.db")

import db, router, machine, effects as fx

db.init()
PASS = []


def check(name, cond, detail=""):
    PASS.append((name, bool(cond)))
    print(f"  {'PASS' if cond else 'FAIL'}  {name}" + (f"  [{detail}]" if detail and not cond else ""))
    assert cond, f"{name}: {detail}"


def email_ev(sender, subject, text, seq, evidence=True, conv=None):
    return {"type": "message.received", "seq": seq, "id": f"evt_{seq}",
            "data": {"message": {"channel": "email",
                                 "sender": {"address": sender},
                                 "subject": subject, "text": text,
                                 "conversation_id": conv or f"conv_{sender}",
                                 "media": [{"url": "x"}] if evidence else []}}}


SENTINEL_CLIENT = "ZZSECRETCLIENTZZ Media Pvt Ltd"
SENTINEL_EMAIL = "zzsecretclaimantzz@example.com"

print("== 1. opener creates matter ==")
evs = machine.handle(router.normalize(email_ev(
    SENTINEL_EMAIL, "NEW",
    f"NEW\nclient: {SENTINEL_CLIENT}\namount: 1,20,000\ninvoice: 2026-01-15\n"
    f"line: invoiced in January, still chasing in August", 100)))
m = db.matter_get(1)
check("matter created FILLING", m and m["state"] == db.M_FILLING)
check("canonical key slugged", m["canonical_key"] == "zzsecretclientzz-media")
check("opener claim VERIFIED", db.claim_get(1)["state"] == db.C_VER)
tile = [e for e in evs if e.kind == "tile_post"]
check("tile effect emitted", len(tile) == 1)
check("tile hides client name", SENTINEL_CLIENT.split()[0] not in tile[0].text
      and SENTINEL_CLIENT.split()[0] not in json.dumps(tile[0].blocks))
check("tile hides claimant email", SENTINEL_EMAIL not in tile[0].text)

print("== 2. join tap + double-tap dedup ==")
tap = {"type": "interaction.received", "seq": 101, "id": "evt_101",
       "data": {"value": "join:1", "conversation_id": "conv_tile",
                "sender": {"address": "_w.danish._", "name": "WarNeverEnds"}}}
r1 = machine.handle(router.normalize(tap))
tap2 = dict(tap, seq=102, id="evt_102")
r2 = machine.handle(router.normalize(tap2))
check("first tap -> join instruction", len(r1) == 1 and "JOIN-1" in r1[0].text)
check("double tap deduped", r2 == [])

print("== 3. three joiners with name variants ==")
variants = ["ZZSECRETCLIENTZZ MEDIA", "zzsecretclientzz media ltd.",
            "ZzSecretClientZz Media Private Limited"]
for i, v in enumerate(variants):
    machine.handle(router.normalize(email_ev(
        f"claimant{i+2}@example.com", "JOIN-1",
        f"client: {v}\namount: {(i+2)*100000}\ninvoice: 2026-0{i+2}-01", 110 + i)))
ver = db.claims_for_matter(1, states=[db.C_CPEND])
check("threshold fired -> 4 claims CONFIRM_PENDING", len(ver) == 4)
check("matter CONFIRMING", db.matter_get(1)["state"] == db.M_CONFIRMING)

print("== 4. wrong client rejected, sealed ==")
r = machine.handle(router.normalize(email_ev(
    "outsider@example.com", "JOIN-1", "client: Totally Different Co\namount: 50000", 120)))
check("mismatch held", db.claim_by_email("outsider@example.com")["state"] == db.C_UHOLD)
check("mismatch reply sealed", "ZZSECRET" not in r[0].text)

print("== 5. no-evidence claim does not count ==")
machine.handle(router.normalize(email_ev(
    "lazy@example.com", "JOIN-1",
    f"client: {SENTINEL_CLIENT}\namount: 70000", 121, evidence=False)))
check("no-evidence stays MATCHED", db.claim_by_email("lazy@example.com")["state"] == db.C_MATCH)

print("== 6. confirms -> DEMAND_READY ==")
senders = [SENTINEL_EMAIL] + [f"claimant{i}@example.com" for i in (2, 3, 4)]
for i, s in enumerate(senders):
    machine.handle(router.normalize(email_ev(s, "", "CONFIRM", 130 + i, evidence=False)))
check("matter DEMAND_READY", db.matter_get(1)["state"] == db.M_READY)

print("== 7. fail-closed guards ==")
try:
    db.matter_create("x", "y")
    db.matter_update(2, db.matter_get(2)["version"], db.M_SENT)
    check("FILLING->DEMAND_SENT blocked", False)
except db.IllegalTransition:
    check("FILLING->DEMAND_SENT blocked", True)
try:
    db.matter_update(1, 0, None, sector="stale")   # version is far ahead of 0 now
    check("CAS conflict raised", False)
except db.CASConflict:
    check("CAS conflict raised", True)
check("outbox idempotent", db.outbox_claim(1, "demand", "demand:1")
      and not db.outbox_claim(1, "demand", "demand:1"))

print("== 8. privacy: sentinel sweep over every effect emitted ==")
demand = fx.render_demand(fx.client_view(db.matter_get(1),
                                         db.claims_for_matter(1, states=[db.C_CONF]),
                                         214, [100, 110, 111, 112]), "picket@x.com")
check("demand hides client name", "zzsecret" not in demand.lower())
check("demand hides claimant emails", SENTINEL_EMAIL not in demand)
check("demand carries seq proof", "100, 110, 111, 112" in demand)
check("demand has STOP valve", "STOP" in demand)
check("demand has dispute path", "dispute" in demand.lower())

print("== 9. ledger chain ==")
ok, bad = db.ledger_verify(1)
check("chain intact", ok)
kinds = [r["kind"] for r in db.ledger_rows(1)]
for want in ("matter_opened", "public_join_tapped", "claim_matched", "pip_filled",
             "threshold_met", "confirms_sent", "claim_confirmed", "demand_ready"):
    check(f"ledger has {want}", want in kinds)
check("ledger rows carry caspian seq", all(r["caspian_seq"] for r in db.ledger_rows(1)))
check("ledger payloads sealed", "ZZSECRET" not in json.dumps(
    [r["payload_json"] for r in db.ledger_rows(1)])
      and SENTINEL_EMAIL not in json.dumps([r["payload_json"] for r in db.ledger_rows(1)]))

print("== 10. demand fires (tick) ==")
mm = db.matter_get(1)
db.matter_update(1, mm["version"], None, client_email="accounts@zzsecretclient.example")
effs = machine.tick()
check("demand effect emitted", len(effs) == 1 and effs[0].kind == "email_cold")
check("matter DEMAND_SENT", db.matter_get(1)["state"] == db.M_SENT)
check("tick idempotent", machine.tick() == [])
check("demand text sealed", "zzsecret" not in effs[0].text.lower()
      and SENTINEL_EMAIL not in effs[0].text)
check("demand carries admission seqs", "100, 110, 111, 112" in effs[0].text)

print("== 11. client offer -> sealed relays ==")
r = machine.handle(router.normalize(email_ev(
    "accounts@zzsecretclient.example", "re:",
    "We will settle all invoices in full this week.", 140, evidence=False)))
relays = [e for e in r if "ACCEPT or REJECT" in e.text]
check("4 sealed relays", len(relays) == 4)
check("matter NEGOTIATING", db.matter_get(1)["state"] == db.M_NEG)
r120 = [e for e in relays if "120,000" in e.text]
check("relay shows own amount only", len(r120) == 1 and "210,000" not in r120[0].text
      and "95,000" not in r120[0].text)
check("client ack present", any("Relayed to all 4" in e.text for e in r))

print("== 12. decisions -> resolution ==")
for i, s in enumerate(senders[:-1]):
    machine.handle(router.normalize(email_ev(s, "", "ACCEPT", 150 + i, evidence=False)))
last = machine.handle(router.normalize(email_ev(senders[-1], "", "REJECT", 155, evidence=False)))
check("matter RESOLVED_PARTIAL", db.matter_get(1)["state"] == db.M_PART)
closing = [e for e in last if "3 of 4" in e.text]
check("closing counts only", len(closing) == 1 and "zzsecret" not in closing[0].text.lower())
for want in ("demand_sent", "client_reply", "offer_relayed", "claimant_decision", "resolved"):
    check(f"ledger has {want}", want in [x["kind"] for x in db.ledger_rows(1)])
ok, bad = db.ledger_verify(1)
check("chain still intact", ok)

print("== 13. tamper detection ==")
with db.conn() as c:
    c.execute("UPDATE ledger SET payload_json='{\"kind\":\"forged\"}' WHERE id=3")
ok, bad = db.ledger_verify(1)
check("tamper detected at row 3", not ok and bad == 3)

n = sum(1 for _, p in PASS if p)
print(f"\n{'='*40}\n{n}/{len(PASS)} PASS")
sys.exit(0 if n == len(PASS) else 1)
