#!/usr/bin/env python3
"""
Webhook сервер для обработки платежей ЮKassa
"""
from runtime_config import DB_PATH
from balance_ledger import is_registered, credit_verified, record_deposit_change, metadata_matches, kopecks, rubles
import logging
import time
import os
import json
import sqlite3
import asyncio
import sys
from datetime import datetime, timedelta
from contextlib import contextmanager
from typing import Optional, Dict, Any

from aiohttp import web
from aiogram import Bot, types

from database import get_setting
from services import vpn_service
from tax_manager import tax_manager

# ============================================================
# НАСТРОЙКА ЛОГИРОВАНИЯ
# ============================================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s"
)
logger = logging.getLogger(__name__)

# ============================================================
# КОНСТАНТЫ
# ============================================================


# ============================================================
# БАЗА ДАННЫХ (контекстный менеджер)
# ============================================================

@contextmanager
def get_db():
    """Контекстный менеджер для БД"""
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
    finally:
        conn.close()

# ============================================================
# АСИНХРОННЫЕ ОБЕРТКИ ДЛЯ БД
# ============================================================

async def async_get_db_query(query: str, params: tuple = ()) -> list:
    """Асинхронная обертка для запросов к БД"""
    def _sync_query():
        with get_db() as conn:
            c = conn.cursor()
            c.execute(query, params)
            return c.fetchall()
    return await asyncio.to_thread(_sync_query)

async def async_db_execute(query: str, params: tuple = ()) -> int:
    """Асинхронная обертка для выполнения запросов к БД"""
    def _sync_execute():
        with get_db() as conn:
            c = conn.cursor()
            c.execute(query, params)
            conn.commit()
            return c.lastrowid
    return await asyncio.to_thread(_sync_execute)

async def async_update_db(query: str, params: tuple = ()) -> bool:
    """Асинхронная обертка для обновления БД"""
    def _sync_update():
        with get_db() as conn:
            c = conn.cursor()
            c.execute(query, params)
            conn.commit()
            return True
    return await asyncio.to_thread(_sync_update)

# ============================================================
# ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ
# ============================================================

async def get_active_subscription(telegram_id: int) -> Optional[Dict]:
    """Асинхронное получение активной подписки"""
    query = '''
        SELECT id, xui_client_uid, xui_email, end_date, tariff_id
        FROM subscriptions
        WHERE telegram_id = ? AND is_active = 1
        ORDER BY end_date DESC LIMIT 1
    '''
    rows = await async_get_db_query(query, (telegram_id,))
    return dict(rows[0]) if rows else None

async def get_tariff_info(tariff_id: int) -> Optional[Dict]:
    """Асинхронное получение информации о тарифе"""
    query = 'SELECT name, duration_days, traffic_gb, ip_limit FROM tariffs WHERE id = ?'
    rows = await async_get_db_query(query, (tariff_id,))
    return dict(rows[0]) if rows else None

# ============================================================
# ОСНОВНАЯ ЛОГИКА ОБРАБОТКИ ПЛАТЕЖА
# ============================================================

