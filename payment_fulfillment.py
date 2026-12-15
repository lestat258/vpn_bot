"""Process *independently verified* YooKassa payments into VPN subscriptions.

Only call this from the webhook after fetching the payment from YooKassa API
and verifying succeeded/paid, amount, currency and metadata. This module never
verifies the original payment itself, never creates tax receipts and never
retries external effects whose outcomes may be uncertain.
"""
from runtime_config import DB_PATH
import asyncio
import logging
import sqlite3
from contextlib import closing
from datetime import datetime
from html import escape
from io import BytesIO
from pathlib import Path

from payment_ledger import PaymentLedger


class DeferredRenewal(ValueError):
    def __init__(self,sid):
        super().__init__("No visible routes before renewal")
        self.sid=sid

LOG = logging.getLogger(__name__)
DEFAULT_DB = DB_PATH


def _load_payment(db_path, payment_id):
    with sqlite3.connect(f'file:{Path(db_path).resolve()}?mode=ro', uri=True) as db:
        db.row_factory = sqlite3.Row
        row = db.execute('''
            SELECT p.telegram_id, p.tariff_id, t.name, t.duration_days,
                   t.traffic_gb, t.ip_limit
              FROM payments p LEFT JOIN checkout_terms t ON t.payment_id=p.payment_id
                AND t.telegram_id=p.telegram_id AND t.tariff_id=p.tariff_id
             WHERE p.payment_id=? AND p.tariff_id>0
        ''', (payment_id,)).fetchone()
        result=dict(row) if row else None
        if result is not None and db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='checkout_device_limits'").fetchone():
            cap=db.execute("SELECT d.device_limit FROM checkout_device_limits d JOIN checkout_terms t USING(checkout_id) WHERE t.payment_id=? AND t.telegram_id=? AND t.tariff_id=?",
                (payment_id,result["telegram_id"],result["tariff_id"])).fetchone()
            if cap and cap[0] is not None:
                from tariff_device_limits import validate
                result["device_limit"]=validate(cap[0])
        return result


def _owned_subscription(db_path, sub_id, telegram_id):
    with sqlite3.connect(f'file:{Path(db_path).resolve()}?mode=ro', uri=True) as db:
        row = db.execute(
            'SELECT id FROM subscriptions WHERE id=? AND telegram_id=?',
            (sub_id, telegram_id),
        ).fetchone()
        from admin_key_removal import blocked
        return int(row[0]) if row and not blocked(db,sub_id) else None


def _load_key_name(db_path, sub_id, telegram_id):
    with closing(sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro", uri=True)) as db:
        row = db.execute(
            "SELECT xui_email FROM subscriptions WHERE id=? AND telegram_id=?",
            (sub_id, telegram_id),
        ).fetchone()
        return row[0] if row else None


def _active_subscription(db_path, telegram_id):
    with sqlite3.connect(f'file:{Path(db_path).resolve()}?mode=ro', uri=True) as db:
        from admin_key_removal import exists
        if exists(db) and db.execute("SELECT 1 FROM admin_key_removals WHERE telegram_id=? LIMIT 1",(telegram_id,)).fetchone():
            raise ValueError("Legacy renewal has no explicit target after key removal")
        row = db.execute('''
            SELECT id FROM subscriptions WHERE telegram_id=? AND is_active=1
             ORDER BY end_date DESC, id DESC LIMIT 1
        ''', (telegram_id,)).fetchone()
        return int(row[0]) if row else None


def _strict_positive_int(value):
    if isinstance(value, bool):
        raise ValueError('Invalid subscription ID')
    result = int(value)
    if result <= 0 or str(result) != str(value):
        raise ValueError('Invalid subscription ID')
    return result


def _subscription_qr(link):
    import qrcode
    image = qrcode.make(link)
    with BytesIO() as output:
        image.save(output, format="PNG")
        return output.getvalue()


async def _telegram_notify(telegram_id, text, link, *, include_guide=True, subscription_id=None, reply_markup=None):
    from aiogram import Bot
    from aiogram.exceptions import TelegramBadRequest
    from aiogram.types import BufferedInputFile, InlineKeyboardButton, InlineKeyboardMarkup
    from database import get_setting
    raw_token = get_setting('bot_token')
    if not raw_token:
        raise RuntimeError('Telegram bot token is not configured')
    try:
        from encryption import decrypt
        token = decrypt(raw_token)
    except Exception:
        token = raw_token
    markup = reply_markup
    if markup is None and include_guide:
        markup = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="📥 Установить ключ", callback_data=f"notice_install_key_{subscription_id}" if type(subscription_id) is int and subscription_id>0 else "paid_key_guide")
        ]])
    from bot_icons import attach_icon_skin
    bot = attach_icon_skin(Bot(token=token))
    try:
        if link:
            try:
                png = _subscription_qr(link)
            except Exception:
                LOG.warning('Could not generate subscription QR')
            else:
                try:
                    await bot.send_photo(chat_id=telegram_id,
                                         photo=BufferedInputFile(png, filename='vpn.png'),
                                         caption=text, parse_mode="HTML", reply_markup=markup)
                    return
                except TelegramBadRequest:
                    LOG.warning('Telegram rejected subscription QR photo')
        await bot.send_message(chat_id=telegram_id, text=text, parse_mode="HTML", reply_markup=markup)
    finally:
        await bot.session.close()


