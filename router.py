"""Normalise raw Caspian events into typed core events with ROLES.

Role comes from the database (who is this address / conversation to us?),
never from the channel. The only channel-aware code in PICKET is connect()
and the renderers in effects.py.
"""
import re
import db, matcher

JOIN_RE = re.compile(r"\bJOIN[-\s]?(\d+)\b", re.I)
NEW_RE = re.compile(r"^\s*NEW\b", re.I)
CLIENT_LINE = re.compile(r"^\s*client\s*[:\-]\s*(.+)$", re.I | re.M)
AMOUNT_LINE = re.compile(r"^\s*amount\s*[:\-]\s*[₹rs.\s]*([\d,]+)", re.I | re.M)
INVOICE_LINE = re.compile(r"^\s*invoice(?:\s*date)?\s*[:\-]\s*(.+)$", re.I | re.M)
CONSENT_LINE = re.compile(r"^\s*line\s*[:\-]\s*(.+)$", re.I | re.M)
CONTACT_LINE = re.compile(r"^\s*contact\s*[:\-]\s*(\S+@\S+)$", re.I | re.M)
SECTOR_LINE = re.compile(r"^\s*sector\s*[:\-]\s*(.+)$", re.I | re.M)
INVOICE_URL = re.compile(r"^\s*invoice[-_\s]?url\s*[:\-]\s*(https?://\S+)", re.I | re.M)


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
        base = {"sender_address": sender, "conversation_id": conv,
                "text": text, "subject": subject,
                "evidence": bool(media) or bool(INVOICE_URL.search(text)),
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
                ev = {"kind": "intake", "matter_id": int(jm.group(1)),
                        "client_name_raw": (CLIENT_LINE.search(text) or [None, ""])[1].strip()
                        if CLIENT_LINE.search(text) else "",
                        "amount_int": _amount(text),
                        "invoice_date": (INVOICE_LINE.search(text).group(1).strip()
                                         if INVOICE_LINE.search(text) else ""),
                        **base}
                if not ev["client_name_raw"] or not ev["amount_int"]:
                    ev = {**ev, **(matcher.llm_extract_claim(text) or {})}
                return ev
            if NEW_RE.search(subject) or NEW_RE.search(text):
                cl = CLIENT_LINE.search(text)
                cons = CONSENT_LINE.search(text)
                ev = {"kind": "open_matter",
                        "client_name_raw": cl.group(1).strip() if cl else "",
                        "amount_int": _amount(text),
                        "invoice_date": (INVOICE_LINE.search(text).group(1).strip()
                                         if INVOICE_LINE.search(text) else ""),
                        "consent_line": cons.group(1).strip() if cons else "",
                        "sector": (SECTOR_LINE.search(text).group(1).strip()
                                   if SECTOR_LINE.search(text) else ""),
                        "contact": (CONTACT_LINE.search(text).group(1).strip()
                                    if CONTACT_LINE.search(text) else ""),
                        **base}
                if not ev["client_name_raw"] or not ev["amount_int"] or not ev["consent_line"]:
                    fill = matcher.llm_extract_claim(text) or {}
                    ev = {**ev, **{k: v for k, v in fill.items()
                                   if not ev.get(k)}}
                return ev
            if claim:
                return {"kind": "claimant_chat", "claim_id": claim["id"], **base}
            return {"kind": "unknown_email", **base}

    return None
