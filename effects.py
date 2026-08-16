"""The privacy boundary. Three surfaces, three view types, three renderers.

The dataclasses below are the ONLY inputs the renderers accept, and their
fields simply do not include the sealed data (client name, claimant identities,
other claimants' anything). Leakage is a type error, not a policy violation.

Renderers return Effect objects; gateway.py executes them. The core never
touches the network, which is what makes the spine testable offline.
"""
from dataclasses import dataclass, field


# ---------------------------------------------------------------- effects
@dataclass
class Effect:
    kind: str            # tile_edit | tile_post | tile_reply | email_cold | email_reply
    target: str          # message_id / channel_id / conversation_id / address
    text: str = ""
    blocks: list = None
    matter_id: int = 0
    dedup_key: str = ""


# ---------------------------------------------------------------- view types
@dataclass(frozen=True)
class MatterPublic:
    """Everything the public tile may ever know."""
    matter_no: int
    sector: str
    amount_band: str
    overdue_band: str
    consent_line: str
    pips_filled: int
    threshold: int
    state: str


@dataclass(frozen=True)
class ClaimantView:
    """A claimant sees their own claim + aggregate counts. Nothing else."""
    matter_no: int
    own_amount: int
    own_invoice_date: str
    pips_filled: int
    threshold: int
    total_amount: int      # aggregate, allowed per plan (count-level info)


@dataclass(frozen=True)
class ClientAggregate:
    """The accused client sees numbers, never names."""
    matter_no: int
    count: int
    total_amount: int
    oldest_days: int
    seq_list: list = field(default_factory=list)   # gateway seqs proving independence


# ---------------------------------------------------------------- view builders
def tile_view(matter: dict, pips: int) -> MatterPublic:
    return MatterPublic(matter["id"], matter["sector"] or "", matter["amount_band"] or "",
                        matter["overdue_band"] or "", matter["consent_line"],
                        pips, matter["threshold"], matter["state"])


def claimant_view(matter: dict, claim: dict, pips: int, total: int) -> ClaimantView:
    return ClaimantView(matter["id"], claim["amount_int"] or 0,
                        claim["invoice_date"] or "", pips, matter["threshold"], total)


def client_view(matter: dict, claims: list, oldest_days: int, seq_list=None) -> ClientAggregate:
    return ClientAggregate(matter["id"], len(claims),
                           sum(c["amount_int"] or 0 for c in claims),
                           oldest_days, seq_list or [])


# ---------------------------------------------------------------- renderers
def _pips(filled, threshold):
    return "".join("🟩" if i < filled else "⬜" for i in range(threshold))


def render_tile(v: MatterPublic) -> tuple[str, list]:
    meta = " · ".join(x for x in (v.sector, v.amount_band,
                                   f"{v.overdue_band} overdue" if v.overdue_band else "") if x)
    if v.state.startswith("RESOLVED"):
        status = f"{_pips(v.pips_filled, v.threshold)}  **SETTLED**"
    elif v.pips_filled >= v.threshold:
        status = f"{_pips(v.pips_filled, v.threshold)}  **THRESHOLD REACHED — demand armed**"
    else:
        status = f"{_pips(v.pips_filled, v.threshold)}  **{v.pips_filled}/{v.threshold} joined**"
    cta = ("\n_Same client owing you too? Tap JOIN — the channel only ever "
           "sees the count._" if v.pips_filled < v.threshold
           and not v.state.startswith("RESOLVED") else "")
    text = (f"**PICKET · matter #{v.matter_no}**\n"
            f"> “{v.consent_line}”\n"
            f"`{meta}`\n\n{status}{cta}")
    blocks = [{"type": "card", "title": f"PICKET · matter #{v.matter_no}",
               "body": "Tap JOIN for the private intake steps — identities stay sealed.",
               "buttons": [{"label": "JOIN", "value": f"join:{v.matter_no}"}]}]
    return text, blocks


def render_join_instruction(v: MatterPublic, intake_address: str) -> str:
    # Deliberately does NOT name who tapped: a Discord button tap is invisible
    # to other members, and naming the tapper here would be the exact
    # first-mover exposure this system exists to prevent.
    return (f"✅ **Tap received — how to join matter #{v.matter_no}**\n"
            f"Email your invoice to **{intake_address}** with subject **JOIN-{v.matter_no}**:\n"
            f"```\nclient: <name as you know it>\namount: <figure>\n```\n"
            f"Attach the invoice (or an `invoice-url:` line). Plain text or Hinglish both work.\n"
            f"**What happens next:** when {v.threshold} independent claims match, ONE combined "
            f"demand goes to the client — no names, ever.\n"
            f"_Identities stay sealed — this channel only ever sees the pip count._")


def render_community_registered(code: str, intake_address: str) -> str:
    return (f"✅ **This channel is now a PICKET commons.**\n"
            f"Its code is `{code}`.\n"
            f"To open a matter here, email **{intake_address}** with subject "
            f"**NEW** and include this line:\n"
            f"```\ncommunity: {code}\n```\n"
            f"The tile appears here. The client's name never does.")


def render_community_already(code: str) -> str:
    return f"This channel is already a PICKET commons. Its code is `{code}`."


def render_public_refusal(v: MatterPublic) -> str:
    return (f"**Not sharing who it is — that is the point.** "
            f"Matter #{v.matter_no} stands at {_pips(v.pips_filled, v.threshold)} "
            f"**{v.pips_filled}/{v.threshold}**.")


