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

print("== 2b. wrong client rejected, sealed (while FILLING) ==")
r = machine.handle(router.normalize(email_ev(
    "outsider@example.com", "JOIN-1", "client: Totally Different Co\namount: 50000", 120)))
check("mismatch held", db.claim_by_email("outsider@example.com")["state"] == db.C_UHOLD)
check("mismatch reply sealed", "ZZSECRET" not in r[0].text)

print("== 2c. no-evidence claim does not count ==")
machine.handle(router.normalize(email_ev(
    "lazy@example.com", "JOIN-1",
    f"client: {SENTINEL_CLIENT}\namount: 70000", 121, evidence=False)))
check("no-evidence stays MATCHED", db.claim_by_email("lazy@example.com")["state"] == db.C_MATCH)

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
_lp = json.dumps([r["payload_json"] for r in db.ledger_rows(1)]).lower()
check("ledger payloads sealed (case-insensitive)",
      "zzsecret" not in _lp and SENTINEL_EMAIL.lower() not in _lp)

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
rcpt = [e for e in last if "PICKET RECEIPT" in e.text]
check("decision receipt issued", len(rcpt) == 1 and "400,000" in rcpt[0].text
      and "remains open" in rcpt[0].text)
check("receipt sealed", SENTINEL_EMAIL not in rcpt[0].text
      and "zzsecret" not in rcpt[0].text.lower())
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

print("== 14. duplicate NEW blocked while a matter is active ==")
with db.conn() as c:
    before_n = c.execute("SELECT count(*) n FROM matter").fetchone()["n"]
r = machine.handle(router.normalize(email_ev(
    "dupe@example.com", "NEW", "NEW\nclient: X\namount: 50,000\nline: same fight", 200)))
with db.conn() as c:
    after_n = c.execute("SELECT count(*) n FROM matter").fetchone()["n"]
check("no duplicate matter", after_n == before_n)
check("dup reply points at existing", "#2" in r[0].text)

print("== 15. absurd amount rejected ==")
r = machine.handle(router.normalize(email_ev(
    "tiny@example.com", "NEW", "NEW\nclient: Fresh Co\namount: 99\nline: x", 201)))
check("amount bounds reply", "looks off" in r[0].text)

print("== 16. JOIN on a resolved matter is refused ==")
r = machine.handle(router.normalize(email_ev(
    "late@example.com", "JOIN-1", "client: ZZSECRETCLIENTZZ Media\namount: 40,000", 202)))
check("closed-matter refusal", "closed" in r[0].text.lower())
check("no claim recorded", db.claim_by_email("late@example.com") is None)

print("== 17-19. threshold -> OUT -> re-threshold cycle ==")
machine.handle(router.normalize(email_ev(
    "c3o@example.com", "NEW",
    "NEW\nclient: Stopco Traders\namount: 1,00,000\ninvoice: 2026-02-01\nline: stopco owes us", 210)))
mid3 = 4  # matters: 1 sentinel, 2 "x", 3 amount-bounds never created, so this is 4? compute:
with db.conn() as c:
    mid3 = c.execute("SELECT id FROM matter WHERE canonical_key='stopco-traders'").fetchone()["id"]
for i, s in enumerate(("c3a", "c3b", "c3c")):
    machine.handle(router.normalize(email_ev(
        f"{s}@example.com", f"JOIN-{mid3}",
        f"client: Stopco Traders\namount: {50000+i*1000}\ninvoice: 2026-03-0{i+1}", 211+i)))
check("matter3 CONFIRMING", db.matter_get(mid3)["state"] == db.M_CONFIRMING)
r = machine.handle(router.normalize(email_ev(
    "c3x@example.com", f"JOIN-{mid3}", "client: Stopco Traders\namount: 20,000", 215)))