async def _notify_completed_purchase(db_path, payment_id, telegram_id, sub_id, vpn_api, notifier,
                                     result, link, renewed, metadata, details):
    # Notification is a separate, best-effort effect (never repeat VPN).
    card_confirmed=False
    try:
        if not link:
            link = await vpn_api.get_subscription_link(sub_id)
        from customer_texts import render, Fragment
        end_date = result['new_end_date'] if renewed else result['end_date']
        from date_display import display_subscription_expiry
        expiry_label=await asyncio.to_thread(display_subscription_expiry,db_path,sub_id,end_date)
        try:
            from subscription_renewal import display_key_name
            key_name = await asyncio.to_thread(_load_key_name, db_path, sub_id, telegram_id)
            if key_name:
                key_name = display_key_name(key_name)
        except sqlite3.Error:
            LOG.warning('Could not load the key name for the Telegram card')
            key_name = None
        def card(*,use_default=False):
            def part(key,**values):
                return render(db_path,key,use_default=use_default,**values)
            values = {
                'key_name_line': Fragment('\n'+part('text_paid_key_name',key_name=key_name) if key_name else ''),
                'connection_block': Fragment('\n\n'+part('text_paid_connection',subscription_url=link) if link else ''),
                'tariff': str(details['name']), 'end_date': expiry_label,
            }
            if renewed:
                values['added_days_line'] = Fragment('\n'+part('text_paid_added_days',duration_days=details['duration_days']) if metadata.get('subscription_id') not in (None, '') else '')
            return part('text_paid_renew' if renewed else 'text_paid_key',**values)
        try:
            text = card()
        except (ValueError,TypeError):
            LOG.warning('Custom key card cannot be rendered; use all standard parts')
            text = card(use_default=True)
        from marketing_checkout import completed_campaign_for
        campaign=await asyncio.to_thread(completed_campaign_for,db_path,payment_id)
        if campaign:
            from marketing_schema import percent,list_price
            from balance_ledger import rubles
            from admin_number_format import display_money
            paid,bonus=campaign["paid_days"],campaign["bonus_days"]
            if percent(campaign):
                text+=f"\n\n🎁 <b>Акция: скидка {percent(campaign)}%</b>\n{paid} дн. за {display_money(rubles(campaign['price_kopecks']))} ₽ вместо {display_money(rubles(list_price(campaign)))} ₽"
            else:
                text+=f"\n\n🎁 <b>Акция: {paid} + {bonus} дней = {paid+bonus} дней</b>\nОплачено: {paid} дн. · В подарок: {bonus} дн."
        if notifier is None:
            await _telegram_notify(telegram_id, text, link, subscription_id=sub_id)
        else:
            await notifier(telegram_id, text)
        card_confirmed=True
    except Exception:
        LOG.warning('VPN delivered but user notification failed; requires follow-up')
    finally:
        try:
            from purchase_admin_notifications import customer_result
            await asyncio.to_thread(customer_result,db_path,payment_id,card_confirmed)
        except Exception as exc:
            LOG.warning("Purchase notice card status not recorded: %s",type(exc).__name__)


async def _execute_order(db_path, vpn_api, payment_id, owner, tariff_id, terms, metadata):
    action = metadata.get("action") or "new_key"
    days = int(terms["duration_days"])
    sid = None
    if action != "new_key":
        explicit = metadata.get("subscription_id")
        if explicit in (None, ""):
            sid = await asyncio.to_thread(_active_subscription, db_path, owner)
        else:
            sid = await asyncio.to_thread(_owned_subscription, db_path, _strict_positive_int(explicit), owner)
            if sid is None:
                raise ValueError("Requested subscription is not owned by payer")
    if sid is None:
        result = await vpn_api.create_subscription(
            telegram_id=owner, tariff_id=tariff_id, days=days, traffic_gb=terms["traffic_gb"],
            ip_limit=terms["ip_limit"], allow_additional_key=metadata.get("action")=="new_key",
            **({"device_limit":terms["device_limit"]} if "device_limit" in terms else {}))
    else:
        from expired_key_restore import state_for
        if await asyncio.to_thread(state_for, db_path, sid) == "archived":
            if action != "renew" or explicit in (None, ""):
                raise ValueError("Archived key requires explicit paid renewal")
            result = await vpn_api.restore_expired_subscription(subscription_id=sid, telegram_id=owner,
                        payment_id=payment_id, days_to_add=days, tariff_id=tariff_id)
        else:
            result = await vpn_api.extend_subscription(subscription_id=sid, days_to_add=days, tariff_id=tariff_id, payment_id=payment_id)
    if (action=="renew" and explicit not in (None,"") and sid is not None
            and isinstance(result,dict) and result.get("success") is False
            and result.get("deferred")=="no_visible_routes"):
        raise DeferredRenewal(sid)
    if not isinstance(result, dict) or result.get("success") is not True:
        raise RuntimeError("VPN operation failed or outcome unknown")
    return (sid if sid is not None else _strict_positive_int(result.get("subscription_id")),
            result, sid is not None)


