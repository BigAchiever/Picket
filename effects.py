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
    return "".join("[X]" if i < filled else "[ ]" for i in range(threshold))


def render_tile(v: MatterPublic) -> tuple[str, list]:
    meta = " · ".join(x for x in (v.sector, v.amount_band,
                                   f"{v.overdue_band} overdue" if v.overdue_band else "") if x)
    text = (f"PICKET · matter #{v.matter_no}\n"
            f"“{v.consent_line}”\n"
            f"{meta}\n"
            f"pips: {_pips(v.pips_filled, v.threshold)}"
            + ("  — SETTLED" if v.state.startswith("RESOLVED")
               else "  — THRESHOLD REACHED" if v.pips_filled >= v.threshold else ""))
    blocks = [{"type": "card", "title": f"PICKET · matter #{v.matter_no}",
               "body": f"“{v.consent_line}”\n{meta}\npips: {_pips(v.pips_filled, v.threshold)}",
               "buttons": [{"label": "JOIN", "value": f"join:{v.matter_no}"}]}]
    return text, blocks


def render_join_instruction(v: MatterPublic, intake_address: str, tapper_display: str) -> str:
    return (f"@{tapper_display} — to join matter #{v.matter_no}: email your invoice to "
            f"{intake_address} with subject JOIN-{v.matter_no}. Include lines "
            f"'client: <name as you know it>' and 'amount: <figure>' and attach the invoice. "
            f"Your identity stays sealed — the channel only ever sees the pip count.")


def render_public_refusal(v: MatterPublic) -> str:
    return (f"Not sharing who it is — that is the point. "
            f"Matter #{v.matter_no} stands at {v.pips_filled}/{v.threshold}.")


def render_claimant_receipt(v: ClaimantView) -> str:
    return (f"PICKET matter #{v.matter_no}: your claim of ₹{v.own_amount:,} is in, sealed. "
            f"Standing: {v.pips_filled}/{v.threshold}. You will only ever be shown your own claim.")


def render_confirm_request(v: ClaimantView) -> str:
    return (f"PICKET matter #{v.matter_no}: threshold reached ({v.pips_filled}/{v.threshold}). "
            f"Combined documented claims: ₹{v.total_amount:,}. "
            f"Reply CONFIRM to authorise the demand including your ₹{v.own_amount:,}, "
            f"or OUT to withdraw. Nothing is sent until every claimant confirms.")


def render_offer_relay(v: ClaimantView, pct: int) -> str:
    offered = v.own_amount * pct // 100
    what = ("your full ₹{:,}".format(v.own_amount) if pct >= 100
            else "₹{:,} ({}% of your ₹{:,})".format(offered, pct, v.own_amount))
    return (f"PICKET matter #{v.matter_no}: the client has made an offer. "
            f"For your claim it means {what}. "
            f"Reply ACCEPT or REJECT — your decision is yours alone; the other parties "
            f"answer separately and never see yours.")


def render_closing(matter_no: int, accepted: int, rejected: int) -> str:
    total = accepted + rejected
    lines = [f"Matter #{matter_no}: {accepted} of {total} parties accepted your offer; "
             f"those claims are settled."]
    if rejected:
        lines.append(f"{rejected} declined and continue to expect payment in full; "
                     f"those claims remain open, independently.")
    lines.append("— PICKET")
    return "\n".join(lines)


def render_demand(v: ClientAggregate, reply_address: str) -> str:
    seq_line = (f"These claims were registered independently at gateway sequence numbers "
                f"{', '.join(map(str, v.seq_list))}, prior to any contact with you.\n"
                if v.seq_list else "")
    return (f"To whom it may concern,\n\n"
            f"I am PICKET, an automated agent authorised to represent {v.count} parties who "
            f"hold unpaid invoices against your organisation totalling ₹{v.total_amount:,}, "
            f"the oldest {v.oldest_days} days past due. Each claim is supported by an invoice "
            f"document. The parties have not been introduced to one another; I am authorised "
            f"to settle each claim independently.\n\n{seq_line}"
            f"Reply to this address to resolve any or all of the claims. "
            f"If you dispute a specific invoice, say which, and that claim will be handled "
            f"separately and excluded from the combined figure.\n\n"
            f"Reply STOP to route all future correspondence regarding this matter to a "
            f"single address of your choosing.\n\n— PICKET (matter #{v.matter_no})")
