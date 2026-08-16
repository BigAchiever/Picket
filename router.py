"""Normalise raw Caspian events into typed core events with ROLES.

Role comes from the database (who is this address / conversation to us?),
never from the channel. The only channel-aware code in PICKET is connect()
and the renderers in effects.py.
"""
import re
import db, matcher

JOIN_RE = re.compile(r"\bJOIN[-\s]?(\d+)\b", re.I)
def _is_new(subject, text):
    """NEW must be deliberate: the whole subject, or the first line by itself.
    'New invoice question' must NOT mint a matter."""
    if (subject or "").strip().upper() == "NEW":
        return True
    first = next((l.strip() for l in (text or "").splitlines() if l.strip()), "")
    return first.upper() == "NEW"
CLIENT_LINE = re.compile(r"^\s*client\s*[:\-]\s*(.+)$", re.I | re.M)
AMOUNT_LINE = re.compile(r"^\s*amount\s*[:\-]\s*[₹rs.\s]*([\d,]+)", re.I | re.M)
INVOICE_LINE = re.compile(r"^\s*invoice(?:\s*date)?\s*[:\-]\s*(.+)$", re.I | re.M)
CONSENT_LINE = re.compile(r"^\s*line\s*[:\-]\s*(.+)$", re.I | re.M)
CONTACT_LINE = re.compile(r"^\s*contact\s*[:\-]\s*(\S+@\S+?)\s*$", re.I | re.M)
COMMUNITY_LINE = re.compile(r"^\s*community\s*[:\-]\s*([A-Za-z0-9]{4,12})\s*$",
                            re.I | re.M)
THRESHOLD_LINE = re.compile(r"^\s*threshold\s*[:\-]\s*(\d{1,2})\s*$", re.I | re.M)
SECTOR_LINE = re.compile(r"^\s*sector\s*[:\-]\s*(.+)$", re.I | re.M)
INVOICE_URL = re.compile(r"^\s*invoice[-_\s]?url\s*[:\-]\s*(https?://\S+)", re.I | re.M)


def _line(pattern, text):
    """First capture group of `pattern` in `text`, stripped, or ""."""
    m = pattern.search(text or "")
    return m.group(1).strip() if m else ""


def _amount(text):
    m = AMOUNT_LINE.search(text or "")
    return int(m.group(1).replace(",", "")) if m else None


def normalize(ev: dict) -> dict | None:
    """Raw /v1/events entry -> typed core event, or None if not ours to handle."""
    t = ev.get("type", "")
    d = ev.get("data", {}) or {}
    seq, eid = ev.get("seq"), ev.get("id")

    if t == "interaction.received":
        m = re.match(r"join:(\d+)", (d.get("value") or ""))
        if not m:
            return None
        sender = d.get("sender") or {}
        return {"kind": "join_tap", "matter_id": int(m.group(1)),
                "sender_address": sender.get("address") or "someone",
                "sender_name": sender.get("name") or sender.get("address") or "someone",
                "conversation_id": d.get("conversation_id"),
                "seq": seq, "event_id": eid}

    if t == "message.received":
        msg = d.get("message") or d
        channel = (msg.get("channel") or "").lower()
        sender = ((msg.get("sender") or {}).get("address") or "").strip()
        text = (msg.get("text") or "").strip()
        subject = (msg.get("subject") or "").strip()
        conv = msg.get("conversation_id")
        media = msg.get("media") or []
        # The document itself, not just the fact that one exists: a vision
        # model can only veto a claim if it can actually open the invoice.
        doc = ""
        for att in media:
            u = (att or {}).get("url") or ""
            if u.startswith(("http://", "https://")):
                doc = u
                break
        if not doc:
            um = INVOICE_URL.search(text)
            doc = um.group(1).strip() if um else ""
        base = {"sender_address": sender, "conversation_id": conv,
                "text": text, "subject": subject,
                "evidence": bool(media) or bool(INVOICE_URL.search(text)),
                "doc_url": doc,
                "seq": seq, "event_id": eid}

        if channel == "discord":
            return {"kind": "public_message", **base}

        if channel == "email":
            blob = f"{subject}\n{text}"
            # 1) an address we already know?
            claim = db.claim_by_email(sender)
            if claim:
                word = text.split()[0].upper() if text.split() else ""
                if word in ("CONFIRM", "OUT", "ACCEPT", "REJECT"):
                    return {"kind": "claimant_word", "word": word,
                            "claim_id": claim["id"], **base}
            with db.conn() as c:
                r = c.execute("SELECT id FROM matter WHERE lower(client_email)=lower(?)"
                              " OR client_conversation_id=?", (sender, conv)).fetchone()
            if r:
                return {"kind": "client_reply", "matter_id": r["id"], **base}
            # 2) intake?
            jm = JOIN_RE.search(blob)
            if jm:
                claim = {"kind": "intake", "matter_id": int(jm.group(1)),
                         "client_name_raw": _line(CLIENT_LINE, text),
                         "amount_int": _amount(text),
                         "invoice_date": _line(INVOICE_LINE, text),
                         **base}
                # Featherless fills what the strict format did not carry —
                # free text and Hinglish both land here.
                if not claim["client_name_raw"] or not claim["amount_int"]:
                    claim = {**claim, **(matcher.llm_extract_claim(text) or {})}
                return claim
            if _is_new(subject, text):
                threshold = THRESHOLD_LINE.search(text)
                opener = {"kind": "open_matter",
                          "client_name_raw": _line(CLIENT_LINE, text),
                          "amount_int": _amount(text),
                          "invoice_date": _line(INVOICE_LINE, text),
                          "consent_line": _line(CONSENT_LINE, text),
                          "sector": _line(SECTOR_LINE, text),
                          "contact": _line(CONTACT_LINE, text),
                          "community": _line(COMMUNITY_LINE, text),
                          "threshold": int(threshold.group(1)) if threshold else 0,
                          **base}
                # Same fallback as intake, but it may only fill blanks: a field
                # the opener stated explicitly always wins over the model.
                if not all((opener["client_name_raw"], opener["amount_int"],
                            opener["consent_line"])):
                    fill = matcher.llm_extract_claim(text) or {}
                    opener = {**opener, **{k: v for k, v in fill.items()
                                           if not opener.get(k)}}
                return opener
            if claim:
                return {"kind": "claimant_chat", "claim_id": claim["id"], **base}
            return {"kind": "unknown_email", **base}

    return None