async def process_verified_payment(payment_id, verified_data, *, db_path=DEFAULT_DB,
                                   vpn_api=None, notifier=None):
    """Return True only for completed/already-completed VPN fulfillment.

    `verified_data` MUST originate from the provider API, never directly from
    the incoming untrusted webhook JSON. Test with injected vpn_api/notifier.
    """
    if vpn_api is None:
        from services import vpn_service
        vpn_api = vpn_service

    try:
        obj = verified_data['object']
        metadata = obj['metadata']
        if not isinstance(metadata, dict) or str(obj['id']) != str(payment_id):
            LOG.error('Verified payment payload invalid')
            return False
        details = await asyncio.to_thread(_load_payment, db_path, payment_id)
        if not details:
            LOG.error('Payment/tariff not found for verified payment')
            return False
        telegram_id = int(details['telegram_id'])
        tariff_id = int(details['tariff_id'])
        if str(metadata.get('telegram_id')) != str(telegram_id) or str(metadata.get('tariff_id')) != str(tariff_id):
            LOG.error('Verified payment metadata does not match local order')
            return False
        from marketing_checkout import validate_fulfillment
        await asyncio.to_thread(validate_fulfillment,db_path,payment_id,metadata,obj.get('amount_rub'),details['duration_days'])
    except (KeyError, TypeError, ValueError, sqlite3.Error) as exc:
        LOG.error('Invalid verified payment: %s', type(exc).__name__)
        return False

    ledger = PaymentLedger(db_path)
    resume_target = _verified_resume_target(obj,metadata)
    state = await asyncio.to_thread(ledger.claim, payment_id, resume_target=resume_target)
    if state == 'done':
        return True
    if state != 'claimed':
        LOG.warning('Payment processing not started; ledger state=%s', state)
        return False

    try:
        if details['duration_days'] is None:
            raise ValueError('Order created without verified tariff terms; review required')
        duration = int(details['duration_days'])
        sub_id, result, renewed = await _execute_order(
            db_path, vpn_api, payment_id, telegram_id, tariff_id, details, metadata)
        link = None if renewed else result.get("link")

        # Commit completion BEFORE any Telegram notification. A notification
        # failure must never result in a second VPN subscription/renewal.
        await asyncio.to_thread(ledger.complete, payment_id, sub_id,
                                duration_days=duration, action='renew' if renewed else 'new_key',
                                refundable_purchase=(metadata.get('action') == 'new_key'
                                                     and not metadata.get('subscription_id')))

    except DeferredRenewal as exc:
        try:
            await asyncio.to_thread(ledger.defer_no_routes,payment_id,exc.sid)
            LOG.info('Verified renewal deferred: no visible routes')
            return False
        except Exception:
            LOG.exception('Unable to safely defer renewal')
            await asyncio.to_thread(ledger.mark_review,payment_id,'Deferral state changed')
            return False
    except Exception as exc:
        LOG.error('VPN outcome requires reconciliation: %s', type(exc).__name__)
        try:
            await asyncio.to_thread(ledger.mark_review, payment_id, type(exc).__name__)
        except Exception:
            LOG.exception('Unable to mark payment for manual review')
        return False

    await _notify_completed_purchase(db_path, payment_id, telegram_id, sub_id, vpn_api, notifier,
                                     result, link, renewed, metadata, details)
    return True


def _verified_resume_target(obj,metadata):
    """Retry only an explicit renewal with freshly confirmed zero refunds."""
    from decimal import Decimal
    try:
        if metadata.get("action")!="renew":
            return None
        refund=obj["refunded_amount"]
        if refund.currency!="RUB" or Decimal(str(refund.value))!=0:
            return None
        return _strict_positive_int(metadata["subscription_id"])
    except (AttributeError,KeyError,ValueError,TypeError,ArithmeticError):
        return None


async def drain_deferred_renewals(path,verifier,*,vpn_api=None,notifier=None):
    """Called from existing webhook worker; provider re-verification per attempt."""
    from inbound_policy import dynamic_enabled
    if not dynamic_enabled():
        return
    ledger=PaymentLedger(path)
    for pid in await asyncio.to_thread(ledger.due_deferred):
        try:
            verified,error=await verifier(pid)
            if error is not None or not verified:
                continue
            obj=verified["object"]
            if _verified_resume_target(obj,obj["metadata"]) is None:
                continue
            await process_verified_payment(pid,verified,db_path=path,
                                           vpn_api=vpn_api,notifier=notifier)
        except Exception as exc:
            LOG.warning("Deferred renewal check unavailable: %s",type(exc).__name__)