async def process_payment_success(payment_id, data):
    """Fulfill a payment previously verified through YooKassa API."""
    from payment_fulfillment import process_verified_payment, _telegram_notify
    from tax_fulfillment import queue_verified
    if await asyncio.to_thread(is_registered,DB_PATH,payment_id):
        obj=data["object"]
        if obj.get("id")!=payment_id:
            raise ValueError("Deposit payment identity mismatch")
        refund=obj.get("refunded_amount")
        # Require an explicit zero refund from the independently verified provider.
        if refund is None or refund.currency!="RUB":
            raise ValueError("Deposit refund state unavailable")
        if kopecks(refund.value)>0:
            await asyncio.to_thread(record_deposit_change,DB_PATH,payment_id,obj["metadata"],refund=refund.value)
            return True
        state,owner,balance=await asyncio.to_thread(credit_verified,DB_PATH,payment_id,obj["metadata"])
        if state=="credited":
            try:
                from customer_texts import render
                await _telegram_notify(owner,render(DB_PATH,"text_deposit_success",balance=f"{rubles(balance):.2f}"),None,include_guide=False)
            except Exception:
                logger.warning("Deposit credited; notification not confirmed")
        return state in ("credited","done","held")
    if str(data["object"]["metadata"].get("tariff_id"))=="0":
        return False
    # Commit verified fiscal work before fulfillment. The dedicated worker
    # independently rechecks YooKassa and never blocks the VPN response.
    from refund_fulfillment import scope, record_refund, money
    from promo_reservations import settle_verified_success
    await asyncio.to_thread(settle_verified_success, DB_PATH, payment_id, data["object"])
    if await asyncio.to_thread(scope, DB_PATH, payment_id) == "new":
        refunded = data["object"].get("refunded_amount")
        if refunded is not None and money(refunded.value) > 0:
            if refunded.currency != "RUB":
                raise ValueError("Invalid refund currency")
            metadata = data['object'].get('metadata', {})
            await asyncio.to_thread(record_refund, DB_PATH, payment_id, money(refunded.value),
                                    purchase_verified=metadata.get('action') == 'new_key'
                                    and not metadata.get('subscription_id'))
            return True
    await asyncio.to_thread(queue_verified, DB_PATH, payment_id)
    return await process_verified_payment(payment_id, data)


# ============================================================
# ВЕБХУК
# ============================================================

async def verify_provider_payment(payment_id, expected_status='succeeded', *, allow_recovery=False):
    """Verify provider state; only webhook may recover a missing local binding."""
    from decimal import Decimal

    rows = await async_get_db_query(
        "SELECT telegram_id, tariff_id, amount_rub "
        "FROM payments WHERE payment_id = ?",
        (payment_id,)
    )

    if not rows:
        from promo_reservations import has_unbound
        if not allow_recovery or not await asyncio.to_thread(has_unbound,DB_PATH):
            return None, web.Response(status=404,text="Not Found")

    try:
        from payment_provider import get_yookassa_client
        provider = await asyncio.to_thread(get_yookassa_client, DB_PATH)
        verified = await asyncio.to_thread(provider.find_one, payment_id)
    except Exception as exc:
        logger.error(
            "Payment provider API error: %s",
            type(exc).__name__
        )
        return None, web.Response(status=503, text="Unavailable")

    from payment_mode import require_provider_mode
    try:
        require_provider_mode(getattr(verified, "test", None))
    except ValueError:
        return None, web.Response(status=403,text="Payment mode mismatch")

    if (
        str(getattr(verified, "id", "")) != payment_id
        or verified.status != expected_status
        or verified.paid is not (expected_status == "succeeded")
    ):
        return None, web.Response(status=403, text="Unconfirmed")

    if not rows:
        from promo_reservations import recover_verified_binding, ReservationConflict
        try:
            if verified.amount.currency!="RUB" or (expected_status=="canceled" and getattr(verified,"captured_at",None) is not None):
                return None,web.Response(status=403,text="Unconfirmed")
            await asyncio.to_thread(recover_verified_binding,DB_PATH,payment_id,
                getattr(verified,"metadata",None),verified.amount.value)
            # Another verifier may have attached it concurrently.
            rows=await async_get_db_query("SELECT telegram_id, tariff_id, amount_rub FROM payments WHERE payment_id = ?",(payment_id,))
            if not rows:
                return None,web.Response(status=404,text="Not Found")
        except (ReservationConflict,ValueError,sqlite3.Error):
            return None,web.Response(status=409,text="Review required")

    try:
        expected = Decimal(
            f"{float(rows[0]['amount_rub']):.2f}"
        )
        actual = Decimal(str(verified.amount.value))
        valid_amount = (
            actual == expected
            and verified.amount.currency == "RUB"
        )
    except Exception:
        valid_amount = False

    if not valid_amount:
        logger.error("Amount mismatch: %s", payment_id)
        return None, web.Response(status=403, text="Amount mismatch")

    metadata = getattr(verified, "metadata", None) or {}

    if (
        not isinstance(metadata, dict)
        or str(metadata.get("telegram_id")) != str(rows[0]["telegram_id"])
        or str(metadata.get("tariff_id")) != str(rows[0]["tariff_id"])
    ):
        logger.error("Metadata mismatch: %s", payment_id)
        return None, web.Response(status=403, text="Metadata mismatch")

    if rows[0]["tariff_id"]==0:
        if not await asyncio.to_thread(is_registered,DB_PATH,payment_id) or not metadata_matches(
                rows[0]["telegram_id"],kopecks(rows[0]["amount_rub"]),metadata):
            return None,web.Response(status=403,text="Deposit metadata mismatch")

    from promo_reservations import validate_binding, ReservationConflict
    try:
        await asyncio.to_thread(validate_binding, DB_PATH, payment_id, metadata, actual)
    except (ReservationConflict, ValueError):
        return None, web.Response(status=403, text="Discount order mismatch")

    verified_data = {
        "object": {
            "id": payment_id,
            "metadata": metadata,
            "amount_rub": str(actual),
            "captured_at": getattr(verified, "captured_at", None),
            "test": getattr(verified, "test", None),
            "refunded_amount": getattr(verified, "refunded_amount", None)
        }
    }

    return verified_data, None


