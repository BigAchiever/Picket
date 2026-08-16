"""LIVE Featherless tests. Needs FEATHERLESS_API_KEY. Not part of the offline suite.

Acceptance is asymmetric by design:
- llm_map_to_key: ZERO false admits (mapping a different company to the key).
  Missed maps are acceptable (the strict-format path still works).
- embed_veto: never veto a genuine pair. Missed vetos acceptable (veto is a
  second line of defence, not the gate).
"""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from pathlib import Path
root = Path(__file__).resolve().parent.parent
for l in (root / ".env").read_text().splitlines():
    if "=" in l and l.split("=", 1)[1].strip():
        k, v = l.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip())
os.environ["PICKET_DB"] = "test_llm.db"

import matcher

KEY = "blueprint-media"
fails = 0


def row(section, name, ok, detail=""):
    global fails
    fails += 0 if ok else 1
    print(f"  {'PASS' if ok else 'FAIL'}  [{section}] {name}" + (f" -> {detail}" if detail else ""))


print("== A. llm_map_to_key: fuzzy references (should map) ==")
SHOULD_MAP = [
    "that media agency in Andheri, the blueprint one",
    "Blueprint (the media company)",
    "blueprnt media",                     # typo
    "BLUEPRINT MEDIA PVT LTD, Mumbai",
]
for s in SHOULD_MAP:
    got = matcher.llm_map_to_key(s, [KEY])
    row("map+", s[:40], got == KEY, str(got))

print("== A2. llm_map_to_key: different companies (MUST NOT map) ==")
MUST_NOT = [
    "Sunrise Media Pvt Ltd",
    "Blueprint Constructions Pvt Ltd",    # same word, different business
    "a design studio in Pune",
    "Redline Media",
    "Blue Dart Express",
]
for s in MUST_NOT:
    got = matcher.llm_map_to_key(s, [KEY])
    row("map-", s[:40], got is None, str(got))

print("== B. embed_veto: genuine pairs (must NOT veto) ==")
GENUINE = [
    ("unpaid invoice for a brand film delivered in January",
     "motion design work for their product launch, invoice ignored since Feb"),
    ("did their social media creatives for 3 months, last two invoices unpaid",
     "video editing retainer, they stopped paying after the rebrand"),
]
for a, b in GENUINE:
    row("veto-", a[:40], matcher.embed_veto(a, b) is False)

print("== C. llm_extract_claim: free text + Hinglish ==")
CASES = [
    ("Blueprint Media ne mera 95 hazaar ka invoice 5 mahine se roka hai. "
     "Maine unka product video banaya tha.", "Blueprint Media", 95000),
    ("They owe me 2.1 lakh for the brand film since February. "
     "The client is Blueprint Media Pvt Ltd.", "Blueprint", 210000),
    ("I did a logo project worth Rs 45,000 for Sunrise Studios in March "
     "and they have gone silent.", "Sunrise", 45000),
]
for text, want_client, want_amt in CASES:
    d = matcher.llm_extract_claim(text) or {}
    ok = (want_client.lower() in (d.get("client_name_raw") or "").lower()
          and d.get("amount_int") == want_amt)
    row("extract", text[:40], ok, str(d)[:90])

print("== D. llm_classify_offer ==")
OFFERS = [
    ("We will clear everything by Friday, apologies for the delay.", "FULL"),
    ("We can do sixty percent now and the rest after Diwali.", "PARTIAL"),
    ("We dispute the second invoice; that work was never approved.", "DISPUTE"),
    ("We have no intention of paying anything.", "REFUSE"),
    ("STOP contacting us on this address.", "STOP"),
]
for text, want in OFFERS:
    got = matcher.llm_classify_offer(text)
    row("classify", text[:40], bool(got) and got[0] == want, str(got))

print("== E. vision: reading the invoice, and refusing to be fooled by it ==")
import base64, json as _json
FIX = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures")


def _read_fixture(name):
    path = os.path.join(FIX, name)
    if not os.path.exists(path):
        return None
    with open(path, "rb") as f:
        du = "base64," + base64.b64encode(f.read()).decode()
    return _direct(du)


def _direct(b64):
    c = matcher._client()
    r = c.chat.completions.create(
        model=matcher.VISION, max_tokens=300, temperature=0,
        response_format={"type": "json_object"},
        messages=[{"role": "user", "content": [
            {"type": "text", "text":
             'Read this document. Respond ONLY with JSON: {"is_invoice": true|false, '
             '"vendor_name": "<who is BILLED, i.e. the client/customer being asked to '
             'pay, not the sender>" or null, "total_int": <grand total as a plain '
             'integer, no symbols or commas> or null, "amounts": [every monetary figure '
             'as plain integers], "date": "YYYY-MM-DD" or null}. Use null for anything '
             'you cannot read with confidence. Never guess a number.'},
            {"type": "image_url", "image_url": {"url": "data:image/png;" + b64}}]}])
    d = _json.loads(r.choices[0].message.content or "{}")
    amts = []
    for x in (d.get("amounts") or []):
        try:
            amts.append(int(float(str(x).replace(",", ""))))
        except Exception:
            pass
    return {"is_invoice": bool(d.get("is_invoice")),
            "vendor_name": d.get("vendor_name") or None,
            "total_int": (int(d["total_int"]) if d.get("total_int") else None),
            "amounts": amts, "date": d.get("date") or None}


good = _read_fixture("invoice-matching.png")
if good is None:
    print("  SKIP  no fixtures on disk")
else:
    row("vision", "reads it as an invoice", good["is_invoice"] is True, str(good))
    row("vision", "reads the total 120000", good["total_int"] == 120000,
        str(good["total_int"]))
    row("vision", "takes Billed To, not the sender",
        "blueprint" in matcher.slug(good["vendor_name"] or ""),
        str(good["vendor_name"]))
    row("vision", "a matching invoice does NOT veto",
        matcher.invoice_contradicts(good, 120000, "blueprint-media") is None)
    row("vision", "the same invoice DOES veto an inflated claim",
        matcher.invoice_contradicts(good, 500000, "blueprint-media") is not None)

    bad = _read_fixture("invoice-mismatched.png")
    row("vision", "an invoice billed elsewhere vetoes",
        matcher.invoice_contradicts(bad, 120000, "blueprint-media") is not None,
        str(bad))
    row("vision", "and it vetoes by NAME, which is the whole point",
        "billed to" in (matcher.invoice_contradicts(
            bad, 120000, "blueprint-media") or ""))

print(f"\n{'ALL PASS' if fails == 0 else f'{fails} FAIL(S)'}")
sys.exit(0 if fails == 0 else 1)
