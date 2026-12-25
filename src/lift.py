"""`recura lift`: what a sender's recovery adds, measured against its holdout.

Reads two things from the record, and nothing else:
  - the contract checks (policy_checks), each carrying the customer's arm when a
    holdout was on (src/holdout.py);
  - the payments the operator recorded on each episode (episode_events, kind "paid").

An episode is a customer's event with at least one recovery check that recorded an arm.
Each customer counts in the arm their first such check recorded, whatever happened
after (intention to treat). The difference in paid rate is bootstrapped by resampling
whole customers, the unit that was randomised, with a fixed seed so the same record
always prints the same interval.

Contamination is counted, not hidden. A held-out customer is contaminated when a later
check recorded a different arm (the salt or fraction changed), when a recovery action
for them was allowed anyway, or when a contact was confirmed for them. They stay in the
holdout arm, which can only shrink the measured difference.

An episode with no payment recorded counts as unpaid, so the rates are floors until the
operator's payment records are complete and the episodes have run their course.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.engine import Engine

from .assignment import HOLDOUT, TREATMENT
from .policy.check import PolicyCheckLog, policy_checks, policy_contacts
from .policy.records import episode_events
from .shadow import MIN_CUSTOMERS_PER_ARM, _aa_check


@dataclass(frozen=True)
class ArmResult:
    arm: str
    customers: int
    episodes: int
    paid: int

    @property
    def paid_rate(self) -> float | None:
        return self.paid / self.episodes if self.episodes else None


@dataclass(frozen=True)
class Lift:
    arms: tuple[ArmResult, ...]
    difference_pp: float | None      # treatment minus holdout; None with too few customers
    ci_low_pp: float | None
    ci_high_pp: float | None
    contaminated: int                # held-out customers, counted in the holdout arm
    salt_versions: tuple[str, ...]
    fractions: tuple[float, ...]


def _when(text: str) -> datetime:
    return datetime.fromisoformat(text)


def _recovery_checks(engine: Engine, since: datetime | None) -> list[dict]:
    with engine.begin() as conn:
        rows = conn.execute(select(policy_checks)).mappings().all()
    out = []
    for row in rows:
        at = _when(row["checked_at"])
        if since is not None and at < since:
            continue
        if json.loads(row["request"]).get("purpose", "recovery") != "recovery":
            continue
        holdout = json.loads(row["history_used"]).get("holdout")
        out.append({**row, "at": at, "holdout": holdout})
    return sorted(out, key=lambda r: r["at"])


def _contacts(engine: Engine) -> list[tuple[str, datetime]]:
    with engine.begin() as conn:
        rows = conn.execute(select(policy_contacts.c.customer_id,
                                   policy_contacts.c.contacted_at)).all()
    return [(customer, _when(at)) for customer, at in rows]


def _paid(engine: Engine) -> set[tuple[str, str]]:
    with engine.begin() as conn:
        rows = conn.execute(select(episode_events.c.customer_id, episode_events.c.event_id)
                            .where(episode_events.c.kind == "paid")).all()
    return {(customer, event) for customer, event in rows}


def _contaminated(checks: list[dict], first: dict[str, tuple[str, datetime]],
                  contacts: list[tuple[str, datetime]]) -> set[str]:
    held = {c for c, (arm, _) in first.items() if arm == HOLDOUT}
    bad: set[str] = set()
    for row in checks:
        who = row["customer_id"]
        if who not in held or row["at"] < first[who][1]:
            continue
        changed = row["holdout"] is not None and row["holdout"]["arm"] != HOLDOUT
        if changed or row["allowed"]:
            bad.add(who)
    bad |= {who for who, at in contacts if who in held and at >= first[who][1]}
    return bad


def measure(engine: Engine, since: datetime | None = None) -> Lift:
    PolicyCheckLog(engine)          # creates the tables on a fresh record
    checks = _recovery_checks(engine, since)
    first: dict[str, tuple[str, datetime]] = {}
    episodes: dict[str, set[str]] = {}
    for row in checks:
        if row["holdout"] is None:
            continue
        first.setdefault(row["customer_id"], (row["holdout"]["arm"], row["at"]))
        episodes.setdefault(row["customer_id"], set()).add(row["event_id"])
    paid = _paid(engine)
    per_customer: dict[str, list[tuple[int, int]]] = {TREATMENT: [], HOLDOUT: []}
    for who, (arm, _) in first.items():
        events = episodes[who]
        per_customer[arm].append((sum((who, e) in paid for e in events), len(events)))
    arms = tuple(ArmResult(arm=arm, customers=len(rows), episodes=sum(n for _, n in rows),
                           paid=sum(p for p, _ in rows))
                 for arm, rows in per_customer.items())
    spread = _aa_check(per_customer)
    with_arm = [r["holdout"] for r in checks if r["holdout"] is not None]
    return Lift(
        arms=arms,
        difference_pp=spread.difference_pp if spread else None,
        ci_low_pp=spread.ci_low_pp if spread else None,
        ci_high_pp=spread.ci_high_pp if spread else None,
        contaminated=len(_contaminated(checks, first, _contacts(engine))),
        salt_versions=tuple(sorted({h["salt_version"] for h in with_arm})),
        fractions=tuple(sorted({h["fraction"] for h in with_arm})))


def render(lift: Lift) -> str:
    lines = ["Recovery lift against the holdout (paid episodes / episodes)"]
    for a in lift.arms:
        rate = "-" if a.paid_rate is None else f"{100 * a.paid_rate:.1f}%"
        lines.append(f"  {a.arm:<10} {a.customers:>6} customers  {a.paid:>6} / "
                     f"{a.episodes:<6} paid  {rate}")
    if lift.difference_pp is None:
        lines.append(f"  Too few customers for an interval: at least "
                     f"{MIN_CUSTOMERS_PER_ARM} in each arm.")
    else:
        lines.append(f"  Lift {lift.difference_pp:+.2f} percentage points, 95% interval "
                     f"[{lift.ci_low_pp:+.2f}, {lift.ci_high_pp:+.2f}]")
    lines.append(f"  Held-out customers contaminated: {lift.contaminated} "
                 "(kept in the holdout arm)")
    if len(lift.salt_versions) > 1 or len(lift.fractions) > 1:
        lines.append(f"  The split changed during the test: salts {lift.salt_versions}, "
                     f"fractions {lift.fractions}")
    lines.append("  Episodes with no payment recorded count as unpaid: rates are floors.")
    return "\n".join(lines)
