"""PICKET core: typed event -> state transitions -> Effects.

Pure with respect to the network: reads/writes SQLite, returns Effect objects.
gateway.py executes them. Every transition is CAS-guarded; every step lands in
the hash-chained ledger with the triggering Caspian seq/event_id.
"""
import datetime, hashlib, os, re, time
import db, matcher, effects as fx

INTAKE_ADDRESS = os.environ.get("PICKET_EMAIL", "picket@agents.trycaspianai.com")
# Fallback commons for a single-server install. Communities normally register
# themselves from inside their own channel ("picket here"), which is the only
# way to learn a channel we were never told the id of.
DISCORD_CHANNEL = os.environ.get("PICKET_DISCORD_CHANNEL", "")

# A channel opts in by saying one of these in itself.
SETUP_WORDS = ("picket here", "picket setup", "!picket")

# How many matching claims arm the demand, and the bounds an opener may pick
# between. The floor is 2 because at k=1 there is no coalition at all.
K_MIN, K_MAX, K_DEFAULT = 2, 12, 4

# How far the combined figure may drift before a given confirmation is stale
# and has to be asked for again.
RESTATE_FRACTION = 0.20

# Spoken percentages the client may use instead of digits.
PCT_WORDS = {"ten": 10, "twenty": 20, "twenty five": 25, "twenty-five": 25,
             "thirty": 30, "forty": 40, "fifty": 50, "half": 50, "sixty": 60,
             "seventy": 70, "seventy five": 75, "seventy-five": 75,
             "eighty": 80, "ninety": 90}

PCT_DIGITS_RE = re.compile(r"(\d{1,3})\s*%")


def _pips(mid):
    return len(db.claims_for_matter(mid, states=[db.C_VER, db.C_CPEND, db.C_CONF,
                                                 db.C_REL, db.C_ACC]))


def _total(mid):
    return sum(c["amount_int"] or 0
               for c in db.claims_for_matter(mid, states=[db.C_VER, db.C_CPEND,
                                                          db.C_CONF, db.C_REL, db.C_ACC]))


def _overdue_band(invoice_date):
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
        "claimant_chat": _claimant_chat,
        "client_reply": _client_reply,
        "public_message": _public_message,
    }.get(k)
    return fn(ev) if fn else []


def _claimant_chat(ev):
    """Free-text follow-up from a known claimant. The one state it can change:
    a MATCHED claim missing evidence + a reply carrying evidence -> VERIFIED."""
    c = db.claim_get(ev["claim_id"])
    if not c or not c["matter_id"]:
        return []
    mid = c["matter_id"]
    m = db.matter_get(mid)
    if c["state"] == db.C_MATCH and ev.get("evidence"):
        if m["state"] != db.M_FILLING:
            return [fx.Effect("email_reply", ev["conversation_id"],
                              text="Evidence noted, but this matter is no longer "
                                   "accepting claims into the current demand.")]
        db.claim_update(c["id"], c["version"], None, evidence_attached=1)
        c = db.claim_get(c["id"])
        db.claim_update(c["id"], c["version"], db.C_VER)
        pips = _pips(mid)
        db.ledger_append(mid, "pip_filled", {"pips": pips, "of": m["threshold"]},
                         ev.get("seq"), ev.get("event_id"))
        out = [_tile_effect(m, pips),
               fx.Effect("email_reply", ev["conversation_id"],
                         text=fx.render_claimant_receipt(
                             fx.claimant_view(m, db.claim_get(c["id"]), pips,
                                              _total(mid))))]
        out += _maybe_threshold(m, ev)
        return out
    return [fx.Effect("email_reply", ev["conversation_id"],
                      text="Noted. Commands I act on: CONFIRM, OUT, ACCEPT, REJECT — "
                           "or attach your invoice if your claim is still missing it.")]


def _oldest_days(claims):
    days = []
    for c in claims:
        try:
            d = datetime.date.fromisoformat((c["invoice_date"] or "").strip())
            days.append((datetime.date.today() - d).days)
        except ValueError:
            pass
    return max(days) if days else 0


