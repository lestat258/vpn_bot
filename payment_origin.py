"""Explicit payment provenance. No deployment-specific dates or numeric IDs."""
from contextlib import closing
import sqlite3


def columns(db,table):
    return {r[1] for r in db.execute("PRAGMA table_info("+table+")")}


def registered_sql(db,alias="p"):
    clauses=[]
    if columns(db,"balance_deposit_orders"):
        clauses.append(f"({alias}.tariff_id=0 AND EXISTS(SELECT 1 FROM balance_deposit_orders d WHERE d.payment_id={alias}.payment_id))")
    if columns(db,"promo_reservations"):
        clauses.append(f"({alias}.tariff_id>0 AND EXISTS(SELECT 1 FROM promo_reservations r WHERE r.payment_id={alias}.payment_id))")
    if columns(db,"marketing_claims"):
        clauses.append(f"({alias}.tariff_id>0 AND EXISTS(SELECT 1 FROM marketing_claims m WHERE m.payment_id={alias}.payment_id))")
    return "("+" OR ".join(clauses)+")" if clauses else "0"


def native_sql(db,alias="p"):
    """Old schema permits only explicitly registered deposit/promo orders."""
    registered=registered_sql(db,alias)
    origin=(f"({alias}.origin='native' AND ({alias}.tariff_id>0 OR {registered}))"
            if "origin" in columns(db,"payments") else registered)
    legacy=(f" AND NOT EXISTS(SELECT 1 FROM payment_processing legacy WHERE legacy.payment_id={alias}.payment_id AND legacy.is_legacy<>0)"
            if "is_legacy" in columns(db,"payment_processing") else "")
    return f"({alias}.amount_rub>0 AND {origin}{legacy})"


def historical(db,payment_id):
    """Defense in depth for lower-level operations on initialized databases."""
    if "origin" not in columns(db,"payments"):
        return False
    row=db.execute("SELECT origin FROM payments WHERE payment_id=?",(payment_id,)).fetchone()
    return bool(row and row[0]!="native")


def ensure_schema(db):
    """Caller owns a write transaction. Never guess old direct-payment origin.

    Before this upgrade old unregistered orders are quarantined as historical,
    and open/unconfirmed operations prevent migration. Explicitly registered
    deposits/promos remain native, unless already marked legacy. Future inserts
    default to native; importers MUST insert origin='historical' explicitly.
    """
    if "origin" in columns(db,"payments"):
        return
    registered=registered_sql(db)
    if db.execute("SELECT 1 FROM payments p WHERE p.status='pending' AND p.amount_rub>0 AND NOT "+registered+" LIMIT 1").fetchone():
        raise RuntimeError("Unclassified pending payments: reconcile before provenance upgrade")
    if columns(db,"payment_processing") and db.execute("""
        SELECT 1 FROM payment_processing j JOIN payments p USING(payment_id)
        WHERE NOT """+registered+""" AND
        (j.vpn_state IN ('processing','needs_review') OR j.tax_state IN ('queued','processing','needs_review')
         OR j.refund_state IN ('full_queued','full_processing')) LIMIT 1""").fetchone():
        raise RuntimeError("Unclassified active payment operations: reconcile before provenance upgrade")
    db.execute("ALTER TABLE payments ADD COLUMN origin TEXT NOT NULL DEFAULT 'native' CHECK(origin IN ('native','historical'))")
    legacy=(" OR EXISTS(SELECT 1 FROM payment_processing j WHERE j.payment_id=p.payment_id AND j.is_legacy<>0)"
            if "is_legacy" in columns(db,"payment_processing") else "")
    db.execute("UPDATE payments AS p SET origin='historical' WHERE NOT "+registered+legacy)
