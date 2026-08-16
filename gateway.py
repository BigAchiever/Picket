"""Effectful shell: Caspian client wrapper + effect executor + events poller.

All verified quirks live here and nowhere else:
- the gateway 403s urllib's default User-Agent -> browser UA on raw REST
- initiate() returns 202 with NO conversation_id -> ids harvested off message.sent
- SDK initiate() sends text only -> cold sends with blocks go via raw POST
- edit(message_id, text) edits text; the button survives (verified live)
- button taps arrive as interaction.received, never on on_message
"""
import os, json, time, urllib.request

import envfile

envfile.load()

import db, router, machine, matcher

BASE = os.environ.get("CASPIAN_BASE_URL", "https://api.trycaspianai.com")
# Read lazily, not at import: tests/test_spine.py imports this module to
# assert the transport layer never leaks into the core, and that suite is
# meant to run with no key and no network at all.
KEY = os.environ.get("CASPIAN_API_KEY")
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120 Safari/537.36")

_client = None
CONN = {}


def api(path, method="GET", body=None):
    if not KEY:
        raise SystemExit("picket: CASPIAN_API_KEY is not set — copy .env.example "
                         "to .env and fill it (see README's 'Run it'). The offline "
                         "suite, tests/test_spine.py, needs no key at all.")
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(BASE + path, data=data, method=method,
                               headers={"Authorization": f"Bearer {KEY}",
                                        "User-Agent": UA,
                                        "Content-Type": "application/json"})
    try:
        return json.load(urllib.request.urlopen(r, timeout=30))
    except urllib.error.HTTPError as e:
        return {"__err__": e.code, "body": e.read().decode()[:300]}


def rows(x):
    if isinstance(x, dict):
        for k in ("items", "data", "events"):
            if k in x and isinstance(x[k], list):
                return x[k]
        return []
    return x if isinstance(x, list) else []


def client():
    global _client
    if _client is None:
        from caspian_sdk import CommClient
        _client = CommClient()
    return _client


def connect():
    c = client()
    em = c.connect_email(username="picket")
    CONN["email"] = em["id"]
    CONN["email_address"] = em["address"]
    dc = c.connect_discord(bot_token=os.environ["DISCORD_BOT_TOKEN"])
    CONN["discord"] = dc["id"]
    assert "initiate" in em.get("capabilities", []), "email lost initiate"
    assert "interactions" in dc.get("capabilities", []), "discord lost interactions"
    return CONN


# ---------------------------------------------------------------- effects
def _stamp(effect, result):
    if effect.dedup_key:
        with db.conn() as c:
            c.execute("UPDATE outbox SET sent_at=?, provider_message_id=?"
                      " WHERE dedup_key=?",
                      (time.time(),
                       result.get("id") if isinstance(result, dict) else None,
                       effect.dedup_key))
    return result


def _release(dedup_key):
    """A failed send must NOT burn its dedup key — drop the unsent claim."""
    if dedup_key:
        with db.conn() as c:
            c.execute("DELETE FROM outbox WHERE dedup_key=? AND sent_at IS NULL",
                      (dedup_key,))


def _send(effect):
    c = client()
    if effect.kind == "tile_edit":
        return c.edit(effect.target, effect.text)
    if effect.kind == "tile_post":
        # Send text AND blocks. Caspian's Discord renderer drops a card's
        # `body`, so the tile's actual content (line, band, pips) has to ride
        # in `text` or the first post shows an empty card. Edits are text-only,
        # which is why the tile only looked right from the second pip onward.
        if effect.target.startswith("conv_"):
            # A community that registered itself from inside its own channel.
            # send_message is the only way to reach a channel we were never
            # told the id of, and it carries blocks, so the button survives.
            return c.send_message(effect.target, text=effect.text,
                                  blocks=effect.blocks)
        return api(f"/v1/connections/{CONN['discord']}/initiate", "POST",
                   {"recipient": effect.target, "text": effect.text,
                    "blocks": effect.blocks})
    if effect.kind in ("tile_reply", "email_reply"):
        return c.send_message(effect.target, text=effect.text)
    if effect.kind == "email_cold":
        return api(f"/v1/connections/{CONN['email']}/initiate", "POST",
                   {"recipient": effect.target, "text": effect.text})
    raise ValueError(effect.kind)


