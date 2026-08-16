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

print(f"\n{'ALL PASS' if fails == 0 else f'{fails} FAIL(S)'}")
sys.exit(0 if fails == 0 else 1)