async def fetch_verified_refund(refund_id):
    """Look up a refund through the configured provider, never trust the event."""
    from payment_provider import get_yookassa_client
    provider = await asyncio.to_thread(get_yookassa_client, DB_PATH)
    return await asyncio.to_thread(provider.find_refund, refund_id)


async def verify_full_refund(payment_id, *, for_access=False):
    from refund_fulfillment import money
    verified, error = await verify_provider_payment(payment_id)
    if error is not None:
        return False
    obj = verified['object']
    if for_access:
        metadata = obj.get('metadata') or {}
        if metadata.get('action') != 'new_key' or metadata.get('subscription_id'):
            return False
    elif obj.get('test') is not False:
        return False
    rows = await async_get_db_query("SELECT amount_rub FROM payments WHERE payment_id=?", (payment_id,))
    refunded = verified["object"].get("refunded_amount")
    return bool(rows and refunded is not None
                and refunded.currency == "RUB"
                and money(refunded.value) == money(rows[0]["amount_rub"]))


async def verify_access_refund(payment_id):
    return await verify_full_refund(payment_id, for_access=True)


async def handle_payment_change(event, obj):
    from refund_fulfillment import scope, money, record_canceled, record_refund
    object_id = obj.get("id")
    if not isinstance(object_id, str) or not object_id or len(object_id)>128:
        return web.Response(status=400, text="Bad Request")
    payment_id = object_id if event == "payment.canceled" else obj.get("payment_id")
    if not isinstance(payment_id, str) or not payment_id or len(payment_id)>128:
        return web.Response(status=400, text="Bad Request")
    category = await asyncio.to_thread(scope, DB_PATH, payment_id)
    if category == "historical":
        return web.Response(status=200, text="OK")
    if category != "new" and not (category=="unknown" and event=="payment.canceled"):
        return web.Response(status=404, text="Not Found")

    if event == "payment.canceled":
        verified, error = await verify_provider_payment(payment_id, "canceled", allow_recovery=True)
        if error is not None:
            return error
        if verified["object"].get("captured_at") is not None:
            return web.Response(status=409, text="Review required")
        if await asyncio.to_thread(scope, DB_PATH, payment_id)!="new":
            return web.Response(status=404,text="Not Found")
        if await asyncio.to_thread(is_registered,DB_PATH,payment_id):
            state=await asyncio.to_thread(record_deposit_change,DB_PATH,payment_id,
                                          verified["object"]["metadata"],canceled=True)
        else:
            state = await asyncio.to_thread(record_canceled, DB_PATH, payment_id,
                metadata=verified["object"]["metadata"], amount=verified["object"]["amount_rub"])
    else:
        refund = await fetch_verified_refund(object_id)
        if (str(getattr(refund,"id","")) != object_id
                or str(getattr(refund,"payment_id","")) != payment_id
                or refund.status != "succeeded"
                or refund.amount.currency != "RUB"):
            return web.Response(status=403, text="Unconfirmed refund")
        verified, error = await verify_provider_payment(payment_id)
        if error is not None:
            return error
        aggregate = verified["object"].get("refunded_amount")
        if (aggregate is None or aggregate.currency != "RUB"
                or not 0 < money(refund.amount.value) <= money(aggregate.value)):
            return web.Response(status=409, text="Refund mismatch")
        if await asyncio.to_thread(is_registered,DB_PATH,payment_id):
            state=await asyncio.to_thread(record_deposit_change,DB_PATH,payment_id,
                                          verified["object"]["metadata"],refund=aggregate.value)
        else:
            from promo_reservations import settle_verified_success
            await asyncio.to_thread(settle_verified_success, DB_PATH, payment_id, verified["object"])
            metadata = verified['object']['metadata']
            state = await asyncio.to_thread(record_refund, DB_PATH, payment_id, money(aggregate.value),
                                            purchase_verified=metadata.get('action') == 'new_key'
                                            and not metadata.get('subscription_id'))
    if state.endswith("review"):
        logger.warning("Payment change requires manual reconciliation")
    return web.Response(status=200, text="OK")


