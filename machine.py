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
        "client_reply": _client_reply,
        "public_message": _public_message,
    }.get(k)
    return fn(ev) if fn else []


def _oldest_days(claims):
    import datetime
    days = []
    for c in claims:
        try:
            d = datetime.date.fromisoformat((c["invoice_date"] or "").strip())
            days.append((datetime.date.today() - d).days)
        except ValueError:
            pass
    return max(days) if days else 0


def tick() -> list:
    """DEMAND_READY + client contact on file -> fire the demand, exactly once.

    The four confirms ARE the human authorisation for this irreversible step;
    outbox dedup makes it crash-safe against double-send."""
    out = []
    with db.conn() as c:
        ready = [r["id"] for r in c.execute(
            "SELECT id FROM matter WHERE state=? AND client_email IS NOT NULL",
            (db.M_READY,))]
    for mid in ready:
        m = db.matter_get(mid)
        claims = db.claims_for_matter(mid, states=[db.C_CONF])
        if len(claims) < m["threshold"]:
            continue
        seqs = sorted({r["caspian_seq"] for r in db.ledger_rows(mid)
                       if r["kind"] in ("claim_submitted", "claim_matched")
                       and r["caspian_seq"]})
        text = fx.render_demand(
            fx.client_view(m, claims, _oldest_days(claims), seqs), INTAKE_ADDRESS)
        m = db.matter_update(mid, m["version"], db.M_SENT)
        for cl in claims:
            db.claim_update(cl["id"], cl["version"], db.C_REL)
        db.ledger_append(mid, "demand_sent",
                         {"count": len(claims),
                          "total": sum(c["amount_int"] or 0 for c in claims),
                          "admission_seqs": list(seqs)})
        out.append(fx.Effect("email_cold", m["client_email"], text=text,
                             matter_id=mid, dedup_key=f"demand:{mid}"))
    return out


def classify_offer(text):
    import re as _re
    t = (text or "").lower()
    first = t.split()[0].upper() if t.split() else ""
    if first == "STOP":
        return "STOP", None
    if "dispute" in t:
        return "DISPUTE", None
    mm = _re.search(r"(\d{1,3})\s*%", t)
    if mm:
        p = int(mm.group(1))
        return ("FULL", 100) if p >= 100 else ("PARTIAL", p)
    if "half" in t:
        return "PARTIAL", 50
    if any(w in t for w in ("in full", "settle all", "pay all", "all invoices",
                            "all four", "full amount")):
        return "FULL", 100
    if any(w in t for w in ("refuse", "will not pay", "won't pay", "no payment")):
        return "REFUSE", None
    return "OTHER", None


def _client_reply(ev):
    mid = ev["matter_id"]
    m = db.matter_get(mid)
    if not m or m["state"] not in (db.M_SENT, db.M_NEG):
        return []
    if not m["client_conversation_id"] and ev.get("conversation_id"):
        m = db.matter_update(mid, m["version"], None,
                             client_conversation_id=ev["conversation_id"])
    kind, pct = (matcher.llm_classify_offer(ev.get("text"))
                 or classify_offer(ev.get("text")))
    db.ledger_append(mid, "client_reply", {"class": kind, "pct": pct},
                     ev.get("seq"), ev.get("event_id"))
    if m["state"] == db.M_SENT:
        m = db.matter_update(mid, m["version"], db.M_NEG)

    if kind == "STOP":
        db.ledger_append(mid, "client_stop", {}, ev.get("seq"), ev.get("event_id"))
        return [fx.Effect("email_reply", ev["conversation_id"],
                          text="Understood. Name the single address you want this matter "
                               "routed to, and all future correspondence goes there only.")]
    if kind in ("DISPUTE", "REFUSE", "OTHER"):
        return [fx.Effect("email_reply", ev["conversation_id"],
                          text="Noted. To resolve, state a concrete offer — e.g. 'we will "
                               "settle in full' or 'we offer 60%' — or name the specific "
                               "invoice amount you dispute; that claim is then handled "
                               "separately and excluded from the combined figure.")]

    # FULL / PARTIAL -> sealed relay, one lane each
    pips, total = _pips(mid), _total(mid)
    out = []
    for c in db.claims_for_matter(mid, states=[db.C_REL]):
        out.append(fx.Effect("email_reply", c["claimant_conversation_id"],
                             text=fx.render_offer_relay(
                                 fx.claimant_view(m, c, pips, total), pct),
                             matter_id=mid,
                             dedup_key=f"relay:{mid}:{c['id']}:{pct}"))
    db.ledger_append(mid, "offer_relayed", {"pct": pct, "lanes": len(out)},
                     ev.get("seq"), ev.get("event_id"))
    out.append(fx.Effect("email_reply", ev["conversation_id"],
                         text=f"Relayed to all {len(out)} parties independently. "
                              f"Each answers for themselves; none sees the others."))
    return out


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
    if ev.get("contact"):
        m = db.matter_update(mid, m["version"], None, client_email=ev["contact"])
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
    if word in ("ACCEPT", "REJECT") and c["state"] == db.C_REL:
        db.claim_update(c["id"], c["version"],
                        db.C_ACC if word == "ACCEPT" else db.C_REJ)
        db.ledger_append(mid, "claimant_decision", {"claim": c["id"], "word": word},
                         ev.get("seq"), ev.get("event_id"))
        out = [fx.Effect("email_reply", ev["conversation_id"],
                         text=("Accepted — your claim is settled on those terms."
                               if word == "ACCEPT" else
                               "Rejected — your claim stays open and expects full payment."))]
        undecided = db.claims_for_matter(mid, states=[db.C_REL])
        if not undecided and m["state"] == db.M_NEG:
            acc = len(db.claims_for_matter(mid, states=[db.C_ACC]))
            rej = len(db.claims_for_matter(mid, states=[db.C_REJ]))
            final = (db.M_FULL if rej == 0 else db.M_PART if acc else db.M_STALL)
            m = db.matter_update(mid, m["version"], final)
            db.ledger_append(mid, "resolved", {"accepted": acc, "rejected": rej,
                                               "state": final},
                             ev.get("seq"), ev.get("event_id"))
            closing = fx.render_closing(mid, acc, rej)
            target = m["client_conversation_id"]
            out.append(fx.Effect("email_reply" if target else "email_cold",
                                 target or m["client_email"], text=closing,
                                 matter_id=mid, dedup_key=f"closing:{mid}"))
            out.append(_tile_effect(m, _pips(mid)))
        return out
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
