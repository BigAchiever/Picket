"""Effectful shell: Caspian client wrapper + effect executor + events poller.

All verified quirks live here and nowhere else:
- the gateway 403s urllib's default User-Agent -> browser UA on raw REST
- initiate() returns 202 with NO conversation_id -> ids harvested off message.sent
- SDK initiate() sends text only -> cold sends with blocks go via raw POST
- edit(message_id, text) edits text; the button survives (verified live)
- button taps arrive as interaction.received, never on on_message
"""
import os, json, time, urllib.request
from pathlib import Path

for _l in Path(".env").read_text().splitlines() if Path(".env").exists() else []:
    if "=" in _l and not _l.startswith("#"):
        k, v = _l.split("=", 1)
        if v.strip():
            os.environ.setdefault(k.strip(), v.strip())

import db, router, machine, matcher

BASE = os.environ.get("CASPIAN_BASE_URL", "https://api.trycaspianai.com")
KEY = os.environ["CASPIAN_API_KEY"]
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120 Safari/537.36")

_client = None
CONN = {}


def api(path, method="GET", body=None):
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
def execute(effect):
    """Run one Effect. Returns provider result or None (skipped by dedup)."""
    if effect.dedup_key and not db.outbox_claim(effect.matter_id, effect.kind,
                                                effect.dedup_key):
        return None
    c = client()
    if effect.kind == "tile_edit":
        return c.edit(effect.target, effect.text)
    if effect.kind == "tile_post":
        return api(f"/v1/connections/{CONN['discord']}/initiate", "POST",
                   {"recipient": effect.target, "blocks": effect.blocks})
    if effect.kind in ("tile_reply", "email_reply"):
        return c.send_message(effect.target, text=effect.text)
    if effect.kind == "email_cold":
        return api(f"/v1/connections/{CONN['email']}/initiate", "POST",
                   {"recipient": effect.target, "text": effect.text})
    raise ValueError(effect.kind)


# ---------------------------------------------------------------- poller
def bind_sent(ev):
    """message.sent -> bind tile ids / client conversation ids as they mint."""
    m = (ev.get("data") or {}).get("message") or {}
    conv, mid_msg = m.get("conversation_id"), m.get("id")
    channel = (m.get("channel") or "").lower()
    recips = [r.get("address") for r in (m.get("recipients") or [])]
    if channel == "discord":
        with db.conn() as c:
            c.execute("UPDATE matter SET tile_message_id=COALESCE(tile_message_id,?),"
                      " tile_conversation_id=COALESCE(tile_conversation_id,?)"
                      " WHERE discord_channel_id IN (%s)" %
                      ",".join("?" * len(recips)),
                      (mid_msg, conv, *recips)) if recips else None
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
        if ev.get("type") == "message.sent":
            bind_sent(ev)
        else:
            typed = router.normalize(ev)
            if typed:
                for eff in machine.handle(typed):
                    res = execute(eff)
                    out.append((eff.kind, res))
        db.cursor_set("events_seq", max(before, seq))
        before = max(before, seq)
    for eff in machine.tick():
        out.append((eff.kind, execute(eff)))
    return out


def run(poll_interval=3.0):
    db.init()
    connect()
    print(f"PICKET live · email={CONN['email_address']} · discord conn={CONN['discord']}",
          flush=True)
    print("  " + matcher.warmup(), flush=True)
    while True:
        try:
            for kind, res in poll_once():
                print(f"  -> {kind}: {json.dumps(res)[:120] if res else 'dedup-skip'}",
                      flush=True)
        except Exception as e:
            print(f"  [poll err] {type(e).__name__}: {str(e)[:150]}", flush=True)
        time.sleep(poll_interval)


if __name__ == "__main__":
    run()
