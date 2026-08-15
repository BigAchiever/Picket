"""PICKET core: typed event -> state transitions -> Effects.

Pure with respect to the network: reads/writes SQLite, returns Effect objects.
gateway.py executes them. Every transition is CAS-guarded; every step lands in
the hash-chained ledger with the triggering Caspian seq/event_id.
"""
import os
import db, matcher, effects as fx

INTAKE_ADDRESS = "picket@agents.trycaspianai.com"
DISCORD_CHANNEL = os.environ.get("PICKET_DISCORD_CHANNEL", "890316700136914976")


def _pips(mid):
    return len(db.claims_for_matter(mid, states=[db.C_VER, db.C_CPEND, db.C_CONF,
                                                 db.C_REL, db.C_ACC]))


def _total(mid):
    return sum(c["amount_int"] or 0
               for c in db.claims_for_matter(mid, states=[db.C_VER, db.C_CPEND,
                                                          db.C_CONF, db.C_REL, db.C_ACC]))


def _overdue_band(invoice_date):
    import datetime
    try:
        d = datetime.date.fromisoformat((invoice_date or "").strip())
        days = (datetime.date.today() - d).days
        return "180d+" if days >= 180 else "90d+" if days >= 90 else \
               "30d+" if days >= 30 else f"{max(days,0)}d"
    except ValueError:
        return ""


def _tile_effect(matter, pips):
    view = fx.tile_view(matter, pips)
    text, blocks = fx.render_tile(view)
    if matter.get("tile_message_id"):
        return fx.Effect("tile_edit", matter["tile_message_id"], text=text,
                         matter_id=matter["id"])
    return fx.Effect("tile_post", matter.get("discord_channel_id") or "", text=text,
                     blocks=blocks, matter_id=matter["id"],
                     dedup_key=f"tile:{matter['id']}")


def handle(ev: dict) -> list:
    k = ev.get("kind")
    fn = {
        "open_matter": _open_matter,
        "join_tap": _join_tap,
        "intake": _intake,
        "claimant_word": _claimant_word,
        "public_message": _public_message,
    }.get(k)
    return fn(ev) if fn else []


# ---------------------------------------------------------------- handlers
def _open_matter(ev):
    key = matcher.slug(ev.get("client_name_raw") or "")
    if not key or not ev.get("amount_int"):
        return [fx.Effect("email_reply", ev["conversation_id"],
                          text="To open a matter, include lines 'client: <name>' and "
                               "'amount: <figure>', plus 'line: <one public sentence in "
                               "your own words>'. Attach the invoice.")]
    amt = ev["amount_int"]
    band = ("< ₹50k" if amt < 50_000 else "₹50k–2L" if amt < 200_000 else "₹2L+")
    mid = db.matter_create(key, ev.get("consent_line") or "unpaid invoice, still chasing",
                           sector=ev.get("sector", ""), amount_band=band,
                           overdue_band=_overdue_band(ev.get("invoice_date", "")),
                           discord_channel_id=DISCORD_CHANNEL)
    m = db.matter_update(mid, 0, db.M_FILLING)
    cid = db.claim_create(ev["sender_address"], ev["client_name_raw"], key,
                          amt, ev.get("invoice_date", ""), ev.get("evidence", False),
                          desc_text=ev.get("text", ""), matter_id=mid,
                          claimant_conversation_id=ev["conversation_id"])
    c = db.claim_get(cid)
    db.claim_update(cid, c["version"], db.C_MATCH)
    c = db.claim_get(cid)
    out = []
    if c["evidence_attached"]:
        db.claim_update(cid, c["version"], db.C_VER)
    else:
        out.append(fx.Effect("email_reply", ev["conversation_id"],
                             text=f"Matter #{mid} opened, but your claim needs the invoice "
                                  f"attached before it counts. Reply with it attached."))
    db.ledger_append(mid, "matter_opened",
                     {"canonical_key": key, "amount_band": band},
                     ev.get("seq"), ev.get("event_id"))
    db.ledger_append(mid, "claim_submitted",
                     {"claim": cid, "amount": amt, "evidence": c["evidence_attached"]},
                     ev.get("seq"), ev.get("event_id"))
    m = db.matter_get(mid)
    out.append(_tile_effect(m, _pips(mid)))
    out.append(fx.Effect("email_reply", ev["conversation_id"],
                         text=fx.render_claimant_receipt(
                             fx.claimant_view(m, db.claim_get(cid), _pips(mid), _total(mid)))
                         + f"\nShare the Discord tile; each JOIN needs to name the client "
                           f"independently."))
    return out


