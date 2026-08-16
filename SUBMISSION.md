# Submission copy (Devpost + Unstop) — paste-ready

## Title
PICKET — the picket line where nobody has to go first

## Elevator pitch (≤200 chars)
Four freelancers who've never met speak as one against the client who owes all of them — negotiated before the coalition ever learns its own members, provably formed before the client knew it existed.

## What it does
A freelancer opens a matter by emailing an invoice. A tile appears in their community Discord — one public sentence, amount band, empty pips, a JOIN button. No client name, ever. Strangers tap JOIN and email their own invoices, naming the client independently — plain text or Hinglish. Admission is deterministic key-matching; at 4/4 every claimant privately confirms, and ONE cold email lands at the client's desk: count, total, oldest age, no names — plus the Caspian gateway sequence numbers proving every claim predates the email. The client's reply is classified and relayed to each claimant individually; each accepts or rejects alone. Three settle, one stays open. They still haven't met. Every resolved claimant walks away with a portable, ledger-anchored receipt — and the accused can reply VERIFY at any time to receive an integrity pack proving the coalition is real without learning a single name.

## How we built it
- **caspian-sdk, two channels, one handler.** Email carries the sealed claimant lanes and the cold demand (`initiate()` — the client never opted in). Discord carries the public commons (`group_visibility` + a JOIN button whose tap arrives with the tapper's identity; pips fill by `edit()` — the button survives, verified live). Five isolated demo identities via `create_customer`/`create_agent`. Role comes from the database; the state machine, ledger and admission logic never branch on transport (`grep "channel ==" machine.py db.py effects.py` → nothing).
- **The ledger is the product.** Every transition lands in an append-only hash chain stamped with `/v1/events`' monotonic seq — a log we don't control. `verify.py` re-fetches every referenced event live and proves the coalition formed before the counterparty was contacted. Strip the SDK and the audit trail degrades to a JSON file the operator wrote.
- **Featherless (Qwen2.5-7B + Qwen3-Embedding), disciplined.** Hinglish extraction ("2.1 lakh" → 210000), fuzzy mapping ("that media agency in Andheri" → the right matter, with tested zero false admits), semantic offer classification ("we can do sixty percent" → PARTIAL 60). The model can suggest; it can never admit a claim, transition state, or write a number to the client. No logging of prompts/completions — this agent reads people's financial disputes.
- 133 offline tests (no network, no key), 26 live LLM tests, everything in the demo runs through the live gateway with zero mocks.

## Challenges
Caspian's `initiate()` returns 202 with no conversation id (we harvest it off `message.sent`); each cold inbound email mints a fresh conversation (we correlate by sender); the SDK's cold-send helper drops blocks (raw REST); the gateway WAF 403s urllib's default UA. All twelve findings, with repros, are in FINDINGS.md — including three undocumented strengths.

## Accomplishments
The demand email that opens the demo is generated, sent and received live: "₹480,000 · 4 parties · 213 days · registered at gateway seq 21380, 21384, 21389, 21392, prior to any contact with you." And `verify.py` proving it against Caspian's own event log: 23/23 chained events confirmed, independence verified.

## What we learned
Anonymity is strongest as a schema property (the renderers' types cannot carry other claimants' data), and an audit trail is only as credible as the party who orders it — which is why the gateway's seq counter, not our database, is the notary.

## What's next
Real community pilots (the k=4 density assumption is honest in the README), per-invoice dispute handling, and a documented seq-monotonicity guarantee from Caspian to make "gateway as notary" a first-class pattern.

## Built with
python · caspian-sdk · featherless.ai (Qwen2.5-7B-Instruct, Qwen3-Embedding-0.6B) · sqlite · discord

## Links
- Repo: <public GitHub URL>
- Video (75s): <YouTube URL>
- Uncut single-take run: <YouTube URL, unlisted>
