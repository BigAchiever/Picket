"""PICKET spine: schema, CAS transitions, hash-chained ledger.

Fail-closed by construction:
- MATTER_EDGES has NO edge from OPEN/FILLING to any DEMAND state.
- Every state change is a compare-and-set on `version`.
- Ledger payloads are redacted (SEALED_KEYS) before hashing/storing.
"""
import sqlite3, json, time, hashlib, os

DB = os.environ.get("PICKET_DB", "picket.db")

# ---------------------------------------------------------------- states
M_OPEN, M_FILLING, M_THRESHOLD, M_CONFIRMING = "OPEN", "FILLING", "THRESHOLD_MET", "CONFIRMING"
M_READY, M_SENT, M_NEG = "DEMAND_READY", "DEMAND_SENT", "NEGOTIATING"
M_FULL, M_PART, M_STALL, M_CLOSED = "RESOLVED_FULL", "RESOLVED_PARTIAL", "STALLED", "CLOSED"

MATTER_EDGES = {
    M_OPEN:       {M_FILLING, M_CLOSED},
    M_FILLING:    {M_THRESHOLD, M_CLOSED},          # <- no path to DEMAND_*
    M_THRESHOLD:  {M_CONFIRMING, M_FILLING, M_CLOSED},
    M_CONFIRMING: {M_READY, M_FILLING, M_CLOSED},
    M_READY:      {M_SENT, M_FILLING, M_CLOSED},
    M_SENT:       {M_NEG, M_STALL, M_CLOSED},
    M_NEG:        {M_FULL, M_PART, M_STALL, M_CLOSED},
    M_STALL:      {M_NEG, M_CLOSED},
    M_FULL: set(), M_PART: set(), M_CLOSED: set(),
}

C_CODE, C_SUB, C_MATCH = "CODE_ISSUED", "SUBMITTED", "MATCHED"
C_UHOLD, C_VHOLD, C_VER = "UNMATCHED_HOLD", "VETOED_HOLD", "VERIFIED"
C_CPEND, C_CONF, C_REL = "CONFIRM_PENDING", "CONFIRMED", "OFFER_RELAYED"
C_ACC, C_REJ, C_DISP, C_OUT = "ACCEPTED", "REJECTED", "DISPUTED", "WITHDRAWN"

CLAIM_EDGES = {
    C_CODE:  {C_SUB, C_OUT},
    C_SUB:   {C_MATCH, C_UHOLD, C_VHOLD, C_OUT},
    C_MATCH: {C_VER, C_VHOLD, C_OUT},
    C_UHOLD: {C_MATCH, C_OUT},
    C_VHOLD: {C_MATCH, C_OUT},          # operator release only
    C_VER:   {C_CPEND, C_OUT},
    C_CPEND: {C_CONF, C_VER, C_OUT},
    C_CONF:  {C_REL, C_VER, C_CPEND, C_DISP, C_OUT},
    C_REL:   {C_ACC, C_REJ, C_DISP},
    C_ACC: set(), C_REJ: set(), C_DISP: set(), C_OUT: set(),
}

# never allowed to leave the private surfaces; redact() strips these from ledger payloads
SEALED_KEYS = {"claimant_email", "client_email", "client_name_raw",
               "claimant_conversation_id", "client_conversation_id"}


class CASConflict(Exception): pass
class IllegalTransition(Exception): pass


def conn():
    c = sqlite3.connect(DB, timeout=30)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA journal_mode=WAL")
    return c