def render_claimant_receipt(v: ClaimantView) -> str:
    return (f"PICKET · matter #{v.matter_no} — your claim is in, sealed.\n\n"
            f"  Your claim : ₹{v.own_amount:,}\n"
            f"  Standing   : {v.pips_filled}/{v.threshold} claims matched\n\n"
            f"You will only ever be shown your own claim — never anyone else's.")


def render_confirm_request(v: ClaimantView, restated: bool = False,
                           previous_total: int | None = None) -> str:
    if restated and previous_total:
        head = (f"PICKET · matter #{v.matter_no} — the combined figure has changed\n\n"
                f"You confirmed against ₹{previous_total:,}. Someone has since "
                f"withdrawn or joined, so that figure no longer holds and your "
                f"earlier confirmation does not carry over.\n\n")
    else:
        head = (f"PICKET · matter #{v.matter_no} — THRESHOLD REACHED "
                f"({v.pips_filled}/{v.threshold})\n\n")
    return (head +
            f"  Combined documented claims : ₹{v.total_amount:,}\n"
            f"  Your claim                 : ₹{v.own_amount:,}\n\n"
            f"Reply CONFIRM to authorise the demand including your claim.\n"
            f"Reply OUT to withdraw — your data stays sealed either way.\n\n"
            f"Nothing is sent to the client until every claimant confirms.")


def render_offer_relay(v: ClaimantView, pct: int) -> str:
    offered = v.own_amount * pct // 100
    what = ("your full ₹{:,}".format(v.own_amount) if pct >= 100
            else "₹{:,} ({}% of your ₹{:,})".format(offered, pct, v.own_amount))
    return (f"PICKET · matter #{v.matter_no} — the client has made an offer.\n\n"
            f"  For your claim it means : {what}\n\n"
            f"Reply ACCEPT or REJECT.\n"
            f"Your decision is yours alone — the other parties answer separately "
            f"and never see yours.")


def render_closing(matter_no: int, accepted: int, rejected: int) -> str:
    total = accepted + rejected
    lines = [f"Matter #{matter_no}: {accepted} of {total} parties accepted your offer; "
             f"those claims are settled."]
    if rejected:
        lines.append(f"{rejected} declined and continue to expect payment in full; "
                     f"those claims remain open, independently.")
    lines.append("— PICKET")
    return "\n".join(lines)


def render_receipt(v: ClaimantView, decision: str, root_hash: str,
                   chain_len: int, seq_list: list) -> str:
    outcome = ("settled on the accepted terms" if decision == "ACCEPT"
               else "remains open and documented")
    return (f"PICKET RECEIPT · matter #{v.matter_no}\n"
            f"Your claim of ₹{v.own_amount:,} {outcome}.\n\n"
            f"This receipt is anchored to an append-only ledger of {chain_len} events, "
            f"root hash {root_hash[:16]}…, ordered by the Caspian gateway's own "
            f"sequence numbers ({', '.join(map(str, seq_list))}).\n"
            f"Any party with gateway access can re-verify the chain (verify.py). "
            f"It proves your claim's place in the matter without naming anyone else — "
            f"including you, to them.")


def render_integrity_pack(v: ClientAggregate, root_hash: str, chain_len: int,
                          kinds: list) -> str:
    return (f"PICKET INTEGRITY PACK · matter #{v.matter_no}\n\n"
            f"You asked to verify. Here is the audit surface of this matter:\n"
            f"- {v.count} independent claims totalling ₹{v.total_amount:,}, "
            f"oldest {v.oldest_days} days\n"
            f"- registered at gateway seq {', '.join(map(str, v.seq_list))} — "
            f"all prior to any contact with you\n"
            f"- {chain_len} hash-chained events, root {root_hash[:16]}…\n"
            f"- event kinds, in order: {' → '.join(kinds)}\n\n"
            f"The chain is ordered by the Caspian gateway's sequence counter, which "
            f"neither we nor the claimants control; any auditor with gateway access "
            f"can re-derive it. No identities are disclosed by design — the proof is "
            f"that the coalition is real, not who it is.")


def render_demand(v: ClientAggregate, reply_address: str) -> str:
    seq_line = (f"  Registered independently at gateway sequence numbers "
                f"{', '.join(map(str, v.seq_list))},\n  prior to any contact with you.\n"
                if v.seq_list else "")
    return (f"PICKET — COLLECTIVE CLAIM NOTICE · matter #{v.matter_no}\n\n"
            f"To whom it may concern,\n\n"
            f"I am PICKET, an automated agent authorised to represent {v.count} parties "
            f"who hold unpaid invoices against your organisation.\n\n"
            f"  Combined amount   : ₹{v.total_amount:,}\n"
            f"  Documented claims : {v.count} (each supported by an invoice document)\n"
            f"  Oldest invoice    : {v.oldest_days} days past due\n{seq_line}\n"
            f"The parties have not been introduced to one another; I am authorised to "
            f"settle each claim independently.\n\n"
            f"Reply to this address with any of:\n\n"
            f"  an offer  — e.g. \"we will settle in full\" or \"we offer 60%\"\n"
            f"  DISPUTE   — tell us which invoice you contest and what is wrong with\n"
            f"              it; it goes to that party directly, and no one else\n"
            f"  VERIFY    — receive a cryptographic integrity pack proving these claims\n"
            f"              were registered before this email existed\n"
            f"  STOP      — route all future correspondence to a single address you name\n\n"
            f"— PICKET (matter #{v.matter_no})")