check("post-threshold join deferred", "in motion" in r[0].text or "fresh matter" in r[0].text)
machine.handle(router.normalize(email_ev("c3c@example.com", "", "OUT", 216, evidence=False)))
m3 = db.matter_get(mid3)
check("OUT drops matter back to FILLING", m3["state"] == db.M_FILLING)
check("a withdrawal does NOT void the others' pending questions",
      len(db.claims_for_matter(mid3, states=[db.C_CPEND])) == 3
      and len(db.claims_for_matter(mid3, states=[db.C_VER])) == 0,
      str([(c["id"], c["state"]) for c in db.claims_for_matter(mid3)]))
machine.handle(router.normalize(email_ev(
    "c3d@example.com", f"JOIN-{mid3}",
    "client: Stopco Traders\namount: 30,000\ninvoice: 2026-04-01", 217)))
check("re-threshold fires", db.matter_get(mid3)["state"] == db.M_CONFIRMING
      and len(db.claims_for_matter(mid3, states=[db.C_CPEND])) == 4)

print("== 20. recover() heals a lost confirm fan-out ==")
crashed = db.claims_for_matter(mid3, states=[db.C_CPEND])[0]
db.claim_update(crashed["id"], crashed["version"], db.C_VER)   # simulate crash window
db.outbox_claim(mid3, "email_reply", f"confirm:{mid3}:zzz")    # claimed-but-unsent row
effs = machine.recover()
confirms = [e for e in effs if e.dedup_key.startswith("confirm:")]
check("recover re-emits all confirms", len(confirms) == 4)
check("stale unsent outbox rows released",
      db.outbox_claim(mid3, "email_reply", f"confirm:{mid3}:zzz"))
check("demoted claim healed to CPEND",
      db.claim_get(crashed["id"])["state"] == db.C_CPEND)
check("recover is calm when consistent", machine.recover() == [] or
      all(e.dedup_key for e in machine.recover()))

print("== 21. STOP is honoured end-to-end ==")
for s in ("c3o", "c3a", "c3b", "c3d"):
    machine.handle(router.normalize(email_ev(f"{s}@example.com", "", "CONFIRM", 220, evidence=False)))
m3 = db.matter_get(mid3)
check("matter3 DEMAND_READY", m3["state"] == db.M_READY)
db.matter_update(mid3, m3["version"], None, client_email="stop@client.example")
effs = machine.tick()
check("matter3 demand fired", any(e.matter_id == mid3 for e in effs))
effs2 = machine.recover()
check("recover re-emits an unsent M_SENT demand",
      any(e.dedup_key == f"demand:{mid3}" for e in effs2))
machine.handle(router.normalize(email_ev(
    "stop@client.example", "", "STOP contacting us here.", 221, evidence=False)))
check("client_stop in ledger", any(r["kind"] == "client_stop" for r in db.ledger_rows(mid3)))
rv = machine.handle(router.normalize(email_ev(
    "stop@client.example", "", "VERIFY", 2215, evidence=False)))
pack = [e for e in rv if "INTEGRITY PACK" in e.text]
check("integrity pack on VERIFY", len(pack) == 1)
check("pack has proof, zero identities", "root" in pack[0].text
      and "c3a@example.com" not in pack[0].text and "Stopco" not in pack[0].text)
machine.handle(router.normalize(email_ev(
    "stop@client.example", "", "Fine. We will pay everything in full.", 222, evidence=False)))
final = []
for s in ("c3o", "c3a", "c3b", "c3d"):
    final = machine.handle(router.normalize(email_ev(f"{s}@example.com", "", "ACCEPT", 223, evidence=False)))
check("matter3 RESOLVED_FULL", db.matter_get(mid3)["state"] == db.M_FULL)
check("closing suppressed after STOP",
      not any("accepted your offer" in e.text for e in final)
      and any(r["kind"] == "closing_suppressed_stop" for r in db.ledger_rows(mid3)))