async def verify_for_tax(payment_id):
    from tax_fulfillment import TaxReviewRequired, verified_fiscal_time

    verified, error = await verify_provider_payment(payment_id)
    if error is not None:
        if error.status >= 500:
            raise RuntimeError("Provider unavailable")
        raise TaxReviewRequired("Provider payment mismatch")
    return verified_fiscal_time(verified['object'])


async def tax_worker_context(app):
    from contextlib import suppress
    from tax_fulfillment import drain_queue, interrupted_count
    from refund_fulfillment import drain_refunds
    from refund_access import drain as drain_access_refunds
    from payment_fulfillment import drain_deferred_renewals
    from payment_admin_check import drain_paid_reconciliations
    from payment_admin_alerts import alert_worker
    from purchase_admin_notifications import worker as purchase_notice_worker
    from tariff_schedule import worker as tariff_price_worker
    from server_telemetry import refresh_monitor as refresh_telemetry
    from system_monitor import monitor_worker, delivery_worker
    from auto_renewal_worker import renewal_worker
    from lifecycle_sync import worker as lifecycle_worker
    from expired_key_archive import worker as archive_worker
    from referral_notifications import notification_worker
    from referral_application import application_worker
    from worker_observation import Workers
    from financial_daily import worker as financial_worker
    workers=Workers()

    async def worker():
        while True:
            started = time.monotonic()
            try:
                count = await asyncio.to_thread(interrupted_count, DB_PATH)
                if count:
                    logger.warning("Fiscal processing interrupted: %d require manual reconciliation", count)
                await drain_queue(DB_PATH, verify_for_tax)
                await drain_refunds(DB_PATH, verify_full_refund)
                workers.success("fiscal")
            except Exception as exc:
                logger.error("Fiscal queue unavailable: %s", type(exc).__name__)
            elapsed = time.monotonic() - started
            if elapsed >= 15:
                logger.warning("Fiscal queue cycle took %.2fs", elapsed)
            await asyncio.sleep(15)

    async def access_worker():
        while True:
            started = time.monotonic()
            successful=True
            try:
                await drain_access_refunds(DB_PATH, verify_access_refund)
            except Exception as exc:
                successful=False
                logger.error("Refund access queue unavailable: %s", type(exc).__name__)
            try:
                await drain_deferred_renewals(DB_PATH, verify_provider_payment)
            except Exception as exc:
                successful=False
                logger.error("Deferred renewal queue unavailable: %s", type(exc).__name__)
            try:
                await drain_paid_reconciliations(DB_PATH)
            except Exception as exc:
                successful=False
                logger.error("Paid reconciliation queue unavailable: %s",type(exc).__name__)
            if successful:
                workers.success("access")
            elapsed = time.monotonic() - started
            if elapsed >= 15:
                logger.warning("Refund access queue cycle took %.2fs", elapsed)
            await asyncio.sleep(15)

    task = asyncio.create_task(worker())
    access = asyncio.create_task(access_worker())
    alerts = asyncio.create_task(alert_worker(DB_PATH))
    purchase_notices = asyncio.create_task(purchase_notice_worker(DB_PATH))
    tariff_prices = asyncio.create_task(tariff_price_worker(DB_PATH))
    # The same bounded read cycle feeds both the server cards and incidents.
    monitor_delivery = asyncio.create_task(delivery_worker(DB_PATH))
    renewal = asyncio.create_task(renewal_worker(DB_PATH))
    lifecycle = asyncio.create_task(lifecycle_worker(DB_PATH))
    expiry_archive = asyncio.create_task(archive_worker(DB_PATH))
    referral_delivery = asyncio.create_task(notification_worker(DB_PATH))
    referral_application = asyncio.create_task(application_worker(DB_PATH))
    finance = asyncio.create_task(financial_worker(DB_PATH))
    for name,pending in (("fiscal",task),("access",access),("payment_alerts",alerts),
            ("purchase_notices",purchase_notices),("tariff_prices",tariff_prices),
            ("monitor_delivery",monitor_delivery),("renewal",renewal),("lifecycle",lifecycle),
            ("archive",expiry_archive),("referral_delivery",referral_delivery),
            ("referral_application",referral_application),("financial_daily",finance)):
        workers.attach(name,pending)
    monitoring = asyncio.create_task(monitor_worker(DB_PATH,panel_probe=refresh_telemetry,worker_probe=workers.observe))
    try:
        yield
    finally:
        task.cancel()
        access.cancel()
        alerts.cancel()
        purchase_notices.cancel()
        tariff_prices.cancel()
        monitoring.cancel()
        monitor_delivery.cancel()
        renewal.cancel()
        lifecycle.cancel()
        expiry_archive.cancel()
        referral_delivery.cancel()
        referral_application.cancel()
        finance.cancel()
        for pending in (task, access, alerts, purchase_notices, tariff_prices, monitoring, monitor_delivery, renewal, lifecycle, expiry_archive, referral_delivery, referral_application, finance):
            with suppress(asyncio.CancelledError):
                await pending


