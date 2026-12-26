"""The contract check over HTTP, without the decision stack.

The routes a sender calls before and after it acts: POST /policy/check, contacts, holds,
the customer's contact history, and the operator records a verdict rests on. They are
answered by policy.yaml and the operator's own records, never by a model, so nothing
here imports the agent, the language-model providers or shadow mode. A test walks the
imports reachable from this module to keep it that way (tests/test_invariants.py).

`router` is mounted by the full app in `src/api/main.py`. `gate_app` serves it alone,
with a health check, for a deployment that only gates (`recura serve --gate-only`, the
service image). Records live in the database named by RECURA_SHADOW_DB, the same one
shadow mode uses when both run. Every route needs RECURA_API_KEY and fails closed.
"""

from __future__ import annotations

import hmac
import os
import threading
from contextlib import asynccontextmanager
from functools import lru_cache
from typing import Annotated

from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, Path
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import create_engine
from sqlalchemy.engine import Engine

from ..clock import SystemClock
from ..holdout import FRACTION_ENV, Holdout, holdout_from_env
from ..policy.check import (
    MAX_ID_LENGTH,
    MAX_REASON_LENGTH,
    CheckResult,
    ConfirmedContact,
    ContactEntry,
    ContactRecorded,
    ContactRejected,
    HoldNotFound,
    HoldNotReleasable,
    HoldReleased,
    PolicyCheckLog,
    ProposedAction,
    check,
)
from ..policy.records import (
    ConsentRecord,
    DebitAttemptRecord,
    EpisodeEventRecord,
    OptOutRecord,
    PreDebitNoticeRecord,
    RecordRejected,
    RecordStored,
)

SHADOW_DB_ENV = "RECURA_SHADOW_DB"
API_KEY_ENV = "RECURA_API_KEY"

_clock = SystemClock()   # the process edge: the one place real time is allowed in


@lru_cache(maxsize=4)
def _engine_for(url: str) -> Engine:
    """One engine per database URL, shared by shadow mode and the contract check."""
    return create_engine(url, future=True)


_check_log_lock = threading.Lock()


def _check_log_for(url: str) -> PolicyCheckLog:
    # One log per URL, and so one set of customer locks: two first requests racing an
    # empty cache would otherwise each build a log and take different locks.
    with _check_log_lock:
        return _new_check_log(url)


_check_log_for.cache_clear = lambda: _new_check_log.cache_clear()  # type: ignore[attr-defined]


@lru_cache(maxsize=4)
def _new_check_log(url: str) -> PolicyCheckLog:
    # Not through the shadow recorder: that builds an agent, with its priors and LLM
    # provider, and the contract check must answer without either.
    return PolicyCheckLog(_engine_for(url))


def require_api_key(authorization: str = Header(default="")) -> None:
    """Bearer-token check for anything that reads recorded data. Fails closed."""
    expected = os.getenv(API_KEY_ENV)
    if not expected:
        raise HTTPException(status_code=503, detail=f"{API_KEY_ENV} not configured")
    supplied = authorization.removeprefix("Bearer ").strip()
    if not hmac.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8")):
        raise HTTPException(status_code=401, detail="invalid API key")


def check_log() -> PolicyCheckLog | None:
    url = os.getenv(SHADOW_DB_ENV)
    return _check_log_for(url) if url else None


def require_check_log() -> PolicyCheckLog:
    log = check_log()
    if log is None:
        raise HTTPException(status_code=503,
                            detail=f"no contact record is kept: set {SHADOW_DB_ENV}")
    return log


def configured_holdout() -> Holdout | None:
    """The sender's measurement holdout (src/holdout.py), or None when it is off. It needs
    the record, which is where each customer's arm is written for `recura lift`."""
    holdout = holdout_from_env()
    if holdout is None:
        return None
    url = (os.getenv(SHADOW_DB_ENV) or "").strip()
    if not url or url in ("sqlite://", "sqlite:///:memory:"):
        raise ValueError(f"{FRACTION_ENV} needs {SHADOW_DB_ENV} set to a lasting database: "
                         "a holdout whose arms are not kept cannot be measured")
    return holdout


CheckLogDep = Annotated[PolicyCheckLog, Depends(require_check_log)]

