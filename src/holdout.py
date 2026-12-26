"""A measurement holdout for any sender, behind the contract check.

A sender that asks the check before every recovery action (POST /policy/check) can opt
in to a holdout: a fixed share of its customers, chosen by the configured secret salt,
gets no Recura-governed recovery. For those customers an action the contract would allow
is answered "held out" instead, and the answer records which arm the customer is in.
`recura lift` (src/lift.py) then compares how often each arm's episodes end paid.

    RECURA_HOLDOUT_FRACTION   share of customers held out, above 0 and at most 0.5
    RECURA_ASSIGNMENT_SALT    must be set: the public default would let anyone compute
                              which customers are held out (src/assignment.py)

What it never does:
  - hold back a consent request or anything the contract already refuses: it only turns
    an allowance into "held out", so it adds refusals and never removes one;
  - touch a notice the sender is required to send: those are not proposals to the check,
    and nothing here stops the sender sending them;
  - send anything. It is an answer to a question the sender asked.

Off unless RECURA_HOLDOUT_FRACTION is set.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass

from pydantic import BaseModel

from .assignment import HOLDOUT, AssignmentSalt, assign_arm, salt_from_env

FRACTION_ENV = "RECURA_HOLDOUT_FRACTION"
MAX_FRACTION = 0.5
HOLDOUT_RULE = "recura.holdout"
HOLDOUT_REASON = ("Held out: this customer is in the measurement holdout, so Recura "
                  "governs no recovery action for them. Required notices are not affected.")


class HoldoutUsed(BaseModel):
    """What a check recorded about the holdout. The salt itself is never written."""

    arm: str
    salt_version: str
    fraction: float


@dataclass(frozen=True)
class Holdout:
    fraction: float
    salt: AssignmentSalt

    def __post_init__(self) -> None:
        if not 0.0 < self.fraction <= MAX_FRACTION:
            raise ValueError(f"{FRACTION_ENV} must be above 0 and at most {MAX_FRACTION}, "
                             f"not {self.fraction}")
        if self.salt.is_public_default:
            raise ValueError("a holdout needs a private salt: set RECURA_ASSIGNMENT_SALT. "
                             "With the public default anyone can tell who is held out")

    def used(self, customer_id: str) -> HoldoutUsed:
        return HoldoutUsed(arm=assign_arm(customer_id, self.fraction, self.salt.value),
                           salt_version=self.salt.version, fraction=self.fraction)


def holds_back(used: HoldoutUsed | None) -> bool:
    return used is not None and used.arm == HOLDOUT


def is_recovery(purpose: str | None, action: str | None) -> bool:
    """A request to act on a customer's recovery: not a consent request, not NO_ACTION.
    The holdout applies to these only, and `recura lift` counts these only."""
    return (purpose or "recovery") == "recovery" and action != "NO_ACTION"


def holdout_from_env(environ: Mapping[str, str] | None = None) -> Holdout | None:
    """The configured holdout, or None when it is off. A bad setting fails loudly."""
    env = os.environ if environ is None else environ
    raw = (env.get(FRACTION_ENV) or "").strip()
    if not raw:
        return None
    try:
        fraction = float(raw)
    except ValueError as exc:
        raise ValueError(f"{FRACTION_ENV} must be a number, not {raw!r}") from exc
    return Holdout(fraction=fraction, salt=salt_from_env(env))
