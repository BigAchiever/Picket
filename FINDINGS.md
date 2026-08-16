# caspian-sdk: field notes from building PICKET

Everything below was observed live against `api.trycaspianai.com` on 15–16 Aug 2026
(SDK 0.6.4), while building an agent that pushes past the quickstart: cold outbound
to strangers, Discord buttons, message edits, multi-tenant identities, and an audit
trail keyed to `/v1/events`. Repro steps included. Filed in the spirit of "you only
find these by shipping."

## Things that worked better than documented

1. **Button taps are fully shipped.** Docs describe interaction delivery as
   roadmap; in practice `interaction.received` arrives reliably on
   `on_interaction` with `value`, `conversation_id`, `source_message`, **and the
   tapper's identity** (`sender.address` / `sender.name`). PICKET's JOIN flow is
   built on this and it never missed a tap.
2. **`edit()` preserves Discord components.** Editing an outbound message's text
   leaves its buttons intact. Our public tile mutates state dozens of times per
   matter through one message. (Repro: post blocks with a button, `edit(id, "new
   text")`, fetch via Discord REST — `components` still present.)
3. **Multi-tenant identities are a sleeper feature.** `create_customer()` +
   `create_agent()` + `connect_email(customer_id=…, agent_id=…)` minted five
   isolated inboxes on one project in seconds. Almost nobody seems to use this.

## Friction, with repro

4. **`initiate()` returns 202 with no `conversation_id`.** The conversation is
   created asynchronously by the worker. Every caller who wants to continue the
   thread must poll `/v1/events` for `message.sent` and harvest the id (~25 lines
   of boilerplate that could be one field in the 202 body, even if provisional).
5. **The SDK's `initiate()` sends text only.** `InitiateCreate` accepts `blocks`
   and `media`, but the helper drops them — cold sends with buttons require a raw
   `POST /v1/connections/{id}/initiate`. Same for email: no subject field exists,
   so cold email lands as "(no subject)".
6. **Each cold inbound email mints a fresh `conversation_id`.** Replies to our
   outbound thread correctly, but a counterparty who *initiates* (or whose mailer
   breaks `References`) arrives on a new conversation every time. Any real agent
   needs sender-address correlation as a fallback; worth documenting as the
   intended pattern.
7. **The gateway WAF 403s Python's default urllib User-Agent.** Raw REST calls
   fail until you send a browser UA. Either allow common SDK/script UAs or note
   it in the API docs.
8. **`edit()` is text-only.** Passing `text=None` with blocks 422s; there is no
   blocks-edit path, so a tile's *card* body goes stale while its plain-text
   content stays current. A `blocks` parameter on the edit endpoint would let
   public-surface agents keep rich messages truthful.
9. **`create_agent(name)` takes no `customer_id`.** The pairing happens only at
   `connect_*` time, and connecting with an unknown pair 404s ("Customer not
   found") — fine once understood, but the error suggests the customer should
   have been auto-created; a doc line would save the round-trip.

10. **Bare `GET /v1/events` (no cursor) returns a stale window, not the newest
    events.** With ~21k events on a project, the uncursored call returned a page
    ending hundreds of seqs behind the true head; a `max(seq)` computed from it
    silently lagged, which replayed an entire prior run into a fresh database
    when we used it to seed our poll cursor. Repro: compare `max(seq)` from the
    bare call against following `next_cursor` to exhaustion. Rule we adopted:
    never trust the first page to be current — always paginate to the end.

11. **Discord card `body` is silently dropped; `initiate` needs `text` as well as
    `blocks`.** Posting a card with `{"type":"card","title":...,"body":...,"buttons":[...]}`
    renders the title and the button but never the body, and posting `blocks`
    with no `text` yields a near-empty message. Because `edit()` is text-only,
    the same tile looked correct from its first edit onward — so the defect only
    ever showed on a tile's first appearance, which is exactly the frame a demo
    video opens on. Repro: initiate with blocks only, screenshot; initiate with
    text+blocks, screenshot. Both are accepted (202 queued); only the second is
    legible. Rule we adopted: put the real content in `text` and treat the card
    purely as a button holder.

12. **A Discord inbound event carries no channel id and no guild id.** The
    payload gives `chat_type: "guild"`, the sender's Discord handle, and an
    opaque Caspian `conversation_id` — nothing that identifies which channel or
    which server the message came from. An agent therefore cannot learn where it
    is; it can only be told out of band, which is why single-channel deployments
    end up hardcoding a channel id in config. The way out is that
    `send_message(conversation_id, text=..., blocks=...)` accepts blocks, so a
    channel can register *itself* from inside itself and the agent can post
    interactive tiles back to a channel whose id it never learns. Repro: post in
    a guild channel, read the resulting `message.received` event, and look for a
    channel field. Exposing `channel_id`/`guild_id` on inbound Discord events
    would make multi-community agents straightforward.

## The feature request that falls out of PICKET

`/v1/events`' monotonic `seq` turned out to be the most valuable primitive in the
whole build: it let us hash-chain an audit ledger whose ordering is enforced by
*your* infrastructure, not ours — `verify.py` re-fetches every referenced event
and proves our coalition formed before the counterparty was ever contacted.
A documented guarantee on `seq` monotonicity + event retention would make
"Caspian as notary" a real pattern for any agent whose actions need to be
provable after the fact.