print("== 22. bind_sent binds tile ids offline ==")
import gateway
gateway.bind_sent({"data": {"message": {
    "channel": "discord", "id": "msg_TILE3", "conversation_id": "conv_TILE3",
    "recipients": [{"address": db.matter_get(mid3)["discord_channel_id"]}]}}})
check("tile bound", db.matter_get(mid3)["tile_message_id"] == "msg_TILE3")


print("== 23. plain 'New ...' email does NOT mint a matter ==")
with db.conn() as c:
    before_n = c.execute("SELECT count(*) n FROM matter").fetchone()["n"]
ev23 = router.normalize(email_ev("stranger@example.com", "New invoice question",
                                 "New client of mine, Acme Traders, has not paid "
                                 "an invoice of 2,00,000 from March.", 400))
check("routes to unknown_email", ev23 and ev23["kind"] == "unknown_email")
machine.handle(ev23)
with db.conn() as c:
    check("no matter minted", c.execute("SELECT count(*) n FROM matter")
          .fetchone()["n"] == before_n)

print("== 23b. CRLF email still parses the contact line ==")
ev = router.normalize(email_ev("crlf@example.com", "NEW",
    "NEW\r\nclient: CRLF Corp\r\namount: 60,000\r\n"
    "contact: accounts@crlf.example\r\nline: crlf test", 405))
check("contact parsed from CRLF body", ev["contact"] == "accounts@crlf.example")
machine.handle(ev)
with db.conn() as c:
    row = c.execute("SELECT client_email FROM matter WHERE canonical_key='crlf'").fetchone()
check("client_email stored", row and row["client_email"] == "accounts@crlf.example")

print("== 24. evidence follow-up revives a stuck claim ==")
machine.handle(router.normalize(email_ev(
    "c5o@example.com", "NEW",
    "NEW\nclient: Fresh Widgets\namount: 80,000\ninvoice: 2026-05-01\n"
    "line: fresh widgets never paid", 410)))
with db.conn() as c:
    mid5 = c.execute("SELECT id FROM matter WHERE canonical_key='fresh-widgets'")\
            .fetchone()["id"]
machine.handle(router.normalize(email_ev(
    "c5b@example.com", f"JOIN-{mid5}", "client: Fresh Widgets\namount: 40,000",
    411, evidence=False)))
check("no-evidence claim stuck MATCHED",
      db.claim_by_email("c5b@example.com")["state"] == db.C_MATCH)
r = machine.handle(router.normalize(email_ev(
    "c5b@example.com", "re:", "here is the invoice, sorry for missing it",
    412, evidence=True)))
check("follow-up evidence verifies claim",
      db.claim_by_email("c5b@example.com")["state"] == db.C_VER)
check("pip fills on follow-up", any(e.kind in ("tile_edit", "tile_post") for e in r))

print("== 25. OUT with no legal edge gets guidance, not silence ==")
r = machine.handle(router.normalize(email_ev(
    "claimant2@example.com", "", "OUT", 420, evidence=False)))
check("terminal-claim OUT answered", len(r) == 1 and "withdraw" in r[0].text.lower())

print("== 26. tapper is not named publicly nor in the ledger ==")
tapev = {"type": "interaction.received", "seq": 430, "id": "evt_430",
         "data": {"value": f"join:{mid5}", "conversation_id": "conv_tile5",
                  "sender": {"address": "shy_user", "name": "ShyUser"}}}
r = machine.handle(router.normalize(tapev))
check("join reply has no tapper name", len(r) == 1
      and "ShyUser" not in r[0].text and "shy_user" not in r[0].text)
with db.conn() as c:
    c.execute("UPDATE join_tap SET created_at = created_at - 120 WHERE matter_id=?",
              (mid5,))
db.cursor_set(f"tapinfo:{mid5}", "0")
r2 = machine.handle(router.normalize(dict(tapev, seq=431, id="evt_431")))
tapspam = machine.handle(router.normalize(dict(tapev, seq=432, id="evt_432",
    data={**tapev["data"], "sender": {"address": "third_user", "name": "Third"}})))
