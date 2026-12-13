"""Offline V45.1 inventory audit; never grants permission to restore clients.

Use a separately created, verified SQLite backup file, never a live database.
No network, mutation, credential export, or migration of payment records.
A locally consistent record still needs independent reconciliation and proof
of panel state before it can become a restorable entitlement.
"""
from collections import Counter
from contextlib import closing
from dataclasses import dataclass
import math
from pathlib import Path
import sqlite3

from subscription_expiry_evidence import reference


class SnapshotError(ValueError):
    pass


_REQUIRED = {
    "subscriptions": {"id", "telegram_id", "tariff_id", "server_id",
                      "xui_email", "xui_client_uid", "xui_subid", "sub_url",
                      "end_date", "is_active", "managed_by_vpn4us",
                      "traffic_used_gb"},
    "users": {"telegram_id", "is_blocked"},
    "servers": {"id", "is_active"},
    "tariffs": {"id", "traffic_gb", "ip_limit"},
    "subscription_inbound_memberships": {"subscription_id", "server_id", "inbound_id"},
    "vpn4us_issue_journal": {"subscription_id", "telegram_id", "server_id",
                            "email", "client_uuid", "subid", "state"},
    "payment_processing": {"subscription_id", "refund_state", "payment_state",
                           "vpn_state", "tax_state"},
}


@dataclass(frozen=True)
class InventoryItem:
    subscription_id: int
    status: str
    server_id: int | None
    inbound_ids: tuple[int, ...]
    expiry_ms: int | None
    issues: tuple[str, ...]


@dataclass(frozen=True)
class Inventory:
    items: tuple[InventoryItem, ...]
    counts: tuple[tuple[str, int], ...]
    mode: str = "OFFLINE_AUDIT"


def _int(value, minimum=1):
    return type(value) is int and value >= minimum


def _number(value):
    return type(value) in (float, int) and math.isfinite(value) and value >= 0


