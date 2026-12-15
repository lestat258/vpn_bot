"""Independent fiscal state machine for new, independently verified payments.
Never repeat an ambiguous external income registration. Historical not_started
rows are deliberately not eligible; reconcile those with FNS separately.
"""
from runtime_config import DB_PATH
from balance_ledger import deposit_exists, deposit_row, kopecks
import asyncio
import base64
import logging
import re
import sqlite3
import tempfile
import uuid
from datetime import datetime
from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path

LOG = logging.getLogger(__name__)


@contextmanager
def transaction(path):
    db = sqlite3.connect(path, timeout=15)
    db.row_factory = sqlite3.Row
    try:
        db.execute("BEGIN IMMEDIATE")
        yield db
        db.commit()
    except BaseException:
        db.rollback()
        raise
    finally:
        db.close()


def initial_tax_state(db):
    """Capture policy at first verified registration, not at worker execution."""
    from payment_mode import mode
    if mode() == 'test':
        return 'skipped'
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='settings'").fetchone():
        return "skipped"
    row=db.execute("SELECT value FROM settings WHERE key='tax_enabled'").fetchone()
    return "queued" if row and row[0]=="true" else "skipped"


def queue_verified(path, payment_id):
    """Only call following independent provider verification; never queue history."""
    from payment_origin import historical
    with transaction(path) as db:
        if historical(db,payment_id):
            return
        db.execute("""
            INSERT OR IGNORE INTO payment_processing
              (payment_id, payment_state, vpn_state, tax_state)
            SELECT payment_id, 'verified', 'not_started', ?
            FROM payments WHERE payment_id=? AND status='pending' AND amount_rub>0 AND tariff_id<>0
        """, (initial_tax_state(db), payment_id))


def claim(path, payment_id):
    from payment_origin import historical
    with transaction(path) as db:
        if historical(db,payment_id):
            return None
        row = db.execute("""
            SELECT p.telegram_id, p.amount_rub, p.status, p.tariff_id, j.vpn_state,
                   j.tax_state, j.receipt_uuid, j.payment_state,
                   j.refund_state, j.is_legacy
            FROM payments p JOIN payment_processing j USING(payment_id)
            WHERE p.payment_id=?
        """, (payment_id,)).fetchone()
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='fiscal_auth_retry'").fetchone():
            if db.execute("SELECT 1 FROM fiscal_auth_retry WHERE payment_id=? AND next_at>CURRENT_TIMESTAMP",(payment_id,)).fetchone():
                return None
        if (not row or row["status"] not in ("paid", "pending") or row["payment_state"] != "verified"
                or row["tax_state"] != "queued" or row["is_legacy"]
                or row["refund_state"] != "none" or row["amount_rub"] <= 0):
            return None
        settings = dict(db.execute("""
            SELECT key,value FROM settings WHERE key IN
              ('tax_enabled','tax_description_template','tax_deposit_policy')
        """))
        state = "processing"
        if row["receipt_uuid"] or db.execute(
            "SELECT 1 FROM tax_receipts WHERE payment_id=? LIMIT 1",
            (payment_id,)
        ).fetchone():
            state = "needs_review"
        elif settings.get("tax_enabled") != "true":
            state = "skipped"
        description=(settings.get("tax_description_template") or "Оплата VPN-подписки")[:255]
        if row["tariff_id"]==0 and state=="processing":
            description="Предоплата услуг VPN4US"
            try:
                if (settings.get("tax_deposit_policy")!="npd_prepayment"
                        or row["status"]!="paid" or row["vpn_state"]!="done"
                        or not deposit_exists(db,payment_id)):
                    raise ValueError("Deposit fiscal policy or order unavailable")
                deposit=deposit_row(db,payment_id)
                op=db.execute("SELECT * FROM balance_operations WHERE operation_id=?",
                              ("deposit:"+payment_id,)).fetchone()
                if (deposit["refunded_kopecks"] or not op
                        or op["telegram_id"]!=row["telegram_id"] or op["kind"]!="deposit"
                        or op["payment_id"]!=payment_id or op["actor_id"] is not None
                        or op["delta_kopecks"]!=kopecks(row["amount_rub"],positive=True)
                        or op["before_kopecks"]+op["delta_kopecks"]!=op["after_kopecks"]):
                    raise ValueError("Deposit fiscal identity mismatch")
            except (ValueError,TypeError,sqlite3.Error):
                state="needs_review"
        db.execute("""
            UPDATE payment_processing SET tax_state=?,
                updated_at=CURRENT_TIMESTAMP WHERE payment_id=?
        """, (state, payment_id))
        if state != "processing":
            return None
        return (int(row["telegram_id"]), Decimal(str(row["amount_rub"])),
                description)