def _admission_seqs(mid):
    return sorted({r["caspian_seq"] for r in db.ledger_rows(mid)
                   if r["kind"] in ("claim_submitted", "claim_matched")
                   and r["caspian_seq"]})


def _demand_effect(m, claims):
    text = fx.render_demand(
        fx.client_view(m, claims, _oldest_days(claims), _admission_seqs(m["id"])),
        INTAKE_ADDRESS)
    return fx.Effect("email_cold", m["client_email"], text=text,
                     matter_id=m["id"], dedup_key=f"demand:{m['id']}")


def tick() -> list:
    """DEMAND_READY + client contact on file -> fire the demand, exactly once.

    The four confirms ARE the human authorisation for this irreversible step.
    State commits before the send; if the send fails or the process dies in
    between, execute() releases the dedup claim (or never made one) and
    recover() re-emits for M_SENT matters with no completed send on file —
    at-least-once delivery, with the outbox as the source of truth."""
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
        seqs = _admission_seqs(mid)
        m = db.matter_update(mid, m["version"], db.M_SENT)
        for cl in claims:
            db.claim_update(cl["id"], cl["version"], db.C_REL)
        db.ledger_append(mid, "demand_sent",
                         {"count": len(claims),
                          "total": sum(c["amount_int"] or 0 for c in claims),
                          "admission_seqs": list(seqs)})
        out.append(_demand_effect(m, claims))
    return out


def recover() -> list:
    """Startup reconciliation. First releases claimed-but-unsent outbox rows
    (crash leftovers), so re-emitted effects genuinely re-fire.

    Heals three crash windows: (a) matter stuck in THRESHOLD_MET before the
    CONFIRMING transition; (b) matter CONFIRMING with claims still VERIFIED or
    with confirm sends claimed but never sent; (c) matter DEMAND_SENT whose
    demand email has no completed send in the outbox."""
    released = db.outbox_release_unsent()
    if released:
        print(f"  [recover] released {released} claimed-but-unsent outbox rows",
              flush=True)
    out = []
    with db.conn() as c:
        sent_lost = [r["id"] for r in c.execute(
            "SELECT m.id FROM matter m WHERE m.state=? AND m.client_email IS NOT NULL"
            " AND NOT EXISTS (SELECT 1 FROM outbox o WHERE o.dedup_key='demand:'||m.id)",
            (db.M_SENT,))]
    for mid in sent_lost:
        mm = db.matter_get(mid)
        claims = db.claims_for_matter(mid, states=[db.C_REL, db.C_CONF])
        if claims:
            out.append(_demand_effect(mm, claims))
    with db.conn() as c:
        stuck = [r["id"] for r in c.execute(
            "SELECT id FROM matter WHERE state IN (?,?)",
            (db.M_THRESHOLD, db.M_CONFIRMING))]
    for mid in stuck:
        m = db.matter_get(mid)
        if m["state"] == db.M_THRESHOLD:
            m = db.matter_update(mid, m["version"], db.M_CONFIRMING)
        pips, total = _pips(mid), _total(mid)
        for cl in db.claims_for_matter(mid, states=[db.C_VER]):
            db.claim_update(cl["id"], cl["version"], db.C_CPEND)
        for cl in db.claims_for_matter(mid, states=[db.C_CPEND]):
            out.append(fx.Effect("email_reply", cl["claimant_conversation_id"],
                                 text=fx.render_confirm_request(
                                     fx.claimant_view(m, cl, pips, total)),
                                 matter_id=mid,
                                 dedup_key=f"confirm:{mid}:{cl['id']}"))
    if out:
        print(f"  [recover] re-emitted {len(out)} dedup-guarded effects", flush=True)
    return out


def _grounded_pct(pct, text):
    """True only if the percentage literally appears in the client's text,
    as digits or as a number word."""
    t = (text or "").lower()
    if str(int(pct)) in t:
        return True
    return any(w in t and v == int(pct) for w, v in PCT_WORDS.items())