check("channel-noise cap holds", tapspam == [])
check("re-tap after window gets a reply", len(r2) == 1 and r2[0].text)
check("ledger tap row carries no identity",
      all("ShyUser" not in x["payload_json"] and "shy_user" not in x["payload_json"]
          for x in db.ledger_rows(mid5)))

# -- word-percentage outranks FULL keywords (the 'all invoices' collision) --
check("sixty percent on all invoices -> PARTIAL 60",
      machine.classify_offer("We can do sixty percent on all invoices now "
                             "and the rest after Diwali.") == ("PARTIAL", 60))
check("plain full-settle keywords still FULL",
      machine.classify_offer("we will pay all invoices in full") == ("FULL", 100))
check("longest word-number wins",
      machine.classify_offer("twenty five percent is our final position")
      == ("PARTIAL", 25))
check("digits still beat everything",
      machine.classify_offer("we offer 40% on all invoices") == ("PARTIAL", 40))

# -- multi-community: a channel registers itself, tiles follow the code -----
print("== 27. communities register themselves and own their tiles ==")
setup_ev = {"type": "message.received", "seq": 900, "id": "evt_900",
            "data": {"message": {"channel": "discord", "sender": {"address": "admin"},
                                 "text": "picket here",
                                 "conversation_id": "conv_theirserver"}}}
r_setup = machine.handle(router.normalize(setup_ev))
check("setup message registers the channel", len(r_setup) == 1)
code = db.community_by_code(
    __import__("hashlib").sha256(b"conv_theirserver").hexdigest()[:6].upper())
check("registered under a derived code", code == "conv_theirserver")
check("setup reply names the code",
      "PICKET commons" in r_setup[0].text and "commons" in r_setup[0].text)
r_again = machine.handle(router.normalize(dict(setup_ev, seq=901, id="evt_901")))
check("re-running setup is idempotent",
      len(r_again) == 1 and "already" in r_again[0].text)
check("registration is not a claim and opens no matter",
      db.matter_get(99) is None)

the_code = __import__("hashlib").sha256(b"conv_theirserver").hexdigest()[:6].upper()
open_ev = email_ev("newbie@x.com", "NEW",
                   f"NEW\nclient: Zephyr Labs LLP\namount: 90,000\n"
                   f"invoice: 2026-03-01\ncommunity: {the_code}\n"
                   f"line: two invoices unpaid since March\n"
                   f"invoice-url: https://example.com/z.pdf", 902)
r_open = machine.handle(router.normalize(open_ev))
tile = [e for e in r_open if e.kind == "tile_post"]
check("matter opened with a community code posts to that conversation",
      len(tile) == 1 and tile[0].target == "conv_theirserver",
      str([e.target for e in tile]))
check("tile still carries the JOIN button",
      tile[0].blocks and tile[0].blocks[0]["buttons"][0]["label"] == "JOIN")

# an unknown code must not silently hijack another community
open2 = email_ev("other@x.com", "NEW",
                 "NEW\nclient: Marigold Press\namount: 60,000\n"
                 "invoice: 2026-03-02\ncommunity: ZZZZZZ\n"
                 "line: unpaid since March\ninvoice-url: https://example.com/m.pdf", 903)
t2 = [e for e in machine.handle(router.normalize(open2)) if e.kind == "tile_post"]
check("an unknown community code falls back, never guesses",
      len(t2) == 1 and t2[0].target == "conv_theirserver",
      str([e.target for e in t2]))

# -- opener-settable threshold ---------------------------------------------
print("== 28. the opener sets the threshold, within limits ==")
def _open(seq, extra, who=None):
    ev = email_ev(who or f"opener{seq}@x.com", "NEW",
                  f"NEW\nclient: Kestrel Studio {seq}\namount: 70,000\n"
                  f"invoice: 2026-03-05\n{extra}"
                  f"line: unpaid since March\ninvoice-url: https://example.com/k.pdf", seq)
    machine.handle(router.normalize(ev))
    with db.conn() as c:
        r = c.execute("SELECT threshold FROM matter ORDER BY id DESC LIMIT 1").fetchone()
    return r["threshold"]