def _join_tap(ev):
    mid = ev["matter_id"]
    m = db.matter_get(mid)
    if not m:
        return []
    first = db.tap_record(mid, ev["sender_address"], ev.get("seq"), ev.get("event_id"))
    if not first:
        return []          # double-tap dedup (verified live: users tap twice)
    db.ledger_append(mid, "public_join_tapped",
                     {"tapper": ev.get("sender_name") or "someone"},
                     ev.get("seq"), ev.get("event_id"))
    view = fx.tile_view(m, _pips(mid))
    return [fx.Effect("tile_reply", ev["conversation_id"],
                      text=fx.render_join_instruction(view, INTAKE_ADDRESS,
                                                      ev.get("sender_name") or "there"),
                      matter_id=mid)]


def _intake(ev):
    mid = ev["matter_id"]
    m = db.matter_get(mid)
    if not m:
        return [fx.Effect("email_reply", ev["conversation_id"],
                          text=f"No open matter #{mid}.")]
    if db.claim_by_email(ev["sender_address"], matter_id=mid):
        return [fx.Effect("email_reply", ev["conversation_id"],
                          text=f"You already have a claim in matter #{mid}.")]
    if not ev.get("client_name_raw") or not ev.get("amount_int"):
        return [fx.Effect("email_reply", ev["conversation_id"],
                          text="Include lines 'client: <name as you know it>' and "
                               "'amount: <figure>', and attach the invoice.")]

    # --- admission: deterministic key match; LLM may only map or veto
    key = matcher.slug(ev["client_name_raw"])
    if key != m["canonical_key"]:
        key = matcher.llm_map_to_key(ev["client_name_raw"], [m["canonical_key"]]) or key

    cid = db.claim_create(ev["sender_address"], ev["client_name_raw"], key,
                          ev["amount_int"], ev.get("invoice_date", ""),
                          ev.get("evidence", False), desc_text=ev.get("text", ""),
                          matter_id=mid, claimant_conversation_id=ev["conversation_id"])
    c = db.claim_get(cid)
    out = []

    if key != m["canonical_key"]:
        db.claim_update(cid, c["version"], db.C_UHOLD)
        db.ledger_append(mid, "claim_unmatched", {"claim": cid},
                         ev.get("seq"), ev.get("event_id"))
        return [fx.Effect("email_reply", ev["conversation_id"],
                          text="The client you named does not match this matter. "
                               "Your submission is held, sealed, and nothing was shared.")]

    vetoed = any(matcher.embed_veto(c["desc_text"], other["desc_text"])
                 for other in db.claims_for_matter(mid, states=[db.C_VER])
                 if other["id"] != cid)
    if vetoed:
        db.claim_update(cid, c["version"], db.C_VHOLD)
        db.ledger_append(mid, "claim_vetoed", {"claim": cid},
                         ev.get("seq"), ev.get("event_id"))
        return [fx.Effect("email_reply", ev["conversation_id"],
                          text="Your claim names the right client but reads inconsistently "
                               "with the matter; it is held for review, sealed.")]

    db.claim_update(cid, c["version"], db.C_MATCH)
    c = db.claim_get(cid)
    db.ledger_append(mid, "claim_matched", {"claim": cid, "amount": ev["amount_int"]},
                     ev.get("seq"), ev.get("event_id"))
    if not c["evidence_attached"]:
        return out + [fx.Effect("email_reply", ev["conversation_id"],
                                text="Matched — but the claim only counts once the invoice "
                                     "is attached. Reply with it attached.")]
    db.claim_update(cid, c["version"], db.C_VER)
    pips = _pips(mid)
    db.ledger_append(mid, "pip_filled", {"pips": pips, "of": m["threshold"]},
                     ev.get("seq"), ev.get("event_id"))
    out.append(_tile_effect(m, pips))
    out.append(fx.Effect("email_reply", ev["conversation_id"],
                         text=fx.render_claimant_receipt(
                             fx.claimant_view(m, db.claim_get(cid), pips, _total(mid)))))
    out += _maybe_threshold(m, ev)
    return out