def classify_offer(text):
    t = (text or "").lower()
    first = t.split()[0].upper() if t.split() else ""
    if first == "STOP":
        return "STOP", None
    if "dispute" in t:
        return "DISPUTE", None
    mm = PCT_DIGITS_RE.search(t)
    if mm:
        p = int(mm.group(1))
        return ("FULL", 100) if p >= 100 else ("PARTIAL", p)
    if "percent" in t:
        # an explicit spoken percentage outranks any vague full-payment phrase
        for w, v in sorted(PCT_WORDS.items(), key=lambda kv: -len(kv[0])):
            if w in t:
                return ("FULL", 100) if v >= 100 else ("PARTIAL", v)
    if "half" in t:
        return "PARTIAL", 50
    if any(w in t for w in ("in full", "settle all", "pay all", "all invoices",
                            "all four", "full amount")):
        return "FULL", 100
    if any(w in t for w in ("refuse", "will not pay", "won't pay", "no payment")):
        return "REFUSE", None
    return "OTHER", None


def _client_stopped(mid):
    return any(r["kind"] == "client_stop" for r in db.ledger_rows(mid))


def _client_reply(ev):
    mid = ev["matter_id"]
    m = db.matter_get(mid)
    if not m or m["state"] not in (db.M_SENT, db.M_NEG):
        return []
    if not m["client_conversation_id"] and ev.get("conversation_id"):
        m = db.matter_update(mid, m["version"], None,
                             client_conversation_id=ev["conversation_id"])
    first_word = (ev.get("text") or "").split()[0].upper() if (ev.get("text") or "").split() else ""
    if first_word == "VERIFY":
        seqs = _admission_seqs(mid)
        claims = db.claims_for_matter(mid, states=[db.C_REL, db.C_CONF, db.C_ACC, db.C_REJ])
        rows = db.ledger_rows(mid)
        db.ledger_append(mid, "integrity_pack_sent", {},
                         ev.get("seq"), ev.get("event_id"))
        rows = db.ledger_rows(mid)
        return [fx.Effect("email_reply", ev["conversation_id"],
                          text=fx.render_integrity_pack(
                              fx.client_view(m, claims, _oldest_days(claims), seqs),
                              rows[-1]["hash"], len(rows),
                              [r["kind"] for r in rows][:14]))]
    # Deterministic classifier wins whenever it recognises something; the LLM
    # may only upgrade OTHER, and a model-produced pct is used ONLY if it is
    # grounded in the client's own words. A number the model invented can
    # never reach an outbound message.
    kind, pct = classify_offer(ev.get("text"))
    if kind == "OTHER":
        llm = matcher.llm_classify_offer(ev.get("text"))
        if llm:
            lk, lp = llm
            if lk == "PARTIAL":
                if lp and _grounded_pct(lp, ev.get("text")):
                    kind, pct = lk, lp
            elif lk != "OTHER":
                kind, pct = lk, lp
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
                          text="Noted. To move this on, state a concrete offer — e.g. "
                               "'we will settle in full' or 'we offer 60%'. If you "
                               "contest a particular invoice, say which one and what is "
                               "wrong with it, and that goes to the party who raised it. "
                               "Nothing further is sent to you unless you reply.")]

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
    if not (100 <= amt <= 10**9):
        return [fx.Effect("email_reply", ev["conversation_id"],
                          text="That amount looks off — state it in rupees, e.g. "
                               "'amount: 1,20,000'.")]
    with db.conn() as _c:
        dup = _c.execute(
            "SELECT id FROM matter WHERE canonical_key=? AND state NOT IN (?,?,?)",
            (key, db.M_FULL, db.M_PART, db.M_CLOSED)).fetchone()
    if dup:
        return [fx.Effect("email_reply", ev["conversation_id"],
                          text=f"A matter for this client is already open (#{dup['id']}). "
                               f"Email your invoice with subject JOIN-{dup['id']} to join it.")]
    if ev.get("evidence"):
        bad = _invoice_veto(ev, None, amt, key)
        if bad:
            return [fx.Effect("email_reply", ev["conversation_id"],
                              text=f"Held, sealed: {bad}. No matter was opened and "
                                   f"nothing was published. Reply with the correct "
                                   f"invoice and it will be re-read.")]
    band = ("< ₹50k" if amt < 50_000 else "₹50k–2L" if amt < 200_000 else "₹2L+")
    mid = db.matter_create(key, ev.get("consent_line") or "unpaid invoice, still chasing",
                           sector=ev.get("sector", ""), amount_band=band,
                           overdue_band=_overdue_band(ev.get("invoice_date", "")),
                           discord_channel_id=_commons_for(ev),
                           threshold=_threshold_for(ev))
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
                     {"key_fingerprint": hashlib.sha256(key.encode()).hexdigest()[:16],
                      "amount_band": band},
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
    first, age = db.tap_record(mid, ev["sender_address"], ev.get("seq"),
                               ev.get("event_id"))
    if first:
        db.ledger_append(mid, "public_join_tapped", {},
                         ev.get("seq"), ev.get("event_id"))
    if not first and age is not None and age < 60:
        return []          # rapid double-click; a genuine re-tap gets a reply
    # channel-noise cap: the tile's info reply posts at most once per 2 min
    # per matter, no matter how many people tap — the last copy is right there.
    last = float(db.cursor_get(f"tapinfo:{mid}", "0"))
    if time.time() - last < 120:
        return []
    db.cursor_set(f"tapinfo:{mid}", time.time())
    if m["state"] != db.M_FILLING:
        closed = m["state"] in (db.M_FULL, db.M_PART, db.M_CLOSED)
        return [fx.Effect("tile_reply", ev["conversation_id"],
                          text=(f"ℹ️ Matter #{mid} is **settled** — this tile is closed."
                                if closed else
                                f"ℹ️ Matter #{mid} has reached threshold; its demand is "
                                f"in motion. A new matter can start any time with a "
                                f"**NEW** email to {INTAKE_ADDRESS}."),
                          matter_id=mid)]
    view = fx.tile_view(m, _pips(mid))
    return [fx.Effect("tile_reply", ev["conversation_id"],
                      text=fx.render_join_instruction(view, INTAKE_ADDRESS),
                      matter_id=mid)]


