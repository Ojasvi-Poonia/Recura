"""`recura lift`: the paid-rate difference between a sender's treated and held-out
customers.

Reads, without writing anything:
  - the contract checks (policy_checks), each carrying the customer's arm when a
    holdout was on (src/holdout.py);
  - the payments the operator recorded (episode_events, kind "paid");
  - the contacts the sender confirmed (policy_contacts).

The unit is the customer, the unit that was randomised. A customer is enrolled by their
first recovery check that recorded an arm; that check fixes their arm (intention to
treat) and their episode (its event). Only that first episode counts, because whether a
customer has a later episode can itself depend on the treatment.

  - An episode already paid when it was enrolled is left out, and counted.
  - An episode enrolled less than the contract's episode.max_days before the time asked
    is still running: left out, and counted.
  - A held-out customer is contaminated when a later check recorded a different arm,
    when a recovery action for them was allowed anyway, or when a contact was confirmed
    for them. They stay in the holdout arm and are counted.

The difference is bootstrapped over customers with a fixed seed. It is not reported
when the split changed (more than one salt version or fraction among the enrolled), as
pooling periods with different shares held out would mix them unevenly. `--since`
keeps customers first enrolled at or after a time, so a new split can be read alone.

This is the observed difference in payments the operator recorded. It is a causal
estimate only if payments are recorded the same way for both arms and enrolment does
not depend on the arm, which the sender has to make true.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import inspect, select
from sqlalchemy.engine import Engine

from .assignment import HOLDOUT, TREATMENT
from .holdout import is_recovery
from .policy.check import policy_checks, policy_contacts
from .policy.engine import load_policy
from .policy.records import episode_events
from .shadow import MIN_CUSTOMERS_PER_ARM, _aa_check

NEEDED_TABLES = ("policy_checks", "policy_contacts", "episode_events")


class NoRecord(Exception):
    """The database holds no check record to read."""


@dataclass(frozen=True)
class ArmResult:
    arm: str
    customers: int
    paid: int

    @property
    def paid_rate(self) -> float | None:
        return self.paid / self.customers if self.customers else None


@dataclass(frozen=True)
class Lift:
    arms: tuple[ArmResult, ...]
    difference_pp: float | None      # treatment minus holdout; None when not reportable
    ci_low_pp: float | None
    ci_high_pp: float | None
    not_reported_because: str | None
    already_paid: int                # enrolled after their payment: left out
    still_running: int               # enrolled within episode.max_days: left out
    contaminated: int                # held-out customers, kept in the holdout arm
    salt_versions: tuple[str, ...]
    fractions: tuple[float, ...]


@dataclass(frozen=True)
class _Enrolled:
    customer_id: str
    arm: str
    event_id: str
    at: datetime
    salt_version: str
    fraction: float


def _checks(engine: Engine) -> list[dict]:
    with engine.begin() as conn:
        rows = conn.execute(select(policy_checks)).mappings().all()
    out = []
    for row in rows:
        request = json.loads(row["request"])
        if not is_recovery(request.get("purpose"), request.get("action")):
            continue
        out.append({"check_id": row["check_id"], "customer_id": row["customer_id"],
                    "event_id": row["event_id"], "allowed": bool(row["allowed"]),
                    "at": datetime.fromisoformat(row["checked_at"]),
                    "holdout": json.loads(row["history_used"]).get("holdout")})
    # check_id breaks ties between checks at the same instant, whatever order the
    # database returns rows in.
    return sorted(out, key=lambda r: (r["at"], r["check_id"]))


def _enrolled(checks: list[dict]) -> dict[str, _Enrolled]:
    first: dict[str, _Enrolled] = {}
    for row in checks:
        h = row["holdout"]
        if h is not None and row["customer_id"] not in first:
            first[row["customer_id"]] = _Enrolled(row["customer_id"], h["arm"],
                                                  row["event_id"], row["at"],
                                                  h["salt_version"], h["fraction"])
    return first


def _paid_at(engine: Engine) -> dict[tuple[str, str], datetime]:
    with engine.begin() as conn:
        rows = conn.execute(select(episode_events.c.customer_id, episode_events.c.event_id,
                                   episode_events.c.at)
                            .where(episode_events.c.kind == "paid")).all()
    earliest: dict[tuple[str, str], datetime] = {}
    for customer, event, at in rows:
        when = datetime.fromisoformat(at)
        key = (customer, event)
        earliest[key] = min(earliest.get(key, when), when)
    return earliest


def _contaminated(checks: list[dict], enrolled: dict[str, _Enrolled],
                  engine: Engine) -> set[str]:
    held = {who: e.at for who, e in enrolled.items() if e.arm == HOLDOUT}
    bad = {r["customer_id"] for r in checks
           if r["customer_id"] in held and r["at"] >= held[r["customer_id"]]
           and (r["allowed"] or (r["holdout"] is not None and r["holdout"]["arm"] != HOLDOUT))}
    with engine.begin() as conn:
        contacts = conn.execute(select(policy_contacts.c.customer_id,
                                       policy_contacts.c.contacted_at)).all()
    bad |= {who for who, at in contacts
            if who in held and datetime.fromisoformat(at) >= held[who]}
    return bad


def measure(engine: Engine, now: datetime, since: datetime | None = None,
            policy: dict | None = None) -> Lift:
    """Read the record as of `now`. Raises NoRecord on a database without one."""
    present = set(inspect(engine).get_table_names())
    if missing := [t for t in NEEDED_TABLES if t not in present]:
        raise NoRecord(f"no check record here (missing {', '.join(missing)})")
    horizon = timedelta(days=(policy or load_policy())["episode"]["max_days"])
    checks = _checks(engine)
    enrolled = _enrolled(checks)                 # from the whole history, before --since
    cohort = [e for e in enrolled.values() if since is None or e.at >= since]
    paid_at = _paid_at(engine)
    already = [e for e in cohort if (p := paid_at.get((e.customer_id, e.event_id)))
               and p <= e.at]
    running = [e for e in cohort if e not in already and now - e.at < horizon]
    counted = sorted((e for e in cohort if e not in already and e not in running),
                     key=lambda e: e.customer_id)
    per_customer: dict[str, list[tuple[int, int]]] = {TREATMENT: [], HOLDOUT: []}
    for e in counted:
        per_customer[e.arm].append((int((e.customer_id, e.event_id) in paid_at), 1))
    versions = tuple(sorted({e.salt_version for e in cohort}))
    fractions = tuple(sorted({e.fraction for e in cohort}))
    reason = None
    if len(versions) > 1 or len(fractions) > 1:
        reason = "the split changed; read each period alone with --since"
    elif min(len(rows) for rows in per_customer.values()) < MIN_CUSTOMERS_PER_ARM:
        reason = f"fewer than {MIN_CUSTOMERS_PER_ARM} counted customers in an arm"
    spread = None if reason else _aa_check(per_customer)
    contaminated = _contaminated(checks, enrolled, engine) & {e.customer_id for e in cohort}
    return Lift(
        arms=tuple(ArmResult(arm, len(rows), sum(p for p, _ in rows))
                   for arm, rows in per_customer.items()),
        difference_pp=spread.difference_pp if spread else None,
        ci_low_pp=spread.ci_low_pp if spread else None,
        ci_high_pp=spread.ci_high_pp if spread else None,
        not_reported_because=reason, already_paid=len(already), still_running=len(running),
        contaminated=len(contaminated), salt_versions=versions, fractions=fractions)


def render(lift: Lift) -> str:
    lines = ["Paid rate by arm (customers whose first episode ended paid)"]
    for a in lift.arms:
        rate = "-" if a.paid_rate is None else f"{100 * a.paid_rate:.1f}%"
        lines.append(f"  {a.arm:<10} {a.paid:>6} / {a.customers:<6} {rate}")
    if lift.not_reported_because:
        lines.append(f"  No difference reported: {lift.not_reported_because}.")
    else:
        lines.append(f"  Difference {lift.difference_pp:+.2f} percentage points, 95% interval "
                     f"[{lift.ci_low_pp:+.2f}, {lift.ci_high_pp:+.2f}]")
    lines.append(f"  Left out: {lift.already_paid} already paid when enrolled, "
                 f"{lift.still_running} still running")
    lines.append(f"  Held-out customers contaminated: {lift.contaminated} "
                 "(kept in the holdout arm)")
    lines.append("  Counts payments the operator recorded; an unrecorded payment reads as "
                 "unpaid in either arm.")
    return "\n".join(lines)