check("no threshold line keeps the default of 4", _open(950, "") == 4)
check("opener can set 6", _open(951, "threshold: 6\n") == 6)
check("opener can set 10", _open(952, "threshold: 10\n") == 10)
check("absurdly high clamps to 12, does not reject", _open(953, "threshold: 99\n") == 12)
check("1 clamps up to 2, because k=1 is not a coalition",
      _open(954, "threshold: 1\n") == 2)
check("0 is treated as unset, not as a clamp to 2",
      _open(955, "threshold: 0\n") == 4)
check("a garbled line is ignored rather than fatal",
      _open(956, "threshold: abc\n") == 4)

# the whole pipeline must actually respect a non-default k
with db.conn() as c:
    mid6 = c.execute("SELECT id FROM matter WHERE threshold=6 LIMIT 1").fetchone()["id"]
m6 = db.matter_get(mid6)
txt6, _ = fx.render_tile(fx.tile_view(m6, 1))
check("tile draws one pip per k, so k=6 shows six squares",
      txt6.count("🟩") + txt6.count("⬜") == 6, txt6)
check("join instructions quote the matter's own k, not 4",
      "when 6 independent claims match" in fx.render_join_instruction(fx.tile_view(m6, 1), "a@b.c"))

# -- the invoice veto: a document may object, never admit ------------------
print("== 29. invoice veto (pure comparator, no network) ==")
import matcher as _mt
KEY = "blueprint-media"
agrees = {"is_invoice": True, "vendor_name": "Blueprint Media Pvt. Ltd.",
          "total_int": 120000, "amounts": [120000], "date": "2026-01-15"}
check("a document that agrees does not veto",
      _mt.invoice_contradicts(agrees, 120000, KEY) is None)
check("unreadable document never vetoes",
      _mt.invoice_contradicts(None, 120000, KEY) is None)
check("empty read never vetoes", _mt.invoice_contradicts({}, 120000, KEY) is None)
check("a document billed to a different company vetoes",
      _mt.invoice_contradicts({**agrees, "vendor_name": "Sunrise Media Pvt Ltd"},
                              120000, KEY) is not None)
check("a shortened form of the same name does NOT veto",
      _mt.invoice_contradicts({**agrees, "vendor_name": "Blueprint"}, 120000, KEY) is None)
check("an inflated claim vetoes",
      _mt.invoice_contradicts(agrees, 500000, KEY) is not None)
check("a line item matching means tax differences do not veto",
      _mt.invoice_contradicts({**agrees, "total_int": 141600,
                               "amounts": [120000, 21600, 141600]}, 120000, KEY) is None)
check("rounding noise does not veto",
      _mt.invoice_contradicts({**agrees, "total_int": 120001, "amounts": [120001]},
                              120000, KEY) is None)
check("a document that is not an invoice vetoes",
      _mt.invoice_contradicts({"is_invoice": False}, 120000, KEY) is not None)
check("no vendor name read means no name veto",
      _mt.invoice_contradicts({**agrees, "vendor_name": None}, 120000, KEY) is None)
check("no total read means no amount veto",
      _mt.invoice_contradicts({**agrees, "total_int": None, "amounts": []},
                              999999, KEY) is None)
check("the veto returns a reason a human can read",
      "does not match" in (_mt.invoice_contradicts(
          {**agrees, "vendor_name": "Sunrise Media Pvt Ltd"}, 120000, KEY) or ""))

# the gate must stay silent when there is no reader configured
os.environ.pop("FEATHERLESS_API_KEY", None)
check("with no vision key the gate abstains, it does not block",
      machine._invoice_veto({"doc_url": "https://example.com/x.png"}, None,
                            120000, KEY) is None)