def _intake(ev):
    mid = ev["matter_id"]
    m = db.matter_get(mid)
    if not m:
        return [fx.Effect("email_reply", ev["conversation_id"],
                          text=f"No open matter #{mid}.")]
    if m["state"] != db.M_FILLING:
        closed = m["state"] in (db.M_FULL, db.M_PART, db.M_CLOSED)
        return [fx.Effect("email_reply", ev["conversation_id"],
                          text=("This matter is closed; nothing was recorded." if closed
                                else "This matter has reached threshold and its demand "
                                     "is in motion — new claims can open a fresh matter "
                                     "with subject NEW."))]
    if ev.get("amount_int") and not (100 <= ev["amount_int"] <= 10**9):
        return [fx.Effect("email_reply", ev["conversation_id"],
                          text="That amount looks off — state it in rupees, e.g. "
                               "'amount: 95,000'.")]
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
    bad = _invoice_veto(ev, mid, c["amount_int"], key)
    if bad:
        db.claim_update(cid, c["version"], db.C_VHOLD)
        db.ledger_append(mid, "claim_vetoed", {"claim": cid, "by": "invoice"},
                         ev.get("seq"), ev.get("event_id"))
        return [fx.Effect("email_reply", ev["conversation_id"],
                          text=f"Held, sealed: {bad}. Nothing was shared with anyone. "
                               f"Reply with the correct invoice and it will be re-read.")]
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


