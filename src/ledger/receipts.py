"""Tamper-evident receipts: prove later that the record was not changed, without trusting
whoever runs the database.

Triggers stop UPDATE and DELETE through the application. They do not stop a database
administrator who drops a trigger, edits a row and puts the trigger back. A receipt
does: every row the contract check writes (each check, hold, contact, release and
operator record) gets a receipt in the same transaction, chained per customer:

    row_hash   = sha256(canonical JSON of the row as stored)
    chain_hash = sha256(prev chain_hash || row_hash)        prev = 32 zero bytes at seq 1

A chain is keyed by a hash of the customer id, and receipts hold hashes only, so a chain
head can be published without revealing anything.

From time to time (`recura receipts sign`) the operator signs the current chain heads
with an Ed25519 key it holds. The signed root is a hash over every head; publish it
anywhere outside the operator's control (a public commit, a timestamping service, an
email to the counterparty) and every row covered by it is pinned. Nothing is published
by Recura: anchoring is the operator's choice.

`recura verify` recomputes everything offline: each row's hash, each chain's links, that
every row has a receipt and every receipt a row, and each signed root's heads and
signature. Any edited, dropped, inserted-without-receipt or reordered row fails, with
the table, the row and its place in the chain.

What it does not prove: that a fact recorded was true when it was recorded, or that
nothing was withheld before it reached the database. It proves the record has not changed
since; with a published root, since that root.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import (
    Column,
    Integer,
    MetaData,
    String,
    Table,
    Text,
    UniqueConstraint,
    func,
    select,
)
from sqlalchemy.engine import Connection, Engine

from .store import make_append_only

GENESIS = bytes(32)
metadata = MetaData()

receipts = Table(
    "receipts", metadata,
    Column("chain", String(64), nullable=False),          # sha256 of the customer id
    Column("seq", Integer, nullable=False),
    Column("source_table", String(64), nullable=False),
    Column("source_id", String(64), nullable=False),
    Column("row_hash", String(64), nullable=False),
    Column("chain_hash", String(64), nullable=False),
    Column("at", String(40), nullable=False),             # UTC
    UniqueConstraint("chain", "seq", name="receipts_one_per_place"),
    UniqueConstraint("source_table", "source_id", name="receipts_one_per_row"),
)

receipt_roots = Table(
    "receipt_roots", metadata,
    Column("root_hash", String(64), primary_key=True),
    Column("signed_at", String(40), nullable=False),      # UTC
    Column("heads", Text, nullable=False),                # {chain: [seq, chain_hash]}
    Column("public_key", String(64), nullable=False),     # Ed25519, hex
    Column("signature", String(128), nullable=False),     # over root_hash, hex
)


def chain_of(customer_id: str) -> str:
    return hashlib.sha256(f"recura-chain:{customer_id}".encode()).hexdigest()


def canonical(table: Table, row: dict[str, Any]) -> bytes:
    """The row as stored, every column, in one byte form."""
    return json.dumps({c.name: row.get(c.name) for c in table.columns}, sort_keys=True,
                      separators=(",", ":"), default=str).encode()


def row_hash(table: Table, row: dict[str, Any]) -> str:
    return hashlib.sha256(canonical(table, row)).hexdigest()


def link(prev: bytes, row_digest: str) -> str:
    return hashlib.sha256(prev + bytes.fromhex(row_digest)).hexdigest()


def root_of(heads: dict[str, tuple[int, str]]) -> str:
    lines = "\n".join(f"{chain}:{seq}:{h}" for chain, (seq, h) in sorted(heads.items()))
    return hashlib.sha256(f"recura-root-v1\n{lines}".encode()).hexdigest()


def install(engine: Engine) -> None:
    metadata.create_all(engine)
    for table in metadata.tables:
        make_append_only(engine, table)


def append(conn: Connection, table: Table, row: dict[str, Any], customer_id: str,
           now: datetime) -> str:
    """Add the receipt for a row just inserted on `conn`, in the same transaction.

    Callers hold the customer's turn, so the chain has one writer. The unique constraint
    on (chain, seq) is the backstop: a second writer fails rather than forking it.
    """
    chain = chain_of(customer_id)
    last = conn.execute(select(receipts.c.seq, receipts.c.chain_hash)
                        .where(receipts.c.chain == chain)
                        .order_by(receipts.c.seq.desc()).limit(1)).first()
    seq, prev = (last[0] + 1, bytes.fromhex(last[1])) if last else (1, GENESIS)
    digest = row_hash(table, row)
    chained = link(prev, digest)
    pk = source_id(table, row)
    conn.execute(receipts.insert().values(
        chain=chain, seq=seq, source_table=table.name, source_id=pk,
        row_hash=digest, chain_hash=chained, at=now.astimezone(UTC).isoformat()))
    return chained


def source_id(table: Table, row: dict[str, Any]) -> str:
    """Stable identifier for single and composite primary keys.

    A single key is stored as it is: the receipt sits in the same database as the row it
    names, and only signed roots leave it. A composite key is stored as the sha256 of its
    canonical JSON, so it always fits the 64-character column and carries no ids.
    """
    if len(table.primary_key.columns) == 1:
        return str(row[next(iter(table.primary_key.columns)).name])
    keys = {c.name: row[c.name] for c in table.primary_key.columns}
    encoded = json.dumps(keys, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


# --- signing --------------------------------------------------------------------------

def _ed25519():
    try:
        from cryptography.hazmat.primitives.asymmetric import ed25519
    except ImportError as exc:  # pragma: no cover - exercised only without the extra
        raise RuntimeError("signing receipts needs: pip install 'recura[receipts]'") from exc
    return ed25519


def keygen() -> tuple[str, str]:
    """(private seed hex, public key hex). Keep the first secret; publish the second."""
    from cryptography.hazmat.primitives import serialization

    key = _ed25519().Ed25519PrivateKey.generate()
    seed = key.private_bytes(serialization.Encoding.Raw, serialization.PrivateFormat.Raw,
                             serialization.NoEncryption())
    public = key.public_key().public_bytes(serialization.Encoding.Raw,
                                           serialization.PublicFormat.Raw)
    return seed.hex(), public.hex()


def heads(engine: Engine) -> dict[str, tuple[int, str]]:
    with engine.begin() as conn:
        top = (select(receipts.c.chain, func.max(receipts.c.seq).label("seq"))
               .group_by(receipts.c.chain).subquery())
        rows = conn.execute(select(receipts.c.chain, receipts.c.seq, receipts.c.chain_hash)
                            .join(top, (receipts.c.chain == top.c.chain)
                                  & (receipts.c.seq == top.c.seq))).all()
    return {chain: (seq, h) for chain, seq, h in rows}


def sign(engine: Engine, private_seed_hex: str, now: datetime) -> dict[str, Any]:
    """Sign every chain head as it stands. Returns the root to publish."""
    from cryptography.hazmat.primitives import serialization

    key = _ed25519().Ed25519PrivateKey.from_private_bytes(bytes.fromhex(private_seed_hex))
    public = key.public_key().public_bytes(serialization.Encoding.Raw,
                                           serialization.PublicFormat.Raw).hex()
    current = heads(engine)
    root = root_of(current)
    signature = key.sign(bytes.fromhex(root)).hex()
    with engine.begin() as conn:
        exists = conn.execute(select(receipt_roots.c.root_hash)
                              .where(receipt_roots.c.root_hash == root)).first()
        if exists is None:
            conn.execute(receipt_roots.insert().values(
                root_hash=root, signed_at=now.astimezone(UTC).isoformat(),
                heads=json.dumps({c: list(v) for c, v in sorted(current.items())}),
                public_key=public, signature=signature))
    return {"root_hash": root, "chains": len(current),
            "rows": sum(seq for seq, _ in current.values()), "public_key": public,
            "signature": signature}


# --- verification ---------------------------------------------------------------------

@dataclass
class Verification:
    rows: int = 0
    chains: int = 0
    roots: int = 0
    unsigned_rows: int = 0      # receipts after the latest root, pinned by nothing yet
    failures: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.failures


def verify(engine: Engine, tables: Iterable[Table], customer_of: Callable[[str, dict], str],
           trusted_public_key: str | None = None) -> Verification:
    """Recompute every receipt, chain and signed root from the database alone.

    `tables` are the insert-only tables that carry receipts; `customer_of(table, row)`
    names the customer a row belongs to. With `trusted_public_key`, a root signed by any
    other key is a failure, not merely a different signer.
    """
    out = Verification()
    by_name = {t.name: t for t in tables}
    with engine.begin() as conn:
        all_receipts = conn.execute(select(receipts).order_by(receipts.c.chain,
                                                              receipts.c.seq)).mappings().all()
        rows = {name: {source_id(t, dict(r)): dict(r)
                       for r in conn.execute(select(t)).mappings()}
                for name, t in by_name.items()}
        roots = conn.execute(select(receipt_roots)).mappings().all()

    seen: set[tuple[str, str]] = set()
    chains: dict[str, list[dict]] = {}
    for r in all_receipts:
        chains.setdefault(r["chain"], []).append(dict(r))
    out.chains = len(chains)

    for chain, entries in chains.items():
        prev = GENESIS
        for expected_seq, r in enumerate(entries, 1):
            where = f"chain {chain[:12]} seq {r['seq']} ({r['source_table']} {r['source_id']})"
            if r["seq"] != expected_seq:
                out.failures.append(f"{where}: expected seq {expected_seq}; a receipt is "
                                    "missing")
                expected_seq = r["seq"]
            table = by_name.get(r["source_table"])
            row = rows.get(r["source_table"], {}).get(r["source_id"])
            if table is None or row is None:
                out.failures.append(f"{where}: the row is gone")
            else:
                seen.add((r["source_table"], r["source_id"]))
                if row_hash(table, row) != r["row_hash"]:
                    out.failures.append(f"{where}: the row was changed after it was written")
                if chain_of(customer_of(table.name, row)) != chain:
                    out.failures.append(f"{where}: the row was moved to another customer")
            if link(prev, r["row_hash"]) != r["chain_hash"]:
                out.failures.append(f"{where}: the chain is broken here")
            prev = bytes.fromhex(r["chain_hash"])
            out.rows += 1

    for name, table_rows in rows.items():
        for row_id in table_rows:
            if (name, row_id) not in seen:
                out.failures.append(f"{name} {row_id}: a row with no receipt was inserted")

    latest_signed: dict[str, int] = {}
    by_place = {(r["chain"], r["seq"]): r["chain_hash"] for r in all_receipts}
    for root in roots:
        out.roots += 1
        signed_heads = {c: (int(s), h) for c, (s, h) in json.loads(root["heads"]).items()}
        label = f"root {root['root_hash'][:12]} signed {root['signed_at']}"
        if root_of(signed_heads) != root["root_hash"]:
            out.failures.append(f"{label}: its heads do not hash to it")
        if trusted_public_key and root["public_key"] != trusted_public_key:
            out.failures.append(f"{label}: signed by a key other than the trusted one")
        try:
            key = _ed25519().Ed25519PublicKey.from_public_bytes(
                bytes.fromhex(root["public_key"]))
            key.verify(bytes.fromhex(root["signature"]), bytes.fromhex(root["root_hash"]))
        except Exception:  # noqa: BLE001 - any failure to verify is the finding
            out.failures.append(f"{label}: the signature does not verify")
        for chain, (seq, h) in signed_heads.items():
            if by_place.get((chain, seq)) != h:
                out.failures.append(f"{label}: chain {chain[:12]} at seq {seq} no longer "
                                    "matches what was signed")
            latest_signed[chain] = max(latest_signed.get(chain, 0), seq)
    out.unsigned_rows = sum(len(e) - latest_signed.get(c, 0) for c, e in chains.items())
    return out