def execute(effect):
    """Run one Effect. Success stamps the outbox row; ANY failure releases the
    dedup claim so recovery can re-fire it. Returns provider result, an
    {"__err__": ...} dict on HTTP failure, or None (dedup skip)."""
    if effect.dedup_key and not db.outbox_claim(effect.matter_id, effect.kind,
                                                effect.dedup_key):
        return None
    try:
        result = _send(effect)
    except Exception:
        _release(effect.dedup_key)
        raise
    if isinstance(result, dict) and "__err__" in result:
        _release(effect.dedup_key)
        print(f"  [send failed] {effect.kind} -> HTTP {result['__err__']}; "
              f"dedup key released for retry", flush=True)
        return result
    return _stamp(effect, result)


# ---------------------------------------------------------------- poller
def bind_sent(ev):
    """message.sent -> bind tile ids / client conversation ids as they mint."""
    m = (ev.get("data") or {}).get("message") or {}
    conv, mid_msg = m.get("conversation_id"), m.get("id")
    channel = (m.get("channel") or "").lower()
    recips = [r.get("address") for r in (m.get("recipients") or [])]
    if channel == "discord":
        with db.conn() as c:
            for r in recips:
                c.execute("UPDATE matter SET tile_message_id=COALESCE(tile_message_id,?),"
                          " tile_conversation_id=COALESCE(tile_conversation_id,?)"
                          " WHERE discord_channel_id=?", (mid_msg, conv, r))
    if channel == "email":
        with db.conn() as c:
            for r in recips:
                c.execute("UPDATE matter SET client_conversation_id=?"
                          " WHERE lower(client_email)=lower(?)"
                          " AND client_conversation_id IS NULL", (conv, r))


def poll_once():
    before = int(db.cursor_get("events_seq", "0"))
    out = []
    for ev in rows(api(f"/v1/events?after_seq={before}")):
        seq = ev.get("seq", before)
        try:
            if ev.get("type") == "message.sent":
                bind_sent(ev)
            else:
                typed = router.normalize(ev)
                if typed:
                    for eff in machine.handle(typed):
                        res = execute(eff)
                        out.append((eff.kind, res))
        except Exception as e:
            # poison-event quarantine: log, skip, keep the cursor moving.
            # dedup keys make any partial effects safe to re-fire.
            print(f"  [event {ev.get('seq')} quarantined] "
                  f"{type(e).__name__}: {str(e)[:120]}", flush=True)
        db.cursor_set("events_seq", max(before, seq))
        before = max(before, seq)
    for eff in machine.tick():
        out.append((eff.kind, execute(eff)))
    return out


def run(poll_interval=1.0):
    db.init()
    connect()
    print(f"PICKET live · email={CONN['email_address']} · discord conn={CONN['discord']}",
          flush=True)
    print("  " + matcher.warmup(), flush=True)
    for eff in machine.recover():
        execute(eff)
    FRIENDLY = {"tile_post": "🧱 tile posted", "tile_edit": "🧱 tile updated",
                "tile_reply": "💬 channel reply", "email_reply": "📧 sealed email",
                "email_cold": "🚀 COLD SEND (demand/outreach)"}
    while True:
        try:
            for kind, res in poll_once():
                tag = FRIENDLY.get(kind, kind)
                ok = "dedup-skip" if res is None else \
                     f"FAILED HTTP {res['__err__']}" if isinstance(res, dict) and "__err__" in res \
                     else "sent"
                print(f"  {tag} · {ok}", flush=True)
        except Exception as e:
            print(f"  [poll err] {type(e).__name__}: {str(e)[:150]}", flush=True)
        time.sleep(poll_interval)


if __name__ == "__main__":
    run()