def _invoice_veto(ev, mid, amount, key):
    """Open the attached invoice and see whether it argues with the claim.

    Returns a reason to hold the claim, or None to let it through. Three ways
    to get None: no document URL, we could not read it, or it agreed. Only a
    document that positively contradicts the claim can block one — the model
    reads and objects; it can never be the thing that lets a claim in."""
    url = (ev.get("doc_url") or "").strip()
    if not url or not os.environ.get("FEATHERLESS_API_KEY"):
        return None          # no document, or no reader configured: not a verdict
    read = matcher.vision_read_invoice(url)
    if mid and not read:
        db.ledger_append(mid, "invoice_unreadable", {},
                         ev.get("seq"), ev.get("event_id"))
    if not read:
        return None
    reason = matcher.invoice_contradicts(read, amount, key)
    if mid:
        db.ledger_append(mid, "invoice_read",
                         {"agrees": reason is None, "total": read.get("total_int"),
                          "billed_to_seen": bool(read.get("vendor_name"))},
                         ev.get("seq"), ev.get("event_id"))
    return reason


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
    # Anyone not yet asked, plus anyone whose confirmation was given against a
    # combined figure that has since moved materially. A confirmation is
    # consent to a number you were shown; while that number holds, asking
    # again is noise rather than diligence.
    # C_CPEND means asked but not yet answered: their question is still open,
    # so they get the corrected figure rather than a second question. The
    # dedup key carries the total, so one message per distinct figure.
    to_ask = list(db.claims_for_matter(mid, states=[db.C_VER, db.C_CPEND]))
    restated = set()
    for c in db.claims_for_matter(mid, states=[db.C_CONF]):
        was = c["confirmed_total"]
        if was and abs(total - was) > RESTATE_FRACTION * was:
            db.claim_update(c["id"], c["version"], db.C_CPEND)
            restated.add(c["id"])
            to_ask.append(db.claim_get(c["id"]))
    for c in to_ask:
        if c["state"] == db.C_VER:
            db.claim_update(c["id"], c["version"], db.C_CPEND)
            c = db.claim_get(c["id"])
        out.append(fx.Effect("email_reply", c["claimant_conversation_id"],
                             text=fx.render_confirm_request(
                                 fx.claimant_view(m, c, pips, total),
                                 restated=c["id"] in restated,
                                 previous_total=c["confirmed_total"]),
                             matter_id=mid,
                             dedup_key=f"confirm:{mid}:{c['id']}:{total}"))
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
        db.claim_update(c["id"], c["version"], db.C_CONF,
                        confirmed_total=_total(mid))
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
        if db.C_OUT not in db.CLAIM_EDGES.get(c["state"], set()):
            hint = ("The demand already includes your claim — reply REJECT to "
                    "decline the current offer instead of withdrawing."
                    if c["state"] == db.C_REL else
                    "This claim is already resolved; there is nothing to withdraw.")
            return [fx.Effect("email_reply", ev["conversation_id"], text=hint)]
        db.claim_update(c["id"], c["version"], db.C_OUT)
        db.ledger_append(mid, "claim_withdrawn", {"claim": c["id"]},
                         ev.get("seq"), ev.get("event_id"))
        pips = _pips(mid)
        if m["state"] in (db.M_THRESHOLD, db.M_CONFIRMING, db.M_READY) \
                and pips < m["threshold"]:
            # De-arm the matter, but KEEP everyone else's confirmation. Voiding
            # them made one withdrawal contagious: three people were asked
            # again, and a single unread inbox stalled the matter forever. At
            # k=12 it would never fire at all. Consent is re-sought later, and
            # only from the people whose numbers actually moved.
            db.matter_update(mid, m["version"], db.M_FILLING)
        return [fx.Effect("email_reply", ev["conversation_id"],
                          text="Withdrawn. Your data stays sealed and is excluded."),
                _tile_effect(db.matter_get(mid), pips)]
    if word in ("ACCEPT", "REJECT") and c["state"] == db.C_REL:
        db.claim_update(c["id"], c["version"],
                        db.C_ACC if word == "ACCEPT" else db.C_REJ)
        db.ledger_append(mid, "claimant_decision", {"claim": c["id"], "word": word},
                         ev.get("seq"), ev.get("event_id"))
        rows = db.ledger_rows(mid)
        seqs = _admission_seqs(mid)
        out = [fx.Effect("email_reply", ev["conversation_id"],
                         text=("Accepted — your claim is settled on those terms."
                               if word == "ACCEPT" else
                               "Rejected — your claim stays open and expects full payment.")),
               fx.Effect("email_reply", ev["conversation_id"],
                         text=fx.render_receipt(
                             fx.claimant_view(m, c, _pips(mid), _total(mid)), word,
                             rows[-1]["hash"] if rows else "0" * 64, len(rows), seqs),
                         matter_id=mid, dedup_key=f"receipt:{mid}:{c['id']}")]
        undecided = db.claims_for_matter(mid, states=[db.C_REL])
        if not undecided and m["state"] == db.M_NEG:
            acc = len(db.claims_for_matter(mid, states=[db.C_ACC]))
            rej = len(db.claims_for_matter(mid, states=[db.C_REJ]))
            final = (db.M_FULL if rej == 0 else db.M_PART if acc else db.M_STALL)
            m = db.matter_update(mid, m["version"], final)
            db.ledger_append(mid, "resolved", {"accepted": acc, "rejected": rej,
                                               "state": final},
                             ev.get("seq"), ev.get("event_id"))
            if _client_stopped(mid):
                db.ledger_append(mid, "closing_suppressed_stop", {})
            else:
                closing = fx.render_closing(mid, acc, rej)
                target = m["client_conversation_id"]
                out.append(fx.Effect("email_reply" if target else "email_cold",
                                     target or m["client_email"], text=closing,
                                     matter_id=mid, dedup_key=f"closing:{mid}"))
            out.append(_tile_effect(m, _pips(mid)))
        return out
    return []


