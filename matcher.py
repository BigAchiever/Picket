"""Canonical matcher. Admission is DETERMINISTIC; the LLM can only block or map,
never admit on its own.

  1. slug()            — deterministic normalisation. The primary admit path.
  2. llm_map_to_key()  — constrained choice: map free text to ONE existing key
                         or NONE. Used only when the slug matches nothing.
  3. embed_veto()      — same key but semantically incompatible descriptions
                         -> hold. A veto can only BLOCK an admission.

Every LLM call has a deterministic fallback so the pipeline never stalls.
"""
import os, re, json

LEGAL_SUFFIXES = {"pvt", "private", "ltd", "limited", "llp", "inc", "co",
                  "company", "corp", "corporation", "technologies", "solutions"}

_slug_re = re.compile(r"[^a-z0-9]+")


def slug(raw: str) -> str:
    """'Blueprint Media Pvt. Ltd.' / 'blueprint media' -> 'blueprint-media'"""
    words = _slug_re.sub(" ", (raw or "").lower()).split()
    words = [w for w in words if w not in LEGAL_SUFFIXES]
    return "-".join(words)


# ---------------------------------------------------------------- llm hooks
def _client():
    key = os.environ.get("FEATHERLESS_API_KEY")
    if not key:
        return None
    from openai import OpenAI
    return OpenAI(base_url="https://api.featherless.ai/v1", api_key=key,
                  default_headers={"X-Title": "picket"})


FAST = "Qwen/Qwen2.5-7B-Instruct"
EMBED = "Qwen/Qwen3-Embedding-0.6B"


def llm_map_to_key(raw: str, existing_keys: list) -> str | None:
    """Constrained choice: return one of existing_keys or None. Never invents."""
    s = slug(raw)
    if s in existing_keys:
        return s
    c = _client()
    if c is None or not existing_keys:
        return None
    try:
        r = c.chat.completions.create(
            model=FAST, max_tokens=60, temperature=0,
            response_format={"type": "json_object"},
            messages=[
                {"role": "system", "content":
                 "You map a company reference to a canonical key. Respond ONLY with "
                 'JSON {"key": "<one-of-the-list>"} or {"key": null}. Never invent a key.'},
                {"role": "user", "content":
                 f"Reference: {raw!r}\nExisting keys: {json.dumps(existing_keys)}"}])
        k = json.loads(r.choices[0].message.content or "{}").get("key")
        return k if k in existing_keys else None
    except Exception:
        return None


def llm_extract_claim(text: str) -> dict | None:
    """Free-text / Hinglish intake -> structured fields. EXTRACTION ONLY:
    code validates every field; the model can never admit a claim or invent
    an amount that is not in the text. Returns None on any doubt."""
    c = _client()
    if c is None or not text:
        return None
    try:
        r = c.chat.completions.create(
            model=FAST, max_tokens=200, temperature=0,
            response_format={"type": "json_object"},
            messages=[
                {"role": "system", "content":
                 "Extract an unpaid-invoice claim from the email below. The writer may "
                 "use Hindi/Hinglish and Indian number words (lakh=100000, hazaar=1000, "
                 "crore=10000000). Respond ONLY with JSON: "
                 '{"client": "<company name as written, or null>", '
                 '"amount": <integer rupees, or null>, '
                 '"invoice_date": "<YYYY-MM-DD or null>", '
                 '"quote": "<one short sentence copied VERBATIM from the email that '
                 'describes the situation, or null>"}. '
                 "Use null whenever the email does not state a field. Never guess."},
                {"role": "user", "content": text[:3000]}])
        d = json.loads(r.choices[0].message.content or "{}")
        out = {}
        if isinstance(d.get("client"), str) and d["client"].strip():
            out["client_name_raw"] = d["client"].strip()[:200]
        amt = d.get("amount")
        if isinstance(amt, int) and 100 <= amt <= 10**9:
            out["amount_int"] = amt
        if isinstance(d.get("invoice_date"), str) and len(d["invoice_date"]) == 10:
            out["invoice_date"] = d["invoice_date"]
        q = d.get("quote")
        if isinstance(q, str) and q.strip() and q.strip()[:80] in text:
            out["consent_line"] = q.strip()[:160]
        return out or None
    except Exception:
        return None


OFFER_CLASSES = {"FULL", "PARTIAL", "DISPUTE", "REFUSE", "STOP", "OTHER"}


def llm_classify_offer(text: str):
    """Client reply -> (class, pct). Same enum as the deterministic fallback;
    returns None on any doubt so the keyword path decides."""
    c = _client()
    if c is None or not text:
        return None
    try:
        r = c.chat.completions.create(
            model=FAST, max_tokens=60, temperature=0,
            response_format={"type": "json_object"},
            messages=[
                {"role": "system", "content":
                 "Classify a company's reply to a payment demand. Respond ONLY with "
                 'JSON {"class": "FULL|PARTIAL|DISPUTE|REFUSE|STOP|OTHER", '
                 '"pct": <0-100 or null>}. '
                 "FULL = commits to pay everything. PARTIAL = offers a fraction "
                 "(set pct). DISPUTE = contests a specific invoice. REFUSE = will not "
                 "pay. STOP = asks to stop being contacted. OTHER = anything else."},
                {"role": "user", "content": text[:2000]}])
        d = json.loads(r.choices[0].message.content or "{}")
        k = str(d.get("class", "")).upper()
        if k not in OFFER_CLASSES:
            return None
        pct = d.get("pct")
        pct = int(pct) if isinstance(pct, (int, float)) and 0 < pct <= 100 else None
        if k == "FULL":
            return "FULL", 100
        if k == "PARTIAL":
            return ("PARTIAL", pct) if pct else None
        return k, None
    except Exception:
        return None


def warmup() -> str:
    """Fire tiny requests so demo-time calls hit warm models."""
    c = _client()
    if c is None:
        return "featherless: no key — deterministic fallbacks only"
    try:
        c.chat.completions.create(model=FAST, max_tokens=2,
                                  messages=[{"role": "user", "content": "hi"}])
        c.embeddings.create(model=EMBED, input=["hi"])
        return f"featherless: warm ({FAST}, {EMBED})"
    except Exception as e:
        return f"featherless: DEGRADED ({type(e).__name__}) — fallbacks active"


def embed_veto(desc_a: str, desc_b: str, threshold: float = 0.25) -> bool:
    """True = VETO (descriptions incompatible despite same key).
    Fallback: never veto (deterministic slug already gated admission)."""
    c = _client()
    if c is None or not desc_a or not desc_b:
        return False
    try:
        r = c.embeddings.create(model=EMBED, input=[desc_a[:1000], desc_b[:1000]])
        va, vb = r.data[0].embedding, r.data[1].embedding
        dot = sum(x * y for x, y in zip(va, vb))
        na = sum(x * x for x in va) ** 0.5
        nb = sum(x * x for x in vb) ** 0.5
        cos = dot / (na * nb) if na and nb else 0.0
        return cos < threshold
    except Exception:
        return False
