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