def _threshold_for(ev):
    """How many matching claims arm the demand. The opener picks it, because
    only they know how big their community is and how rare the client is.
    Clamped, not rejected: a typo should not lose someone their matter.
    The floor is 2 because at k=1 there is no coalition, and it is really 3 in
    spirit — at k=2 each claimant knows exactly who the other one is, so the
    'never introduced to itself' guarantee is thin. We allow it and say so."""
    k = ev.get("threshold") or 0
    if not k:
        return K_DEFAULT
    return max(K_MIN, min(K_MAX, int(k)))


def _commons_for(ev):
    """Where this matter's tile goes, most specific wins:
    an explicit `community:` code, then the only registered community, then the
    channel this deployment was configured with. The fallback is what keeps a
    single-server install working with no setup at all."""
    code = (ev.get("community") or "").strip()
    if code:
        conv = db.community_by_code(code)
        if conv:
            return conv
    return db.community_only() or DISCORD_CHANNEL


def _public_message(ev):
    text = (ev.get("text") or "").lower()
    # A channel opts in from inside itself. This is the only moment PICKET ever
    # learns a channel exists: Discord inbound events carry no channel or guild
    # id, so the conversation_id in this event is the only handle we get.
    if any(w in text for w in SETUP_WORDS):
        conv = ev.get("conversation_id")
        if not conv:
            return []
        code, is_new = db.community_register(conv)
        return [fx.Effect("tile_reply", conv,
                          text=fx.render_community_registered(code, INTAKE_ADDRESS)
                          if is_new else fx.render_community_already(code))]
    if not any(w in text for w in ("who", "kaun", "which client", "name")):
        return []
    with db.conn() as c:
        r = c.execute("SELECT id FROM matter WHERE state NOT IN (?,?,?)"
                      " ORDER BY id DESC LIMIT 1",
                      (db.M_FULL, db.M_PART, db.M_CLOSED)).fetchone()
    if not r:
        return []
    m = db.matter_get(r["id"])
    db.ledger_append(m["id"], "public_query_refused", {},
                     ev.get("seq"), ev.get("event_id"))
    return [fx.Effect("tile_reply", ev["conversation_id"],
                      text=fx.render_public_refusal(fx.tile_view(m, _pips(m["id"]))),
                      matter_id=m["id"])]