def _tables(db):
    return {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def _has(db, table, sid, condition="1"):
    # Table/condition only come from the fixed internal rules below.
    return db.execute(f"SELECT 1 FROM {table} WHERE subscription_id=? AND ({condition}) LIMIT 1", (sid,)).fetchone() is not None


def _check(db):
    for table, expected in _REQUIRED.items():
        actual = {r[1] for r in db.execute(f"PRAGMA table_info({table})")}
        if not expected <= actual:
            raise SnapshotError(f"Unsupported snapshot schema: {table}")
    if [r[0] for r in db.execute("PRAGMA quick_check")] != ["ok"]:
        raise SnapshotError("Snapshot integrity check failed")


def _audit(db, now_ms):
    _check(db)
    tables = _tables(db)
    users = dict(db.execute("SELECT telegram_id, is_blocked FROM users"))
    servers = dict(db.execute("SELECT id, is_active FROM servers"))
    tariffs = {r[0]: tuple(r[1:]) for r in db.execute("SELECT id,traffic_gb,ip_limit FROM tariffs")}
    subs = db.execute("""SELECT id,telegram_id,tariff_id,server_id,xui_email,
        xui_client_uid,xui_subid,sub_url,end_date,is_active,managed_by_vpn4us,
        traffic_used_gb FROM subscriptions ORDER BY id""").fetchall()
    # Collision detection is deliberately across all rows, even unmanaged and
    # archived ones. Do not silently adopt legacy keys or expose identifiers.
    identity_counts = [Counter(r[i].casefold() for r in subs
                               if isinstance(r[i], str) and r[i])
                       for i in (4, 5, 6, 7)]
    items = []
    for sid, owner, tariff, server, email, uid, subid, link, end, active, managed, used in subs:
        issues = set()
        if not _int(sid) or not _int(owner):
            issues.add("INVALID_LOCAL_ID")
        if users.get(owner) != 0:
            issues.add("OWNER_BLOCKED_OR_MISSING")
        if not _int(server) or server not in servers:
            issues.add("SERVER_UNMAPPED")
        elif servers[server] != 1:
            issues.add("SERVER_INACTIVE")
        if managed != 1:
            issues.add("UNMANAGED")
        if active not in (0, 1):
            issues.add("INVALID_ACTIVE_FLAG")
        identity = (email, uid, subid, link)
        if not all(isinstance(v, str) and v.strip() for v in identity):
            issues.add("IDENTITY_INCOMPLETE")
        if any(isinstance(v, str) and identity_counts[i][v.casefold()] > 1
               for i, v in enumerate(identity)):
            issues.add("IDENTITY_COLLISION")
        journals = db.execute("""SELECT telegram_id,server_id,email,client_uuid,subid,state
            FROM vpn4us_issue_journal WHERE subscription_id=?""", (sid,)).fetchall()
        if [tuple(r) for r in journals] != [(owner, server, email, uid, subid, "verified")]:
            issues.add("ISSUANCE_UNVERIFIED")
        placements = db.execute("""SELECT server_id,inbound_id
            FROM subscription_inbound_memberships WHERE subscription_id=? ORDER BY server_id,inbound_id""",
            (sid,)).fetchall()
        ids = tuple(r[1] for r in placements if r[0] == server and _int(r[1]))
        if not ids or len(ids) != len(placements) or len(set(ids)) != len(ids):
            issues.add("MEMBERSHIP_UNVERIFIED")
        try:
            expiry = reference(db, sid, end)
            if not _int(expiry, 0):
                raise ValueError("Unverified expiry")
        except (ValueError, TypeError, OverflowError):
            expiry = None
            issues.add("EXPIRY_UNVERIFIED")
        terms = tariffs.get(tariff)
        if "manual_subscription_terms" in tables:
            individual = db.execute("""SELECT traffic_gb,ip_limit FROM manual_subscription_terms
                WHERE subscription_id=?""", (sid,)).fetchall()
            if len(individual) == 1:
                terms = tuple(individual[0])
            elif individual:
                issues.add("TERMS_UNVERIFIED")
        if not terms or not _number(terms[0]) or not _int(terms[1], 0):
            issues.add("TERMS_UNVERIFIED")
        if not _number(used):
            issues.add("TRAFFIC_UNVERIFIED")
        elif terms and _number(terms[0]) and terms[0] > 0:
            # Even zero local usage is not proof of remaining finite quota.
            issues.add("FINITE_QUOTA_RECONCILIATION_REQUIRED")
        archived = None
        if "expired_key_archives" in tables:
            row = db.execute("SELECT state FROM expired_key_archives WHERE subscription_id=?", (sid,)).fetchone()
            archived = row[0] if row else None
            if archived not in (None, "archived", "restored"):
                issues.add("ARCHIVE_OPERATION_UNRESOLVED")
        if "admin_key_removals" in tables and _has(db, "admin_key_removals", sid):
            issues.add("REMOVAL_RECORDED")
        if _has(db, "payment_processing", sid, "refund_state IS NULL OR refund_state <> 'none'"):
            issues.add("REFUND_RECONCILIATION_REQUIRED")
        # Financial state is never inferred from row existence or copied
        # through this audit. Preserve all journals in a future full import.
        if _has(db, "payment_processing", sid, "vpn_state IS NULL OR vpn_state <> 'done'"):
            issues.add("PAYMENT_RECONCILIATION_REQUIRED")
        for table, condition in (
            ("refunded_subscription_access", "state <> 'eligible' OR state IS NULL"),
            ("auto_renewal_operations", "state <> 'done' OR state IS NULL"),
            ("manual_renewal_attempts", "state <> 'registered' OR state IS NULL"),
            ("referral_redemptions", "state <> 'done' OR state IS NULL"),
        ):
            if table in tables and _has(db, table, sid, condition):
                issues.add("OPERATION_RECONCILIATION_REQUIRED")
        # Audit statuses never authorize provisioning. Keep explicit
        # non-active classes even if historical records also need review.
        if "UNMANAGED" in issues:
            status = "UNMANAGED"
        elif "REMOVAL_RECORDED" in issues:
            status = "REMOVED_OR_REVIEW"
        elif archived == "archived":
            status = "ARCHIVED"
        elif active == 0:
            status = "INACTIVE"
        elif expiry is not None and 0 < expiry <= now_ms:
            status = "EXPIRED"
        elif issues:
            status = "REVIEW"
        else:
            status = "LOCAL_CANDIDATE"
        items.append(InventoryItem(sid, status, server if _int(server) else None,
                                   ids, expiry, tuple(sorted(issues))))
    return Inventory(tuple(items), tuple(sorted(Counter(i.status for i in items).items())))


def audit_snapshot(path, *, now_ms):
    """Read an offline backup only, refusing SQLite sidecar journals.

    immutable=1 is safe only for a complete, stable snapshot; callers must
    ensure that no other process can modify the file during this audit.
    """
    if not _int(now_ms):
        raise SnapshotError("Explicit positive observation time required")
    p = Path(path).resolve(strict=True)
    if not p.is_file():
        raise SnapshotError("Expected standalone SQLite snapshot")
    if any(Path(str(p) + suffix).exists() for suffix in ("-wal", "-shm", "-journal")):
        raise SnapshotError("Snapshot has SQLite sidecars; create a consistent backup")
    try:
        with closing(sqlite3.connect(p.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
            db.execute("PRAGMA query_only=ON")
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("BEGIN")
            return _audit(db, now_ms)
    except sqlite3.Error:
        # Never pass raw SQLite errors (or sensitive field values) to reports.
        raise SnapshotError("Snapshot schema or data could not be read") from None
