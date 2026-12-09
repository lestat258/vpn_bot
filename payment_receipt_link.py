"""Attach an independently checked, already existing fiscal receipt. No fiscal writes."""
import asyncio
import logging
import re
from payment_admin_check import order_snapshot,provider_read,provider_state,fiscal_read
from payment_mode import require_live_fiscal
from payment_receipt_resend import read_settings
from refund_fulfillment import money,eligible_row
from tax_fulfillment import transaction,public_receipt_url

LOG=logging.getLogger(__name__)


def candidate(snapshot):
    if not snapshot:
        raise ValueError("Order outside scope")
    p,j,receipts=snapshot
    if (p["status"]!="paid" or p["tariff_id"]<=0 or money(p["amount_rub"])<=0
            or j.get("payment_state")!="verified" or j.get("vpn_state")!="done"
            or j.get("tax_state")!="needs_review" or j.get("refund_state")!="none"
            or j.get("is_legacy",0)!=0 or j.get("receipt_uuid") or j.get("receipt_url") or receipts):
        raise ValueError("Order not eligible")
    return p,j


def persist(path,snapshot,uid,inn,url,description):
    p,j=candidate(snapshot)
    with transaction(path) as db:
        current=eligible_row(db,p["payment_id"])
        processing=db.execute("SELECT * FROM payment_processing WHERE payment_id=?",(p["payment_id"],)).fetchone()
        if not current or not processing or dict(current)!=p or dict(processing)!=j:
            raise ValueError("Order changed")
        setting=db.execute("SELECT value FROM settings WHERE key='tax_inn'").fetchone()
        if not setting or setting[0]!=inn:
            raise ValueError("Tax identity changed")
        if db.execute("SELECT 1 FROM tax_receipts WHERE payment_id=? OR receipt_uuid=?",(p["payment_id"],uid)).fetchone():
            raise ValueError("Duplicate receipt")
        if db.execute("SELECT 1 FROM payment_processing WHERE receipt_uuid=?",(uid,)).fetchone():
            raise ValueError("Duplicate receipt")
        db.execute("""CREATE TABLE IF NOT EXISTS manual_receipt_links(
            payment_id TEXT PRIMARY KEY, receipt_uuid TEXT UNIQUE NOT NULL,
            linked_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
        db.execute("INSERT INTO manual_receipt_links(payment_id,receipt_uuid) VALUES (?,?)",(p["payment_id"],uid))
        db.execute("""INSERT INTO tax_receipts(payment_id,receipt_uuid,receipt_url,amount,description,user_id)
            VALUES(?,?,?,?,?,?)""",(p["payment_id"],uid,url,str(money(p["amount_rub"])),description,p["telegram_id"]))
        cur=db.execute("""UPDATE payment_processing SET tax_state='done',receipt_uuid=?,receipt_url=?,updated_at=CURRENT_TIMESTAMP
            WHERE payment_id=? AND tax_state='needs_review'""",(uid,url,p["payment_id"]))
        if cur.rowcount!=1:
            raise ValueError("Order changed")


async def link_order(path,order_id,uid,description,*,provider=None,fiscal=None):
    result={"order_id":order_id,"kind":"link","lines":[],"ok":False}
    try:
        require_live_fiscal()
        if not isinstance(uid,str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}",uid):
            raise ValueError("Invalid receipt ID")
        if not isinstance(description,str) or not 1<=len(description.strip())<=255:
            raise ValueError("Invalid receipt description")
        snap=await asyncio.to_thread(order_snapshot,path,order_id)
        p,j=candidate(snap)
        inn=(await asyncio.to_thread(read_settings,path,("tax_inn",)))["tax_inn"]
        url=public_receipt_url(inn,uid)
        data=await asyncio.wait_for((provider or provider_read)(path,p["payment_id"]),20)
        state,refunded=provider_state(p,data)
        if state!="succeeded" or refunded!=0 or data.get("test") is not False:
            raise ValueError("Payment unverified")
        if await asyncio.wait_for((fiscal or fiscal_read)(path,uid,money(p["amount_rub"])),100)!="active":
            raise ValueError("Receipt unverified")
        await asyncio.to_thread(persist,path,snap,uid,inn,url,description.strip())
    except Exception as exc:
        LOG.warning("Manual receipt link rejected: %s",type(exc).__name__)
        result["summary"]="Привязка не выполнена: заказ, чек или отсутствие дубля не подтверждены."
        return result
    result.update(ok=True,summary="Существующий чек привязан. Отправьте его покупателю отдельной кнопкой.")
    return result