def complete(path, payment_id, user_id, amount, description, receipt_uuid, url):
    with transaction(path) as db:
        cur = db.execute("""
            UPDATE payment_processing SET tax_state='done', receipt_uuid=?,
                receipt_url=?, updated_at=CURRENT_TIMESTAMP
            WHERE payment_id=? AND tax_state='processing'
        """, (receipt_uuid, url, payment_id))
        if cur.rowcount != 1:
            raise RuntimeError("Receipt claim lost")
        db.execute("""
            INSERT INTO tax_receipts
              (payment_id, receipt_uuid, receipt_url, amount, description, user_id)
            VALUES (?, ?, ?, ?, ?, ?)
        """, (payment_id, receipt_uuid, url, str(amount), description, user_id))
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='fiscal_auth_retry'").fetchone():
            db.execute("DELETE FROM fiscal_auth_retry WHERE payment_id=?",(payment_id,))


def review(path, payment_id, error_name):
    with transaction(path) as db:
        db.execute("""
            UPDATE payment_processing SET tax_state='needs_review',
                updated_at=CURRENT_TIMESTAMP
            WHERE payment_id=? AND tax_state='processing'
        """, (payment_id,))


def credentials(path):
    from cryptography.fernet import Fernet
    with sqlite3.connect(f"file:{Path(path).resolve()}?mode=ro", uri=True) as db:
        values = dict(db.execute("""
            SELECT key,value FROM settings WHERE key IN
              ('tax_inn','tax_password','encryption_key')
        """))
    inn = values["tax_inn"]
    if not (len(inn) == 12 and inn.isascii() and inn.isdigit()):
        raise ValueError("Invalid taxpayer identifier")
    cipher = Fernet(base64.urlsafe_b64decode(values["encryption_key"]))
    password = cipher.decrypt(base64.urlsafe_b64decode(values["tax_password"])).decode()
    return inn, password


def disable_income_retry(http):
    """nalogo 1.0.0 retries HTTP 401; never replay an income POST."""
    if not callable(getattr(http, "_handle_401_response", None)):
        raise RuntimeError("Unreviewed nalogo HTTP client")

    async def no_retry(*args, **kwargs):
        return None

    http._handle_401_response = no_retry