router = APIRouter(dependencies=[Depends(require_api_key)])


@router.post("/policy/check", response_model=CheckResult)
def policy_check(proposal: ProposedAction) -> CheckResult:
    """May this action be taken? Answered by policy.yaml, never by a model.

    Recorded in the same database as shadow mode when RECURA_SHADOW_DB is set; the reply
    says whether it was (`logged`), and counts contacts from that record as well as from
    what the caller reports. With a measurement holdout configured, a held-out customer's
    allowed recovery action is answered "held out" (rule recura.holdout). Nothing is
    executed.
    """
    return check(proposal, _clock.now, check_log(), holdout=configured_holdout())


@router.post("/policy/contacts", response_model=ContactRecorded)
def policy_contact(contact: ConfirmedContact, log: CheckLogDep) -> ContactRecorded:
    """Record a contact the caller has made, so later checks count it."""
    try:
        return log.confirm(contact, _clock.now)
    except ContactRejected as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


class ReleaseRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str | None = Field(default=None, max_length=MAX_REASON_LENGTH)


@router.post("/policy/holds/{check_id}/release", response_model=HoldReleased)
def policy_hold_release(
    check_id: Annotated[str, Path(min_length=1, max_length=MAX_ID_LENGTH)],
    log: CheckLogDep,
    body: ReleaseRequest | None = None,
) -> HoldReleased:
    """Give back the slot an allowed contact check holds, because it will not be sent."""
    try:
        return log.release(check_id, _clock.now, body.reason if body else None)
    except HoldNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except HoldNotReleasable as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.get("/policy/customers/{customer_id}/contacts", response_model=list[ContactEntry])
def customer_contacts(
    customer_id: Annotated[str, Path(min_length=1, max_length=MAX_ID_LENGTH)],
    log: CheckLogDep,
) -> list[ContactEntry]:
    """Every recorded contact for one customer, each judged against the contract."""
    return log.contacts(customer_id)


# -- operator records: the facts a verdict rests on (src/policy/records.py) ----------

def _write_record(write, record) -> RecordStored:
    try:
        return write(record, _clock.now())
    except RecordRejected as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/records/consent", response_model=RecordStored)
def record_consent(record: ConsentRecord, log: CheckLogDep) -> RecordStored:
    """A consent given or withdrawn on one channel. A withdrawal is a new row."""
    return _write_record(log.records.consent, record)


@router.post("/records/opt-out", response_model=RecordStored)
def record_opt_out(record: OptOutRecord, log: CheckLogDep) -> RecordStored:
    """The customer asked not to be contacted."""
    return _write_record(log.records.opt_out, record)


@router.post("/records/debit-attempts", response_model=RecordStored)
def record_debit_attempt(record: DebitAttemptRecord, log: CheckLogDep) -> RecordStored:
    """A debit attempt made, with its mandate and sequence number when it is a mandate."""
    return _write_record(log.records.debit_attempt, record)


@router.post("/records/pre-debit-notices", response_model=RecordStored)
def record_pre_debit_notice(record: PreDebitNoticeRecord, log: CheckLogDep) -> RecordStored:
    """A pre-debit notice sent to the customer for a mandate."""
    return _write_record(log.records.pre_debit_notice, record)


@router.post("/records/episode-events", response_model=RecordStored)
def record_episode_event(record: EpisodeEventRecord, log: CheckLogDep) -> RecordStored:
    """A payment, dispute, late authorisation or promise to pay on one episode."""
    return _write_record(log.records.episode_event, record)


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    # Open the record and install its append-only triggers before the first request, so a
    # bad database URL or a missing privilege stops start-up instead of failing a check.
    # A bad holdout setting stops it too.
    check_log()
    configured_holdout()
    yield


gate_app = FastAPI(title="Recura contract check", version="0.1.0", lifespan=_lifespan,
                   description="Checks a proposed retry or contact against the contract. "
                               "Never sends a message or moves money. v0.x interfaces are "
                               "unstable until 1.0.")


@gate_app.get("/health")
def gate_health() -> dict:
    return {"status": "ok", "service": "recura-gate",
            "records_kept": bool(os.getenv(SHADOW_DB_ENV)),
            "api_key_configured": bool(os.getenv(API_KEY_ENV))}


gate_app.include_router(router)
