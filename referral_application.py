"""Apply each verified award once to the inviter's sole active key."""
import asyncio
import logging
import sqlite3
import time
from contextlib import closing
from pathlib import Path

from referral_accrual import valid_sql, credited_units, table_exists
from referral_redemption import Redemption, award_request_id, eligible_keys, enabled, available, process, owner_pending, retry_authorized
from auto_renewal import open_payment

LOG=logging.getLogger(__name__)


def candidates(path,now):
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True)) as db:
        db.execute("BEGIN")
        if not enabled(db) or not table_exists(db,"referral_purchase_awards"):
            return []
        units=credited_units(db)
        has_links=table_exists(db,"referral_redemption_links")
        if has_links and table_exists(db,"referral_redemption_resolutions"):
            linked=""" AND NOT EXISTS(SELECT 1 FROM referral_redemption_links l
                WHERE l.payment_id=a.payment_id AND NOT EXISTS(
                    SELECT 1 FROM referral_redemption_resolutions rr WHERE rr.request_id=l.request_id
                    AND rr.payment_id=l.payment_id AND rr.outcome='retry_authorized'))"""
        elif has_links:
            linked=" AND NOT EXISTS(SELECT 1 FROM referral_redemption_links l WHERE l.payment_id=a.payment_id)"
        else:
            linked=""
        # VALID is parameterized by owner. Enumerate owners first, then recheck eligibility.
        result=[]
        for (owner,) in db.execute("SELECT DISTINCT recipient_id FROM referral_purchase_awards ORDER BY recipient_id").fetchall():
            if open_payment(db,owner):
                continue
            if owner_pending(db,owner):
                continue
            keys=eligible_keys(db,owner,now)
            if not keys:
                continue
            row=db.execute(f"SELECT a.payment_id,{units} "+valid_sql(db)+linked+
                " ORDER BY a.created_at,a.payment_id LIMIT 1",(owner,)).fetchone()
            if not row:
                continue
            pid,amount=row
            if type(amount) is not int or amount<=0 or amount%100 or amount>available(db,owner):
                continue
            sid,end=keys[0]
            link=db.execute("SELECT request_id FROM referral_redemption_links WHERE payment_id=?",(pid,)).fetchone() if has_links else None
            previous=link[0] if link else None
            if previous is not None and not retry_authorized(db,pid,previous):
                continue
            result.append(Redemption(award_request_id(pid,previous),owner,sid,end,amount//100,pid,previous))
        return result


async def cycle(path,api_factory,*,clock=None):
    from referral_redemption_review import pending_ids
    now=clock or (lambda:time.time_ns()//1000000)
    count=len(await asyncio.to_thread(pending_ids,path))
    if count:
        LOG.warning("Referral extensions awaiting operator reconciliation: %d",count)
    for item in await asyncio.to_thread(candidates,path,now()):
        try:
            await asyncio.to_thread(process,path,item,api_factory,clock=now)
        except Exception as exc:
            LOG.warning("Referral extension deferred or requires review: %s",type(exc).__name__)


async def application_worker(path,*,interval=15,api_factory=None):
    if api_factory is None:
        from xui_client import XUIClient
        api_factory=XUIClient
    while True:
        try:
            await cycle(path,api_factory)
        except Exception as exc:
            LOG.error("Referral application worker unavailable: %s",type(exc).__name__)
        await asyncio.sleep(interval)