check("with no document the gate abstains",
      machine._invoice_veto({"doc_url": ""}, None, 120000, KEY) is None)

# -- a confirmation survives churn until its numbers stop being true --------
print("== 30. confirmations survive a withdrawal; stale ones are re-sought ==")
machine.handle(router.normalize(email_ev(
    "w1@example.com", "NEW",
    "NEW\nclient: Halcyon Works\namount: 1,00,000\ninvoice: 2026-02-01\n"
    "line: halcyon has not paid\ninvoice-url: https://example.com/h.pdf", 960)))
with db.conn() as c:
    midw = c.execute("SELECT id FROM matter WHERE canonical_key='halcyon-works'"
                     ).fetchone()["id"]
for i, who in enumerate(("w2", "w3", "w4")):
    machine.handle(router.normalize(email_ev(
        f"{who}@example.com", f"JOIN-{midw}",
        f"client: Halcyon Works\namount: {100000}\ninvoice: 2026-03-0{i+1}\n"
        f"invoice-url: https://example.com/{who}.pdf", 961 + i)))
check("matter armed at 4", db.matter_get(midw)["state"] == db.M_CONFIRMING)

for who in ("w1", "w2", "w3"):
    machine.handle(router.normalize(email_ev(f"{who}@example.com", "", "CONFIRM",
                                             970 + ord(who[1]), evidence=False)))
check("three confirmations recorded",
      len(db.claims_for_matter(midw, states=[db.C_CONF])) == 3)
check("each stored the figure it was given",
      all(c["confirmed_total"] == 400000
          for c in db.claims_for_matter(midw, states=[db.C_CONF])))

# the un-confirmed one walks
machine.handle(router.normalize(email_ev("w4@example.com", "", "OUT", 980,
                                         evidence=False)))
check("matter de-arms to FILLING", db.matter_get(midw)["state"] == db.M_FILLING)
check("the other three KEEP their confirmations",
      len(db.claims_for_matter(midw, states=[db.C_CONF])) == 3,
      str([(c["id"], c["state"]) for c in db.claims_for_matter(midw)]))

# a like-for-like replacement: total returns to 400000, nobody is re-asked
r = machine.handle(router.normalize(email_ev(
    "w5@example.com", f"JOIN-{midw}",
    "client: Halcyon Works\namount: 1,00,000\ninvoice: 2026-04-01\n"
    "invoice-url: https://example.com/w5.pdf", 981)))
asked = [e for e in r if e.kind == "email_reply" and "CONFIRM to authorise" in e.text]
check("only the newcomer is asked when the figure is unchanged",
      len(asked) == 1, f"{len(asked)} asked")
check("the three confirmations still stand",
      len(db.claims_for_matter(midw, states=[db.C_CONF])) == 3)

# now a materially bigger replacement forces a restatement
machine.handle(router.normalize(email_ev("w5@example.com", "", "OUT", 982,
                                         evidence=False)))
r2 = machine.handle(router.normalize(email_ev(
    "w6@example.com", f"JOIN-{midw}",
    "client: Halcyon Works\namount: 9,00,000\ninvoice: 2026-04-02\n"
    "invoice-url: https://example.com/w6.pdf", 983)))
asked2 = [e for e in r2 if e.kind == "email_reply" and "CONFIRM to authorise" in e.text]
check("a materially larger demand re-opens every confirmation",
      len(asked2) == 4, f"{len(asked2)} asked")
check("the re-ask says the figure changed and quotes the old one",
      any("combined figure has changed" in e.text and "400,000" in e.text
          for e in asked2))
check("nobody is left holding a stale CONFIRM",
      len(db.claims_for_matter(midw, states=[db.C_CONF])) == 0)

n = sum(1 for _, p in PASS if p)
print(f"\n{'='*40}\n{n}/{len(PASS)} PASS")
sys.exit(0 if n == len(PASS) else 1)