def _maybe_threshold(m, ev):
    mid = m["id"]
    pips = _pips(mid)
    if pips < m["threshold"] or m["state"] != db.M_FILLING:
        return []
    m = db.matter_update(mid, m["version"], db.M_THRESHOLD)
    m = db.matter_update(mid, m["version"], db.M_CONFIRMING)
    db.ledger_append(mid, "threshold_met", {"pips": pips},
                     ev.get("seq"), ev.get("event_id"))
    out = []
    total = _total(mid)
    for c in db.claims_for_matter(mid, states=[db.C_VER]):
        db.claim_update(c["id"], c["version"], db.C_CPEND)
        out.append(fx.Effect("email_reply", c["claimant_conversation_id"],
                             text=fx.render_confirm_request(
                                 fx.claimant_view(m, c, pips, total)),
                             matter_id=mid,
                             dedup_key=f"confirm:{mid}:{c['id']}"))
    db.ledger_append(mid, "confirms_sent", {"count": len(out)},
                     ev.get("seq"), ev.get("event_id"))
    return out


def _claimant_word(ev):
    c = db.claim_get(ev["claim_id"])
    if not c or not c["matter_id"]:
        return []
    mid = c["matter_id"]
    m = db.matter_get(mid)
    word = ev["word"]
    if word == "CONFIRM" and c["state"] == db.C_CPEND:
        db.claim_update(c["id"], c["version"], db.C_CONF)
        db.ledger_append(mid, "claim_confirmed", {"claim": c["id"]},
                         ev.get("seq"), ev.get("event_id"))
        pend = db.claims_for_matter(mid, states=[db.C_CPEND])
        if not pend and m["state"] == db.M_CONFIRMING:
            db.matter_update(mid, m["version"], db.M_READY)
            db.ledger_append(mid, "demand_ready", {},
                             ev.get("seq"), ev.get("event_id"))
            return [fx.Effect("email_reply", ev["conversation_id"],
                              text="Confirmed. All claimants are in — the demand is armed.")]
        return [fx.Effect("email_reply", ev["conversation_id"],
                          text=f"Confirmed. Waiting on {len(pend)} more.")]
    if word == "OUT":
        db.claim_update(c["id"], c["version"], db.C_OUT)
        db.ledger_append(mid, "claim_withdrawn", {"claim": c["id"]},
                         ev.get("seq"), ev.get("event_id"))
        pips = _pips(mid)
        if m["state"] in (db.M_THRESHOLD, db.M_CONFIRMING) and pips < m["threshold"]:
            db.matter_update(mid, m["version"], db.M_FILLING)
        return [fx.Effect("email_reply", ev["conversation_id"],
                          text="Withdrawn. Your data stays sealed and is excluded."),
                _tile_effect(db.matter_get(mid), pips)]
    return []


def _public_message(ev):
    text = (ev.get("text") or "").lower()
    if not any(w in text for w in ("who", "kaun", "which client", "name")):
        return []
    with db.conn() as c:
        r = c.execute("SELECT id FROM matter ORDER BY id DESC LIMIT 1").fetchone()
    if not r:
        return []
    m = db.matter_get(r["id"])
    db.ledger_append(m["id"], "public_query_refused", {},
                     ev.get("seq"), ev.get("event_id"))
    return [fx.Effect("tile_reply", ev["conversation_id"],
                      text=fx.render_public_refusal(fx.tile_view(m, _pips(m["id"]))),
                      matter_id=m["id"])]
