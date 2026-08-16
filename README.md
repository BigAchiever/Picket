# PICKET

An agent that lets people who are each owed money by the same client act
together without ever identifying themselves — to the public, to the client, or
to each other.

A freelancer emails an unpaid invoice. A tile appears in their community's
Discord channel showing one sentence in their own words, an amount band, and a
JOIN button. **The client is never named there.** Strangers who tap JOIN get a
private email lane and must name the client themselves; that is the admission
test. Once enough matching claims arrive, one combined demand goes to the client
carrying counts and totals but no names, and each claimant negotiates their own
outcome in a sealed lane.

Two channels (email + Discord) enter one handler. Built on
[caspian-sdk](https://pypi.org/project/caspian-sdk/) with
[Featherless](https://featherless.ai) for language work.

## How it works

1. **Open** — an email with subject `NEW` creates a matter and posts the tile.
2. **Join** — a JOIN tap returns private intake instructions; the claimant
   emails their own invoice and names the client independently.
3. **Match** — admission is deterministic canonical-key equality. A model may
   map a fuzzy reference onto an existing key or veto an inconsistent claim; it
   can never admit one.
4. **Threshold** — pips fill publicly. At k matching claims, every claimant is
   asked to `CONFIRM` privately.
5. **Demand** — one cold email reaches the client: claim count, combined total,
   oldest invoice age, and the gateway sequence numbers proving each claim was
   registered before that email existed.
6. **Settle** — the client's reply is classified and relayed to each claimant
   separately. Each answers only for themselves, so a partial outcome (some
   accept, some refuse) resolves per claim.

## Key features

- **Anonymity by schema.** Renderers accept frozen dataclasses whose fields
  cannot carry another claimant's data (`effects.py`), so a leak is a type
  error rather than a policy slip.
- **Deterministic admission.** Every state transition is compare-and-set
  guarded, and `MATTER_EDGES` has no path from an open matter to any demand
  state (`db.py`).
- **Hash-chained ledger.** Each transition is stamped with the Caspian
  `/v1/events` sequence number, so ordering is anchored to a log the operator
  does not control. `verify.py` re-fetches those events and re-derives the chain.
- **Counterparty rights.** The client can reply `VERIFY` for an integrity pack,
  `DISPUTE` to contest an invoice, or `STOP` to route all contact to one address.
- **Invoice reading.** A vision model reports who the invoice is billed to and
  its totals; plain code compares that to the claim. It can hold a claim, never
  admit one, and anything unreadable abstains instead of blocking.
- **At-least-once delivery.** An outbox dedup key gates every send; failures
  release the key and `recover()` re-fires on the next start.
- **Model containment.** No model output can admit a claim, transition state, or
  place a number in an outbound message. Every call has a deterministic fallback.

## Requirements

- Python 3.10 or newer
- A Caspian sandbox project (free, one `curl`)
- A Discord bot token, with the bot invited to your server
- A Featherless API key (optional — without it the agent uses deterministic
  parsing and never vetoes on a document)

## Setup

```bash
python3 -m venv .venv
./.venv/bin/pip install -r requirements.txt
cp .env.example .env
```

Create a Caspian sandbox project and put the key in `.env`:

```bash
curl -s -X POST https://api.trycaspianai.com/v1/projects/sandbox \
  -H 'Content-Type: application/json' -d '{"name":"picket"}'
```

For Discord: discord.com/developers → New Application → Bot → copy the token,
turn on **MESSAGE CONTENT INTENT**, then invite the bot to your server.

## Configuration

All settings come from `.env`, and a real environment variable overrides the
file.

| Variable | Required | Purpose |
|---|---|---|
| `CASPIAN_API_KEY` | yes | Gateway authentication |
| `CASPIAN_BASE_URL` | no | Defaults to `https://api.trycaspianai.com` |
| `DISCORD_BOT_TOKEN` | yes | Connects the Discord channel |
| `FEATHERLESS_API_KEY` | no | Enables free-text intake, fuzzy mapping, offer classification, invoice reading |
| `PICKET_DISCORD_CHANNEL` | no | Fallback channel for tiles when no community has registered |
| `PICKET_EMAIL` | no | Override the agent's own address |
| `CLAIMANTS_KEY` | no | Second sandbox project, used only by `scripts/demo.py` |

## Run

```bash
./.venv/bin/python gateway.py
```

It prints the agent's email address and the Discord connection id, then polls
`/v1/events` once a second.

**Register a channel.** Post `picket here` in any Discord channel the bot can
see. The agent replies with a short code. This is how a channel opts in — a
Discord inbound event carries no channel or guild id, so the channel has to
introduce itself.

**Open a matter.** Email the printed address with subject `NEW`:

```
NEW
client: Blueprint Media Pvt. Ltd.
amount: 1,20,000
invoice: 2026-01-15
contact: accounts@client.example
line: invoiced in January, still chasing in August
```

Attach the invoice, or add an `invoice-url:` line. Two optional lines:

```
threshold: 6        # matching claims needed to arm the demand (2-12, default 4)
community: A1B2C3   # which registered channel hosts the tile
```

**Join a matter.** Email with subject `JOIN-<matter id>`, naming the client and
the amount. Plain English and Hinglish both work — *"Blueprint ne mera 2.1 lakh
ka invoice February se roka hai"* parses.

**Claimant replies.** `CONFIRM`, `OUT`, `ACCEPT`, `REJECT`.
**Client replies.** An offer in words or digits, `DISPUTE`, `VERIFY`, or `STOP`.

## Tests

```bash
./.venv/bin/python tests/test_spine.py    # 133 checks, no network, no API key
./.venv/bin/python tests/test_llm.py      # 26 checks against live Featherless
```

The offline suite drives the state machine with synthetic gateway events and
covers admission, privacy boundaries, crash recovery and ledger integrity. The
live suite needs `FEATHERLESS_API_KEY`; the vision checks skip themselves if
`tests/fixtures/` is missing.

## Verify a matter

```bash
./.venv/bin/python verify.py 1
```

```
[1] local hash chain (24 rows): INTACT
[2] gateway re-fetch: 23/23 chained events confirmed on /v1/events
[3] independence: last claim admitted at seq 21392, first client REPLY at
    seq 21420 -> claims PRECEDE the client's first reply
VERDICT: VERIFIED
```

Check 1 recomputes the local chain and names the first row that fails. Checks 2
and 3 re-fetch from the gateway and need `CASPIAN_API_KEY`.

## Troubleshooting

**`CASPIAN_API_KEY is not set`** — copy `.env.example` to `.env` and fill it.
The offline test suite needs no key at all.

**HTTP 403 on every gateway call** — the gateway's WAF rejects urllib's default
User-Agent. `gateway.py` already sends a browser UA; if you add your own raw
REST call, send one too.

**Nothing appears in Discord** — the bot needs MESSAGE CONTENT INTENT and must
be invited to the server. Then post `picket here` in the channel, or set
`PICKET_DISCORD_CHANNEL`.

**The tile posts but later updates lose the button** — edits are text-only by
design. The first post carries the blocks; the button survives subsequent
edits.

**Featherless returns HTTP 400** — the model is cold. `gateway.py` warms both
models at startup and prints their state; every call falls back to
deterministic parsing, so a cold model degrades behaviour instead of stopping it.

**Deleting `picket.db` replays the whole event history** — the poll cursor
lives in that database, so a fresh database against an existing Caspian project
starts from sequence 0 and re-processes every past event. Outbox dedup keys stop
duplicate sends only for effects still recorded in that database, and those are
gone with it. Either use a fresh Caspian project, or seed the cursor to the
current head before starting the gateway:

```bash
./.venv/bin/python -c "import db, verify; db.init(); \
  db.cursor_set('events_seq', max((e.get('seq', 0) for e in verify.fetch_events(0)), default=0))"
```

**A demand did not fire** — it needs `contact:` on the opening email, the
matter in `DEMAND_READY`, and every claimant confirmed. Check the ledger:
`sqlite3 picket.db "SELECT kind, caspian_seq FROM ledger WHERE matter_id=1"`.

**A claim was held instead of counted** — either the canonical key did not
match, the invoice was missing, or the attached document contradicted the claim.
The claimant is told which, and nothing is shared with anyone.

## Project layout

```
gateway.py    Caspian client, effect executor, event poller
router.py     raw gateway events -> typed core events with roles
machine.py    state machines for matters and claims; returns Effects
effects.py    view types (the privacy boundary) and message renderers
matcher.py    canonical keys, Featherless calls, deterministic fallbacks
db.py         schema, CAS transitions, hash-chained ledger
verify.py     re-derive the chain and re-fetch its events from the gateway
envfile.py    .env loader shared by the entry points
scripts/      demo driver
tests/        offline suite, live LLM suite, invoice fixtures
```

The core never touches the network: `machine.py` returns `Effect` objects that
`gateway.py` executes, which is what makes the offline suite possible. Business
logic never branches on transport:

```bash
grep -n "channel ==" machine.py db.py effects.py    # no matches
```

## Limitations

- The k-of-n threshold assumes enough people in one community share the same
  bad client. That density is unproven outside a seeded community.
- Claims are documented, not adjudicated. The agent cannot judge whether work
  was delivered, which is why the `DISPUTE` path exists.
- `DISPUTE` currently routes the objection to the claimant who raised the
  invoice; it does not yet remove that claim from the combined figure
  automatically.
- One negotiation round. The client offers a percentage or the full amount;
  per-invoice counter-offers are not modelled.
- The shared sending domain works inside the gateway but is weak against
  corporate spam filters.

Twelve verified SDK findings collected while building this are in
[FINDINGS.md](FINDINGS.md).

## License

MIT — see [LICENSE](LICENSE).