async def handle_webhook(request):

    try:
        data = await request.json()

        if not isinstance(data, dict) or data.get("type") != "notification":
            return web.Response(status=400, text="Bad Request")

        event = data.get("event")
        if event not in ("payment.succeeded", "payment.canceled", "refund.succeeded"):
            return web.Response(status=200, text="OK")

        obj = data.get("object")
        if not isinstance(obj, dict):
            return web.Response(status=400, text="Bad Request")

        if event != "payment.succeeded":
            return await handle_payment_change(event, obj)

        payment_id = obj.get("id")
        if not isinstance(payment_id, str) or not payment_id or len(payment_id) > 128:
            return web.Response(status=400, text="Bad Request")

        verified_data, error = await verify_provider_payment(payment_id, allow_recovery=True)
        if error is not None:
            return error

        success = await process_payment_success(
            payment_id, verified_data
        )

        return web.Response(
            status=200 if success else 500,
            text="OK" if success else "Processing failed"
        )

    except Exception as exc:
        logger.error(
            "Webhook error: %s",
            type(exc).__name__
        )
        return web.Response(status=500, text="Internal Error")


# ============================================================
# ЗАПУСК
# ============================================================

if __name__ == "__main__":
    app = web.Application()
    app.cleanup_ctx.append(tax_worker_context)
    app.router.add_post('/webhook/', handle_webhook)
    app.router.add_get('/health', lambda r: web.Response(text='OK'))
    
    port = int(os.environ.get("VPN4US_WEBHOOK_PORT", "8081"))
    logger.info("🚀 Webhook server started on port %d", port)
    web.run_app(app, host=os.environ.get("VPN4US_WEBHOOK_BIND", "0.0.0.0"), port=port)
