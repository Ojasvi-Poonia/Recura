"""An advisory MCP server: the gate an AI payment agent asks before it acts.

Gateways now ship recovery agents, and any agent with tools can retry a payment or
message a customer. This server lets such an agent ask a neutral checker first:

    classify_failure   what a gateway's failure code means, and whether the customer
                       can fix it at all
    check_action       may this retry or contact go ahead? allowed, blocked, or
                       cannot_check, with the rule behind every answer
    preview_decision   what Recura would advise for a failure, priced, with doing
                       nothing as a real option

    recura mcp                     stdio, the way MCP clients start a local server
    recura mcp --db sqlite:///...  read the operator's records for the facts they cover

THE AGENT SUPPLIES THE PROPOSAL, NEVER THE FACTS
No tool accepts consent, opt-out, attempt counts, a pre-debit notice, or whether the
payment was made or disputed. An agent that wants a yes would supply whatever gets one.
Those facts come from the operator's records when a database is configured, or stay
unknown, and a rule whose facts are unknown answers "cannot check", which is never an
allowance (src/policy/unknowns.py). No tool returns the contract itself; every reason
names the rule it comes from.

Nothing here sends a message, retries a payment or moves money, and nothing here is a
language model: the answers are the same deterministic contract `POST /policy/check`
uses. v0.x interfaces are unstable until 1.0.

The tool functions are plain functions, so they are tested without an MCP client; only
`serve()` needs the `mcp` package (`pip install 'recura[mcp]'`).
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from . import __version__
from .clock import SystemClock
from .models import ActionType, Channel, ErrorObject, RiskEvent, SourceType
from .policy.unknowns import GateProposal, gate_check

INSTRUCTIONS = (
    "Recura is a neutral compliance gate for failed-payment recovery. Call check_action "
    "before you retry a payment or contact a customer about one, and do not act unless the "
    "answer is 'allowed'. 'cannot_check' means a rule needs a fact nobody has recorded "
    "(for example whether the payment has since been made); it is not permission. Recura "
    "never sends a message or moves money, and never accepts facts about the customer "
    "from you. v0.x interfaces are unstable until 1.0."
)

_clock = SystemClock()   # the process edge: real time enters here, nowhere deeper
_log = None              # a PolicyCheckLog when --db is given


def _now(at: str | None) -> datetime:
    if not at:
        return _clock.now()
    when = datetime.fromisoformat(at)
    return when if when.tzinfo else when.replace(tzinfo=_clock.now().tzinfo)


def classify_failure(code: str, gateway: str = "razorpay", reason: str | None = None,
                     source_type: SourceType = "payment") -> dict[str, Any]:
    """Explain a payment failure code from one of eight gateways.

    Returns the Razorpay reason it maps to, the failure class (FUNDS, AUTH_ABANDON,
    RISK_DECLINE, ...), whether the customer can recover it at all, and any retry delay
    the gateway states.
    """
    from .ingest.psp import ProfileError, load_profile
    from .taxonomy.mapping import MAPPING, classify

    try:
        profile = load_profile(gateway)
    except ProfileError as exc:
        return {"error": str(exc)}
    mapped_reason = profile.reason_for(reason or code)
    mapping = classify(ErrorObject(code=code, reason=mapped_reason), source_type)
    return {"gateway": profile.key, "code": code, "reason": mapped_reason,
            "mapped": mapped_reason in MAPPING,
            "failure_class": mapping.failure_class.value,
            "recoverability": mapping.recoverability.value,
            "min_retry_delay_hours": mapping.min_retry_delay_hours, "note": mapping.note}


def check_action(event_id: str, customer_id: str, action: ActionType, amount_paise: int,
                 episode_started_at: str, source_type: SourceType = "payment",
                 failure_reason: str | None = None, method: str | None = None,
                 mandate_id: str | None = None, sequence: int | None = None,
                 channel: Channel | None = None, template_id: str | None = None,
                 scheduled_at: str | None = None,
                 purpose: Literal["recovery", "consent_request"] = "recovery",
                 reserve_remaining_paise: int | None = None,
                 reserve_expires_at: str | None = None, reserve_revoked: bool = False,
                 ) -> dict[str, Any]:
    """Ask whether a retry, contact or escalation may go ahead, before taking it.

    Give the proposed action only. The answer is "allowed", "blocked" (with each rule and
    its reason), or "cannot_check" (with the rules whose facts nobody recorded). Act only
    on "allowed". `send_at`, when present, is the time the contract moved the action to.
    For a UPI Reserve Pay debit, give the block it draws on (`reserve_remaining_paise`
    and `reserve_expires_at`, and `reserve_revoked`). The block can only add a refusal.
    """
    if (reserve_remaining_paise is None) != (reserve_expires_at is None):
        return {"error": "a Reserve Pay block needs both reserve_remaining_paise and "
                         "reserve_expires_at"}
    block = (None if reserve_remaining_paise is None else
             {"remaining_paise": reserve_remaining_paise,
              "expires_at": _now(reserve_expires_at), "revoked": reserve_revoked})
    proposal = GateProposal(
        event_id=event_id, customer_id=customer_id, action=action,
        amount_paise=amount_paise, episode_started_at=_now(episode_started_at),
        source_type=source_type, failure_reason=failure_reason, method=method,
        mandate_id=mandate_id, sequence=sequence, channel=channel, template_id=template_id,
        scheduled_at=_now(scheduled_at) if scheduled_at else None, purpose=purpose,
        reserve_pay=block)
    return gate_check(proposal, _now(None), _log).model_dump(mode="json")


def preview_decision(code: str, amount_paise: int, gateway: str = "razorpay",
                     reason: str | None = None, method: str | None = None,
                     bank: str | None = None, source_type: SourceType = "payment",
                     ) -> dict[str, Any]:
    """What Recura would advise for one failure, with every option priced in paise.

    Takes failure fields only. With nothing known about the customer, no contact can be
    proposed (there is no consent on file), so the advice is about retries, timing,
    escalation, or doing nothing. Advice is not permission: put the chosen action to
    check_action before taking it.
    """
    from .agent import Agent
    from .ingest.psp import ProfileError, load_profile

    try:
        profile = load_profile(gateway)
    except ProfileError as exc:
        return {"error": str(exc)}
    now = _now(None)
    event = RiskEvent(
        event_id="mcp_preview", merchant_id="mcp", customer_id="mcp_preview",
        source_type=source_type, amount_paise=amount_paise, observed_at=now,
        razorpay_error=ErrorObject(code=code, reason=profile.reason_for(reason or code)),
        method=method, bank=bank)
    decision, _verdict = Agent.for_preview().preview(event, now)
    return {
        "action": decision.action.value,
        "failure_class": decision.failure_class.value,
        "recoverability": decision.recoverability.value,
        "expected_value_paise": decision.expected_value_paise,
        "p_recover": round(decision.p_recover, 4),
        "rationale": decision.rationale,
        "scheduled_at": str(decision.params.get("scheduled_at") or "") or None,
        "considered": [{"action": c.action.value, "expected_value_paise": c.expected_value_paise,
                        **({"scheduled_at": str(c.params["scheduled_at"])}
                           if c.params.get("scheduled_at") else {})}
                       for c in decision.considered],
        "note": "Advice only. Put the action to check_action before taking it.",
    }


TOOLS = (classify_failure, check_action, preview_decision)


def build(db: str | None = None):
    """The MCP server object, with the tools registered. Needs the `mcp` package."""
    from mcp.server.mcpserver import MCPServer

    global _log
    if db:
        from sqlalchemy import create_engine

        from .policy.check import PolicyCheckLog
        _log = PolicyCheckLog(create_engine(db, future=True))
    server = MCPServer(name="recura", instructions=INSTRUCTIONS, version=__version__)
    for tool in TOOLS:
        server.tool()(tool)
    return server


def serve(db: str | None = None) -> None:
    build(db).run("stdio")
