"""Transactional audit chain for post-migration ORM events.

Legacy rows are counted, but not retroactively authenticated; external anchoring is
a separate procedure. SHA-256 provides tamper evidence, not signatures or WORM.
"""
import hashlib
import json
import re

from sqlalchemy import event, func, select, update

from .models import AuditLog, AuditChainEntry, AuditChainState

SCHEMA = "creditdss-audit-chain-v1"
GENESIS = hashlib.sha256(SCHEMA.encode("ascii")).hexdigest()
AUDIT = AuditLog.__table__
ENTRY = AuditChainEntry.__table__
STATE = AuditChainState.__table__


def record_hash(previous, row):
    body = {key: row[key] for key in ("id", "user_id", "user_login", "action", "entity", "entity_id", "changes")}
    body["created_at"] = row["created_at"].isoformat(timespec="microseconds")
    canonical = json.dumps(body, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(bytes.fromhex(previous) + hashlib.sha256(canonical.encode("utf-8")).digest()).hexdigest()


@event.listens_for(AuditLog, "before_insert")
def _lock_head(mapper, connection, target):
    # This no-op UPDATE locks the singleton before the audit id is allocated.
    # PostgreSQL waits on the row; SQLite serializes writers. State and audit
    # changes roll back with the business transaction, including failed flushes.
    result = connection.execute(update(STATE).where(STATE.c.id == 1).values(last_hash=STATE.c.last_hash))
    if result.rowcount != 1:
        raise RuntimeError("Audit chain state missing")


@event.listens_for(AuditLog, "after_insert")
def _append(mapper, connection, target):
    state = connection.execute(select(STATE).where(STATE.c.id == 1)).mappings().one()
    row = connection.execute(select(AUDIT).where(AUDIT.c.id == target.id)).mappings().one()
    if row["id"] <= state["last_audit_id"]:
        raise RuntimeError("Non-monotonic audit chain append")
    digest = record_hash(state["last_hash"], row)
    connection.execute(ENTRY.insert().values(audit_id=row["id"], prev_hash=state["last_hash"], record_hash=digest))
    connection.execute(update(STATE).where(STATE.c.id == 1).values(
        last_audit_id=row["id"], last_hash=digest, entry_count=state["entry_count"] + 1))


def verify(connection, *, anchor_count=None, anchor_sha256=None):
    if (anchor_count is None) != (anchor_sha256 is None):
        raise ValueError("Both anchor count and hash are required")
    if anchor_count is not None and (type(anchor_count) is not int or anchor_count < 0
                                     or not re.fullmatch(r"[a-f0-9]{64}", anchor_sha256)):
        raise ValueError("Invalid external anchor")
    anchored_head = GENESIS if anchor_count == 0 else None
    # One SELECT means a coherent DB snapshot even under READ COMMITTED:
    # singleton, audit rows and chain links are read from the same statement.
    statement = select(
        STATE.c.legacy_max_id, STATE.c.legacy_count, STATE.c.last_audit_id,
        STATE.c.last_hash, STATE.c.entry_count,
        select(func.count()).select_from(ENTRY).scalar_subquery().label("stored_entry_count"),
        *AUDIT.c, ENTRY.c.prev_hash, ENTRY.c.record_hash,
    ).select_from(STATE.outerjoin(AUDIT, STATE.c.id == 1)
                  .outerjoin(ENTRY, ENTRY.c.audit_id == AUDIT.c.id)
                  ).where(STATE.c.id == 1).order_by(AUDIT.c.id)
    previous = GENESIS
    legacy_count = chained = 0
    last_id = None
    state = None
    errors = 0
    for row in connection.execute(statement).mappings():
        state = row
        aid = row["id"]
        if aid is None:
            continue
        if aid <= row["legacy_max_id"]:
            legacy_count += 1
            if row["record_hash"] is not None:
                errors += 1
            continue
        chained += 1
        last_id = aid
        try:
            expected = record_hash(previous, row)
        except (ValueError, TypeError, AttributeError):
            errors += 1
            continue
        if row["prev_hash"] != previous or row["record_hash"] != expected:
            errors += 1
        previous = expected
        if chained == anchor_count:
            anchored_head = expected
    # A missing state, missing tail, omitted chain entry, or changed legacy count
    # fails verification; no payload, identifier, or PII is printed.
    if state is None:
        return {"schema": SCHEMA, "valid": False, "reason": "missing_state"}
    if (legacy_count != state["legacy_count"] or chained != state["entry_count"]
            or chained != state["stored_entry_count"]
            or (last_id if last_id is not None else state["legacy_max_id"]) != state["last_audit_id"]
            or previous != state["last_hash"]):
        errors += 1
    if anchor_count is not None and anchored_head != anchor_sha256:
        errors += 1
    return {"schema": SCHEMA, "valid": errors == 0, "legacy_count": legacy_count,
            "legacy_verified": False, "chained_count": chained, "head_sha256": previous,
            "errors": errors}