def init():
    with conn() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS matter(
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          canonical_key TEXT NOT NULL,
          sector TEXT, amount_band TEXT, overdue_band TEXT,
          consent_line TEXT NOT NULL,
          threshold INTEGER NOT NULL DEFAULT 4,
          state TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 0,
          discord_channel_id TEXT, tile_message_id TEXT, tile_conversation_id TEXT,
          client_email TEXT,                 -- sealed
          client_conversation_id TEXT,       -- sealed
          created_at REAL, updated_at REAL);

        CREATE TABLE IF NOT EXISTS claim(
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          matter_id INTEGER,
          claimant_email TEXT NOT NULL,      -- sealed
          claimant_conversation_id TEXT,     -- sealed
          client_name_raw TEXT,              -- sealed (as the claimant wrote it)
          canonical_key TEXT,
          amount_int INTEGER, invoice_date TEXT,
          confirmed_total INTEGER,   -- the combined figure they confirmed against
          evidence_attached INTEGER DEFAULT 0,
          desc_text TEXT,
          state TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 0,
          created_at REAL, updated_at REAL,
          UNIQUE(matter_id, claimant_email));

        CREATE TABLE IF NOT EXISTS join_tap(       -- dedup + provenance
          matter_id INTEGER, sender_address TEXT, seq INTEGER, event_id TEXT,
          created_at REAL, PRIMARY KEY(matter_id, sender_address));

        CREATE TABLE IF NOT EXISTS ledger(
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          matter_id INTEGER NOT NULL,
          prev_hash TEXT NOT NULL, hash TEXT NOT NULL,
          kind TEXT NOT NULL,
          caspian_seq INTEGER, caspian_event_id TEXT,
          payload_json TEXT NOT NULL,
          created_at REAL);

        CREATE TABLE IF NOT EXISTS outbox(
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          matter_id INTEGER, kind TEXT, dedup_key TEXT UNIQUE,
          queued_at REAL, sent_at REAL, provider_message_id TEXT);

        CREATE TABLE IF NOT EXISTS cursor(k TEXT PRIMARY KEY, v TEXT);
        """)
        # additive migrations for databases created before a column existed
        have = {r[1] for r in c.execute("PRAGMA table_info(claim)")}
        if "confirmed_total" not in have:
            c.execute("ALTER TABLE claim ADD COLUMN confirmed_total INTEGER")
        c.executescript("""
        -- A community is a Discord channel that has opted in to hosting tiles.
        -- We key it by Caspian conversation_id because a Discord inbound event
        -- carries no channel or guild id (FINDINGS #12) — the conversation is
        -- the only handle we are ever given.
        CREATE TABLE IF NOT EXISTS community(
            code TEXT PRIMARY KEY,
            conversation_id TEXT UNIQUE NOT NULL,
            created_at REAL DEFAULT (strftime('%s','now')));
        """)


# ---------------------------------------------------------------- redaction
def redact(obj):
    if isinstance(obj, dict):
        return {k: redact(v) for k, v in obj.items() if k not in SEALED_KEYS}
    if isinstance(obj, list):
        return [redact(x) for x in obj]
    return obj


# ---------------------------------------------------------------- ledger
def ledger_append(matter_id, kind, payload, seq=None, event_id=None):
    payload = redact(payload or {})
    with conn() as c:
        r = c.execute("SELECT hash FROM ledger WHERE matter_id=? ORDER BY id DESC LIMIT 1",
                      (matter_id,)).fetchone()
        prev = r["hash"] if r else "0" * 64
        body = json.dumps({"kind": kind, "payload": payload,
                           "seq": seq, "event_id": event_id}, sort_keys=True)
        h = hashlib.sha256((prev + body).encode()).hexdigest()
        c.execute("INSERT INTO ledger(matter_id,prev_hash,hash,kind,caspian_seq,"
                  "caspian_event_id,payload_json,created_at) VALUES(?,?,?,?,?,?,?,?)",
                  (matter_id, prev, h, kind, seq, event_id,
                   json.dumps(payload, sort_keys=True), time.time()))
    return h


def ledger_rows(matter_id):
    with conn() as c:
        return [dict(r) for r in c.execute(
            "SELECT * FROM ledger WHERE matter_id=? ORDER BY id", (matter_id,))]


def ledger_verify(matter_id):
    """Recompute the chain. Returns (ok, first_bad_row_id_or_None)."""
    prev = "0" * 64
    for r in ledger_rows(matter_id):
        body = json.dumps({"kind": r["kind"], "payload": json.loads(r["payload_json"]),
                           "seq": r["caspian_seq"], "event_id": r["caspian_event_id"]},
                          sort_keys=True)
        h = hashlib.sha256((prev + body).encode()).hexdigest()
        if h != r["hash"] or r["prev_hash"] != prev:
            return False, r["id"]
        prev = h
    return True, None


# ---------------------------------------------------------------- CRUD + CAS
def matter_create(canonical_key, consent_line, sector="", amount_band="", overdue_band="",
                  threshold=4, discord_channel_id=None):
    now = time.time()
    with conn() as c:
        cur = c.execute(
            "INSERT INTO matter(canonical_key,consent_line,sector,amount_band,overdue_band,"
            "threshold,state,discord_channel_id,created_at,updated_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?)",
            (canonical_key, consent_line, sector, amount_band, overdue_band,
             threshold, M_OPEN, discord_channel_id, now, now))
        return cur.lastrowid


def matter_get(mid):
    with conn() as c:
        r = c.execute("SELECT * FROM matter WHERE id=?", (mid,)).fetchone()
    return dict(r) if r else None


def matter_update(mid, expect_version, new_state=None, **fields):
    row = matter_get(mid)
    if not row:
        raise KeyError(mid)
    if new_state is not None:
        if new_state != row["state"] and new_state not in MATTER_EDGES.get(row["state"], set()):
            raise IllegalTransition(f"matter {row['state']} -> {new_state}")
        fields["state"] = new_state
    fields["updated_at"] = time.time()
    fields["version"] = expect_version + 1
    sets = ",".join(f"{k}=?" for k in fields)
    with conn() as c:
        cur = c.execute(f"UPDATE matter SET {sets} WHERE id=? AND version=?",
                        (*fields.values(), mid, expect_version))
        if cur.rowcount != 1:
            raise CASConflict(f"matter {mid} version {expect_version}")
    return matter_get(mid)


def claim_create(claimant_email, client_name_raw, canonical_key, amount_int,
                 invoice_date="", evidence=False, desc_text="", matter_id=None,
                 claimant_conversation_id=None):
    now = time.time()
    with conn() as c:
        cur = c.execute(
            "INSERT INTO claim(matter_id,claimant_email,claimant_conversation_id,"
            "client_name_raw,canonical_key,amount_int,invoice_date,evidence_attached,"
            "desc_text,state,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (matter_id, claimant_email, claimant_conversation_id, client_name_raw,
             canonical_key, amount_int, invoice_date, int(evidence), desc_text,
             C_SUB, now, now))
        return cur.lastrowid


def claim_get(cid):
    with conn() as c:
        r = c.execute("SELECT * FROM claim WHERE id=?", (cid,)).fetchone()
    return dict(r) if r else None


def claim_update(cid, expect_version, new_state=None, **fields):
    row = claim_get(cid)
    if not row:
        raise KeyError(cid)
    if new_state is not None:
        if new_state != row["state"] and new_state not in CLAIM_EDGES.get(row["state"], set()):
            raise IllegalTransition(f"claim {row['state']} -> {new_state}")
        fields["state"] = new_state
    fields["updated_at"] = time.time()
    fields["version"] = expect_version + 1
    sets = ",".join(f"{k}=?" for k in fields)
    with conn() as c:
        cur = c.execute(f"UPDATE claim SET {sets} WHERE id=? AND version=?",
                        (*fields.values(), cid, expect_version))
        if cur.rowcount != 1:
            raise CASConflict(f"claim {cid} version {expect_version}")
    return claim_get(cid)


def claims_for_matter(mid, states=None):
    q = "SELECT * FROM claim WHERE matter_id=?"
    args = [mid]
    if states:
        q += f" AND state IN ({','.join('?'*len(states))})"
        args += list(states)
    with conn() as c:
        return [dict(r) for r in c.execute(q + " ORDER BY id", args)]


def claim_by_email(email, matter_id=None):
    q = "SELECT * FROM claim WHERE lower(claimant_email)=lower(?)"
    args = [email]
    if matter_id:
        q += " AND matter_id=?"; args.append(matter_id)
    with conn() as c:
        r = c.execute(q + " ORDER BY id DESC LIMIT 1", args).fetchone()
    return dict(r) if r else None


def tap_record(matter_id, sender_address, seq, event_id):
    """Returns (is_first, seconds_since_last_tap). Stores a HASH of the
    address — dedup works, no plaintext identity in local state. Repeat taps
    refresh the timestamp so callers can suppress rapid double-clicks only."""
    fp = hashlib.sha256((sender_address or "").lower().encode()).hexdigest()[:32]
    now = time.time()
    try:
        with conn() as c:
            c.execute("INSERT INTO join_tap VALUES(?,?,?,?,?)",
                      (matter_id, fp, seq, event_id, now))
        return True, None
    except sqlite3.IntegrityError:
        with conn() as c:
            r = c.execute("SELECT created_at FROM join_tap WHERE matter_id=?"
                          " AND sender_address=?", (matter_id, fp)).fetchone()
            age = now - (r["created_at"] if r else now)
            c.execute("UPDATE join_tap SET created_at=? WHERE matter_id=?"
                      " AND sender_address=?", (now, matter_id, fp))
        return False, age


def outbox_claim(matter_id, kind, dedup_key):
    """Idempotent send gate: True exactly once per dedup_key."""
    try:
        with conn() as c:
            c.execute("INSERT INTO outbox(matter_id,kind,dedup_key,queued_at)"
                      " VALUES(?,?,?,?)", (matter_id, kind, dedup_key, time.time()))
        return True
    except sqlite3.IntegrityError:
        return False


def outbox_release_unsent():
    """Delete claimed-but-unsent outbox rows (crash leftovers) so the same
    dedup key can be re-claimed and the effect actually re-fired."""
    with conn() as c:
        return c.execute("DELETE FROM outbox WHERE sent_at IS NULL").rowcount


def community_register(conversation_id):
    """Idempotent. Returns (code, is_new). The code is short enough to type into
    an email and derived from the conversation, so re-registering is a no-op."""
    with conn() as c:
        r = c.execute("SELECT code FROM community WHERE conversation_id=?",
                      (conversation_id,)).fetchone()
        if r:
            return r["code"], False
        code = hashlib.sha256(conversation_id.encode()).hexdigest()[:6].upper()
        c.execute("INSERT OR IGNORE INTO community(code, conversation_id) VALUES(?,?)",
                  (code, conversation_id))
    return code, True


def community_by_code(code):
    with conn() as c:
        r = c.execute("SELECT conversation_id FROM community WHERE code=?",
                      ((code or "").strip().upper(),)).fetchone()
    return r["conversation_id"] if r else None


def community_only():
    """The single registered community, or None if there are zero or many."""
    with conn() as c:
        rows = c.execute("SELECT conversation_id FROM community LIMIT 2").fetchall()
    return rows[0]["conversation_id"] if len(rows) == 1 else None


def cursor_get(k, default="0"):
    with conn() as c:
        r = c.execute("SELECT v FROM cursor WHERE k=?", (k,)).fetchone()
    return r["v"] if r else default


def cursor_set(k, v):
    with conn() as c:
        c.execute("INSERT INTO cursor(k,v) VALUES(?,?)"
                  " ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, str(v)))