def validated_operation_time(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError("Missing verified capture timestamp")
    return value


def public_receipt_url(inn, receipt_uuid):
    """Public FNS print endpoint, verified against a real receipt."""
    if not isinstance(inn, str) or not re.fullmatch(r"[0-9]{12}", inn):
        raise ValueError("Invalid taxpayer identifier")
    if not isinstance(receipt_uuid, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", receipt_uuid):
        raise ValueError("Invalid receipt identifier")
    return f"https://lknpd.nalog.ru/api/v1/receipt/{inn}/{receipt_uuid}/print"


class BeforeIncomeUnavailable(RuntimeError):
    """Transport failure with evidence that the income POST was not sent."""


def retry_before_income(path,payment_id):
    """Return a proven unsent operation to the durable queue with backoff."""
    with transaction(path) as db:
        row=db.execute("""SELECT tax_state,refund_state,payment_state,is_legacy,receipt_uuid,receipt_url
            FROM payment_processing WHERE payment_id=?""",(payment_id,)).fetchone()
        if not row or row["tax_state"]!="processing":
            return False
        if (row["refund_state"]!="none" or row["payment_state"]!="verified"
                or row["is_legacy"] or row["receipt_uuid"] or row["receipt_url"]
                or db.execute("SELECT 1 FROM tax_receipts WHERE payment_id=?",(payment_id,)).fetchone()):
            db.execute("UPDATE payment_processing SET tax_state='needs_review',updated_at=CURRENT_TIMESTAMP WHERE payment_id=?",(payment_id,))
            return False
        db.execute("""CREATE TABLE IF NOT EXISTS fiscal_auth_retry(
            payment_id TEXT PRIMARY KEY, attempts INTEGER NOT NULL,
            next_at TEXT NOT NULL)""")
        previous=db.execute("SELECT attempts FROM fiscal_auth_retry WHERE payment_id=?",(payment_id,)).fetchone()
        attempts=min(1+(previous[0] if previous else 0),32)
        delay=min(60*2**min(attempts-1,4),900)
        db.execute("""INSERT INTO fiscal_auth_retry(payment_id,attempts,next_at)
            VALUES(?,?,datetime('now',?)) ON CONFLICT(payment_id) DO UPDATE SET
            attempts=excluded.attempts,next_at=excluded.next_at""",(payment_id,attempts,f"+{delay} seconds"))
        db.execute("UPDATE payment_processing SET tax_state='queued',updated_at=CURRENT_TIMESTAMP WHERE payment_id=?",(payment_id,))
        return True


async def authenticate_for_income(client, inn, password):
    """Retry only authentication, before an income request is constructed."""
    import httpx
    for attempt in range(2):
        stage="token"
        try:
            LOG.info("Fiscal stage=token attempt=%d",attempt+1)
            token=await asyncio.wait_for(client.create_new_access_token(inn,password),timeout=35)
            stage="authenticate"
            LOG.info("Fiscal stage=authenticate attempt=%d",attempt+1)
            await asyncio.wait_for(client.authenticate(token),timeout=35)
            return
        except (httpx.TimeoutException,httpx.NetworkError,TimeoutError) as exc:
            LOG.warning("Fiscal stage=%s error=%s attempt=%d",stage,type(exc).__name__,attempt+1)
            if attempt==1:
                raise BeforeIncomeUnavailable("Fiscal authentication unavailable") from None
            await asyncio.sleep(2)


async def issue(path, amount, description, operation_time):
    from payment_mode import require_live_fiscal
    require_live_fiscal()
    from nalogo import Client
    operation_time=validated_operation_time(operation_time)
    inn, password = await asyncio.to_thread(credentials, path)
    with tempfile.TemporaryDirectory(prefix="vpn4us-tax-") as tmp:
        client = Client(storage_path=str(Path(tmp) / "session.json"),
                        device_id=uuid.uuid4().hex, timeout=30.0)
        await authenticate_for_income(client,inn,password)
        income = client.income()
        disable_income_retry(income.http)
        income.http.timeout=90.0
        LOG.info("Fiscal stage=income started")
        import httpx
        try:
            result = await asyncio.wait_for(income.create(name=description, amount=amount, quantity=1,
                                     operation_time=operation_time),timeout=95)
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as exc:
            # nalogo 1.0.0 sends one POST /income; its 401 replay is disabled above.
            # HTTPX connection/pool errors occur before the request is sent.
            # Require the actual income request; unknown evidence remains ambiguous.
            try:
                request = exc.request
                unsent = request.method == "POST" and request.url.path.endswith("/income")
            except (AttributeError, RuntimeError):
                unsent = False
            if unsent:
                LOG.warning("Fiscal stage=income connection unavailable; request not sent: %s", type(exc).__name__)
                raise BeforeIncomeUnavailable("Fiscal income connection unavailable") from None
            LOG.warning("Fiscal stage=income error=%s",type(exc).__name__)
            raise
        except Exception as exc:
            LOG.warning("Fiscal stage=income error=%s",type(exc).__name__)
            raise
        LOG.info("Fiscal stage=income response received")
        receipt_uuid = result.get("approvedReceiptUuid")
        if not isinstance(receipt_uuid, str) or not receipt_uuid:
            raise RuntimeError("Missing receipt UUID")
        # The result is committed locally before any Telegram notification.
        url = public_receipt_url(inn, receipt_uuid)
        return receipt_uuid, url


def auto_receipt_enabled(path):
    """Safe default: continue sending unless explicitly disabled."""
    with sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro", uri=True) as db:
        row = db.execute("SELECT value FROM settings WHERE key='auto_receipt_delivery'").fetchone()
    return not (row and row[0] == "off")


def receipt_text(path,url):
    from html import escape
    from customer_texts import render, Fragment
    return render(path,"text_receipt",
                  receipt_link=Fragment('<a href="'+escape(url,quote=True)+'">Открыть чек</a>'))


async def notify(user_id, url):
    from payment_fulfillment import _telegram_notify
    await _telegram_notify(user_id,receipt_text(DB_PATH,url),None,include_guide=False)


async def process_tax_receipt(payment_id, *, db_path=DB_PATH,
                              issuer=None, notifier=None, operation_time=None):
    claimed = await asyncio.to_thread(claim, db_path, payment_id)
    if claimed is None:
        return False
    user_id, amount, description = claimed
    try:
        call = (issuer(db_path, amount, description) if issuer else
                issue(db_path, amount, description, operation_time))
        receipt_uuid, url = await asyncio.wait_for(call, timeout=260 if issuer is None else 60)
        await asyncio.to_thread(complete, db_path, payment_id, user_id,
                                amount, description, receipt_uuid, url)
    except BeforeIncomeUnavailable as exc:
        # Only the built-in adapter may prove no income POST was attempted.
        try:
            if issuer is None and await asyncio.to_thread(retry_before_income,db_path,payment_id):
                LOG.warning("Fiscal connection deferred; safe queue retry scheduled")
                return False
            await asyncio.to_thread(review,db_path,payment_id,type(exc).__name__)
        except Exception:
            LOG.error("Unable to persist fiscal retry state")
        return False
    except (Exception, asyncio.CancelledError) as exc:
        try:
            await asyncio.to_thread(review, db_path, payment_id, type(exc).__name__)
        except Exception:
            LOG.error("Unable to persist fiscal review state")
        LOG.error("Fiscal outcome requires reconciliation: %s", type(exc).__name__)
        if isinstance(exc, asyncio.CancelledError):
            raise
        return False
    try:
        if await asyncio.to_thread(auto_receipt_enabled, db_path):
            await (notifier or notify)(user_id, url)
    except Exception as exc:
        LOG.warning("Receipt stored but Telegram delivery failed: %s", type(exc).__name__)
    return True


class TaxReviewRequired(RuntimeError):
    """Provider data needs manual reconciliation before a receipt is issued."""


def verified_fiscal_time(obj):
    """Require live payment, RUB zero-refund evidence and a verified capture time."""
    try:
        if obj.get("test") is not False:
            raise ValueError("Live payment not confirmed")
        refunded = obj.get("refunded_amount")
        if refunded is None or refunded.currency != "RUB":
            raise ValueError("Refund evidence missing or wrong currency")
        value = Decimal(str(refunded.value))
        if not value.is_finite() or value != 0:
            raise ValueError("Refund amount is not zero")
        return validated_operation_time(obj.get("captured_at"))
    except Exception:
        raise TaxReviewRequired("Payment refund or capture evidence invalid") from None


def queued_ids(path):
    from payment_origin import columns
    with sqlite3.connect(f"file:{Path(path).resolve()}?mode=ro", uri=True) as db:
        origin = " AND p.origin='native'" if "origin" in columns(db,"payments") else ""
        if "fiscal_auth_retry" in {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}:
            origin += " AND NOT EXISTS (SELECT 1 FROM fiscal_auth_retry r WHERE r.payment_id=j.payment_id AND r.next_at>CURRENT_TIMESTAMP)"
        return [row[0] for row in db.execute("""
            SELECT j.payment_id FROM payment_processing j JOIN payments p USING(payment_id)
            WHERE j.tax_state='queued' AND j.payment_state='verified'
              AND j.is_legacy=0 AND j.refund_state='none'
              AND p.status IN ('paid','pending') AND p.amount_rub>0
            """+origin+"""
            ORDER BY j.created_at, j.payment_id
        """)]


def interrupted_count(path):
    with sqlite3.connect(f"file:{Path(path).resolve()}?mode=ro", uri=True) as db:
        return db.execute("""
            SELECT COUNT(*) FROM payment_processing
            WHERE tax_state IN ('processing','needs_review')
        """).fetchone()[0]


def hold_queued(path, payment_id):
    with transaction(path) as db:
        db.execute("""
            UPDATE payment_processing SET tax_state='needs_review',
                updated_at=CURRENT_TIMESTAMP
            WHERE payment_id=? AND tax_state='queued'
        """, (payment_id,))


async def drain_queue(path, verifier, *, issuer=None, notifier=None):
    """Resume only work that was never claimed. Retry safe read-only lookups,
    never re-send an income POST after a crash or ambiguous outcome."""
    for payment_id in await asyncio.to_thread(queued_ids, path):
        try:
            operation_time = await verifier(payment_id)
            operation_time = validated_operation_time(operation_time)
        except TaxReviewRequired:
            await asyncio.to_thread(hold_queued, path, payment_id)
            LOG.warning("Fiscal queue entry requires provider reconciliation")
            continue
        except Exception as exc:
            LOG.warning("Fiscal provider verification deferred: %s", type(exc).__name__)
            continue
        try:
            await process_tax_receipt(payment_id, db_path=path,
                                      issuer=issuer, notifier=notifier,
                                      operation_time=operation_time)
        except Exception as exc:
            LOG.error("Fiscal queue entry unavailable: %s", type(exc).__name__)
