"""
Обработчики платежей и тарифов
"""
from runtime_config import DB_PATH
from screen_navigation import render_screen
from html import escape
from subscription_renewal import renewable_subscriptions, renewal_tariff, expiry_presentation
import logging
import asyncio
import sqlite3
from promo_checkout import create_checkout, request_key, check_open_checkout
from promo_reservations import (ReservationBusy, ZeroPayable, archive_info, set_archived,
    prepare_full_price, full_price_details)
from balance_ledger import rubles, kopecks
from form_navigation import is_current_screen
from datetime import datetime, timedelta
from aiogram import Router, types, F, Bot

from database import get_setting, set_setting
from keyboards import get_tariffs_keyboard, get_main_keyboard
from services import vpn_service
from utils import (
    has_used_trial,
    get_active_subscriptions,
    get_tariff_by_id,
    get_promocode_discount,
    get_user_balance,
)
from server_manager import server_manager
from referral import referral_manager


ADMIN_ID = int(get_setting('admin_id') or 0)

router = Router()

# ============================================================
# ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ ДЛЯ ПРОМОКОДОВ
# ============================================================

def get_applied_promocode(user_id: int):
    """Получает применённый промокод пользователя"""
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute('''
        SELECT id, code, discount_percent, discount_amount
        FROM user_promocodes
        WHERE user_id = ? AND is_used = 0
        ORDER BY id ASC
        LIMIT 1
    ''', (user_id,))
    result = c.fetchone()
    conn.close()

    if result:
        return {
            'id': result[0],
            'code': result[1],
            'discount_percent': result[2],
            'discount_amount': result[3]
        }
    return None

def apply_discount(price: float, promocode: dict) -> tuple:
    """Применяет скидку к цене"""
    if not promocode:
        return price, 0

    discount = 0
    if promocode.get('discount_percent', 0) > 0:
        discount = price * promocode['discount_percent'] / 100
    elif promocode.get('discount_amount', 0) > 0:
        discount = min(promocode['discount_amount'], price)

    final_price = max(0, price - discount)
    return final_price, discount

# ============================================================
# ВОЗВРАТ К СПИСКУ КЛЮЧЕЙ
# ============================================================

@router.callback_query(F.data == "back_to_keys")
async def back_to_keys(callback: types.CallbackQuery):
    """Возврат к списку ключей"""
    from handlers.profile import show_my_keys
    await show_my_keys(callback)

# ============================================================
# ОБРАБОТКА ТАРИФОВ
# ============================================================

@router.callback_query(F.data.startswith("tariff_"))
async def process_tariff(callback: types.CallbackQuery):
    from customer_texts import render
    tariff_id = int(callback.data.split("_")[1])

    tariff = get_tariff_by_id(tariff_id)

    from manual_key_terms import is_admin_tariff
    if not tariff or is_admin_tariff(tariff[1]):
        await callback.answer("Не найден")
        return

    tariff_id, name, price, days, traffic_gb, ip_limit = tariff

    # ============ ПРОВЕРКА НА ПРОБНЫЙ ТАРИФ ============
    if price == 0:
        if has_used_trial(callback.from_user.id):
            await render_screen(callback.message, 
                render(DB_PATH,"text_trial_unavailable"),
                reply_markup=get_tariffs_keyboard(telegram_id=callback.from_user.id),
                parse_mode="HTML"
            )
            await callback.answer()
            return

        await create_free_subscription(callback, tariff_id, name, days, traffic_gb, ip_limit)
        return

    # ============ ПРОВЕРКА НА АКТИВНУЮ ПОДПИСКУ ============
    active_subs = renewable_subscriptions(DB_PATH, callback.from_user.id)
    logging.info(f"🔍 Найдено ключей для продления: {len(active_subs)}")

    # ============ ПОКАЗЫВАЕМ ДВЕ КНОПКИ ============
    if active_subs and price > 0:
        kb = types.InlineKeyboardMarkup(inline_keyboard=[
            [types.InlineKeyboardButton(
                text="🔄 Продлить подписку",
                callback_data=f"renew_select_{tariff_id}"
            )],
            [types.InlineKeyboardButton(
                text="💳 Купить новый ключ (отдельный)",
                callback_data=f"new_key_{tariff_id}"
            )],
            [types.InlineKeyboardButton(text="⬅️ Назад", callback_data="back_to_tariffs")]
        ])

        await render_screen(callback.message, 
            render(DB_PATH,"text_existing_key",tariff=name),
            reply_markup=kb,
            parse_mode="HTML"
        )
        await callback.answer()
        return

    # Если нет активной подписки — идём к оплате
    await process_payment(callback, tariff_id, name, price, days, traffic_gb, ip_limit, action='new_key', back_to='back_to_tariffs')

# ============================================================
# ОБРАБОТЧИК ВЫБОРА КЛЮЧА ДЛЯ ПРОДЛЕНИЯ
# ============================================================

@router.callback_query(F.data.startswith("renew_select_"))
async def handle_renew_select(callback: types.CallbackQuery):
    """Показывает список активных подписок для выбора, какую продлить"""
    from customer_texts import render
    tariff_id = int(callback.data.split("_")[2])

    tariff = renewal_tariff(DB_PATH, tariff_id)

    from manual_key_terms import is_admin_tariff
    if not tariff or is_admin_tariff(tariff[1]):
        await render_screen(callback.message, "❌ Тариф не найден", parse_mode="HTML")
        await callback.answer()
        return

    tariff_id, name, price, days, traffic_gb, ip_limit = tariff

    active_subs = renewable_subscriptions(DB_PATH, callback.from_user.id)

    if not active_subs:
        await render_screen(callback.message, 
            render(DB_PATH,"text_renew_none"),
            reply_markup=get_tariffs_keyboard(telegram_id=callback.from_user.id),
            parse_mode="HTML"
        )
        await callback.answer()
        return

    from subscription_renewal import owned_key_names
    names=owned_key_names(DB_PATH,callback.from_user.id)
    buttons = []
    for sub in active_subs:
        sub_id, end_date, tariff_name_sub = sub
        from subscription_renewal import key_button_label
        buttons.append([types.InlineKeyboardButton(
            text=key_button_label(names.get(sub_id),end_date),
            callback_data=f"renew_choose_{tariff_id}_{sub_id}"
        )])

    buttons.append([types.InlineKeyboardButton(
        text="⬅️ Назад",
        callback_data=f"tariff_{tariff_id}"
    )])

    kb = types.InlineKeyboardMarkup(inline_keyboard=buttons)

    await render_screen(callback.message, 
        render(DB_PATH,"text_renew_select"),
        reply_markup=kb,
        parse_mode="HTML"
    )
    await callback.answer()

# ============================================================
# ОБРАБОТЧИК ВЫБОРА КОНКРЕТНОЙ ПОДПИСКИ
# ============================================================

async def checkout_renewal(callback, *, direct):
    prefix = "extend_tariff_" if direct else "renew_choose_"
    try:
        a,b = callback.data.removeprefix(prefix).split("_")
        tariff_id,subscription_id = int(a),int(b)
        if min(tariff_id,subscription_id)<=0:
            raise ValueError
    except ValueError:
        await callback.answer("Некорректный выбор", show_alert=True)
        return
    tariff = renewal_tariff(DB_PATH, tariff_id)
    if not tariff or not renewable_subscriptions(DB_PATH,callback.from_user.id,subscription_id):
        await callback.answer("Продление недоступно. Выберите ключ и тариф заново.",show_alert=True)
        return
    await process_payment(callback,*tariff,action="renew",subscription_id=subscription_id,
        back_to=f"renew_from_key_{subscription_id}" if direct else f"renew_select_{tariff_id}")


@router.callback_query(F.data.startswith("extend_tariff_"))
async def handle_direct_renewal(callback: types.CallbackQuery):
    await checkout_renewal(callback,direct=True)


@router.callback_query(F.data.startswith("renew_choose_"))
async def handle_renew_choose(callback: types.CallbackQuery):
    await checkout_renewal(callback,direct=False)


# ============================================================
# ОБРАБОТЧИК ПОКУПКИ НОВОГО КЛЮЧА
# ============================================================

@router.callback_query(F.data.startswith("new_key_"))
async def handle_new_key(callback: types.CallbackQuery):
    """Покупка нового ключа"""
    tariff_id = int(callback.data.split("_")[2])

    tariff = get_tariff_by_id(tariff_id)

    if not tariff:
        await render_screen(callback.message, "❌ Тариф не найден", parse_mode="HTML")
        await callback.answer()
        return

    tariff_id, name, price, days, traffic_gb, ip_limit = tariff

    await process_payment(
        callback,
        tariff_id,
        name,
        price,
        days,
        traffic_gb,
        ip_limit,
        action='new_key',
        back_to='back_to_tariffs'
    )

# ============================================================
# СОЗДАНИЕ БЕСПЛАТНОЙ ПОДПИСКИ
# ============================================================

async def create_free_subscription(callback, tariff_id, name, days, traffic_gb, ip_limit):
    """Создаёт бесплатную пробную подписку"""
    from vpn_issue_journal import reserve_trial, finish_trial, TRIAL_NAME, TRIAL_TERMS
    owner=callback.from_user.id
    state=await asyncio.to_thread(reserve_trial,DB_PATH,owner,tariff_id)
    if state!="reserved":
        await callback.answer("Пробный доступ уже использован или ожидает сверки." if state=="used"
                              else "Пробный тариф недоступен.",show_alert=True)
        return
    try:
        await callback.answer("Создаём пробный ключ")
    except Exception:
        logging.warning("Trial callback acknowledgement failed")
    try:
        result=await vpn_service.create_subscription(
            telegram_id=owner,tariff_id=tariff_id,days=TRIAL_TERMS[1],
            traffic_gb=TRIAL_TERMS[2],ip_limit=TRIAL_TERMS[3],allow_additional_key=True)
        if result.get("success") is not True:
            raise ValueError("Trial issue unconfirmed")
        sid=result["subscription_id"]
        if type(sid) is not int or sid<=0:
            raise ValueError("Trial subscription identity missing")
        await asyncio.to_thread(finish_trial,DB_PATH,owner,tariff_id,sid)
    except Exception as exc:
        logging.warning("Trial requires review: %s",type(exc).__name__)
        await callback.message.answer("Не удалось подтвердить выдачу пробного ключа. Обратитесь в поддержку; повторная выдача заблокирована.")
        return
    # The entitlement and subscription are already committed. Sending the
    # card must never cause another issue attempt.
    try:
        await send_trial_card(callback.message,result)
    except Exception as exc:
        logging.warning("Trial card delivery not confirmed: %s",type(exc).__name__)


async def send_trial_card(message,result):
    from aiogram.exceptions import TelegramBadRequest
    from payment_fulfillment import _subscription_qr
    from vpn_issue_journal import TRIAL_NAME
    from customer_texts import render

    link=result["link"]
    if not isinstance(link,str) or not link.startswith("https://"):
        await message.answer(render(DB_PATH,"text_trial_link_missing"),parse_mode="HTML")
        return
    kb=types.InlineKeyboardMarkup(inline_keyboard=[
        [types.InlineKeyboardButton(text="📥 Установить ключ",callback_data=f"notice_install_key_{result['subscription_id']}" if type(result.get("subscription_id")) is int and result["subscription_id"]>0 else "paid_key_guide")],
        [types.InlineKeyboardButton(text="🔑 Мои ключи",callback_data="my_keys")]])
    text="✅ <b>Пробная подписка создана!</b>\n\n"+render(
        DB_PATH,"text_trial_key",tariff=TRIAL_NAME,end_date=result['end_date'].strftime('%d.%m.%Y'),
        subscription_url=link)
    try:
        png=_subscription_qr(link)
    except Exception:
        logging.warning("Could not generate trial QR")
    else:
        try:
            await message.answer_photo(
                photo=types.BufferedInputFile(png,filename="vpn-trial.png"),
                caption=text,reply_markup=kb,parse_mode="HTML")
            return
        except TelegramBadRequest:
            logging.warning("Telegram rejected trial QR photo")
    # Known rejection or QR generation failure only. An ambiguous network
    # failure propagates rather than sending duplicate cards.
    await message.answer(text,reply_markup=kb,parse_mode="HTML")

# ============================================================
# ОБРАБОТКА ПЛАТЕЖА
# ============================================================

async def process_payment(callback, tariff_id, name, price, days, traffic_gb, ip_limit, action='new_key', subscription_id=None, back_to='back_to_tariffs', full_price_token=None, provider_selected=False, provider_intent=None):
    """Обрабатывает создание платежа"""
    from tariff_schedule import PriceChanged
    target_text = ""
    if action == "renew":
        rows = renewable_subscriptions(DB_PATH, callback.from_user.id, subscription_id) if subscription_id is not None else []
        if not rows or renewal_tariff(DB_PATH, tariff_id) != (tariff_id,name,price,days,traffic_gb,ip_limit):
            await callback.answer("Продление недоступно", show_alert=True)
            return
        target_id, end_date, target_name = rows[0]
        current,date_label,_ = expiry_presentation(end_date)
        from subscription_renewal import owned_key_names
        key_name=owned_key_names(DB_PATH,callback.from_user.id).get(target_id,"Без имени").removeprefix("user_")
        target_text = f"🔑 Продление ключа {escape(key_name)} ({'до' if current else 'истёк'} {date_label})\n"
    # Rendering a tariff never creates an invoice or reserves a discount.
    # An explicit provider button press is required even with zero balance.
    if not provider_selected and not full_price_token:
        from manual_balance_renewal import quote, expiry_token
        from customer_texts import render, Fragment
        from secrets import token_hex
        amount=kopecks(price,positive=True)
        nonce=token_hex(5)
        buttons=[]
        if action=="renew":
            expiry=expiry_token(end_date)
            suffix=f"{subscription_id}:{tariff_id}:{amount}:{days}:{expiry}:{nonce}"
            buttons.append([types.InlineKeyboardButton(text=f"💳 Оплатить {rubles(amount):.2f} ₽",callback_data="pr:"+suffix)])
            token=await asyncio.to_thread(quote,DB_PATH,callback.from_user.id,subscription_id,tariff_id,amount,days)
            if token==expiry:
                buttons.append([types.InlineKeyboardButton(text=f"💰 Оплатить с баланса {rubles(amount):.2f} ₽",callback_data="br:"+suffix)])
        else:
            buttons.append([types.InlineKeyboardButton(text=f"💳 Оплатить {rubles(amount):.2f} ₽",callback_data=f"pb:{tariff_id}:{amount}:{days}:{nonce}")])
        buttons.append([types.InlineKeyboardButton(text="⬅️ Назад",callback_data=back_to)])
        text=render(DB_PATH,"text_checkout",tariff=name,target_line=Fragment(target_text),
            price=f"{price:.2f} ₽",checkout_details=Fragment(""),duration_days=days,
            payment_instruction="Выберите способ оплаты:")
        await render_screen(callback.message,text,reply_markup=types.InlineKeyboardMarkup(inline_keyboard=buttons),parse_mode="HTML")
        await callback.answer()
        return
    try:
        username = (await callback.bot.get_me()).username
        if not username:
            raise RuntimeError("Telegram bot username unavailable")
        from payment_provider import get_yookassa_client
        provider=await asyncio.to_thread(get_yookassa_client,DB_PATH)
        checkout = await asyncio.to_thread(
            create_checkout, DB_PATH, provider, request_key(callback.bot.id, full_price_token or provider_intent or callback.id),
            callback.from_user.id, tariff_id, name, price, username,
            action=action, subscription_id=subscription_id, full_price_token=full_price_token)
        amount, discount, url = checkout
        buttons = []
        if url:
            buttons.append([types.InlineKeyboardButton(text=f"💳 Оплатить {rubles(amount):.2f} ₽",url=url)])
        elif discount:
            buttons.append([types.InlineKeyboardButton(text="🔄 Проверить счёт",callback_data="promo_pending")])
        buttons.append([types.InlineKeyboardButton(text="⬅️ Назад",callback_data=back_to)])
        kb = types.InlineKeyboardMarkup(inline_keyboard=buttons)
        from customer_texts import render, Fragment
        details = ""
        if full_price_token:
            details += "\nНовый счёт без скидки. Отложенный счёт остаётся действующим до отмены ЮKassa."
        if discount:
            details += f" → <b>{rubles(amount):.2f} ₽</b> (скидка {rubles(discount):.2f} ₽)"
            details += "\nПромокод зарезервирован до подтверждения или отмены оплаты."
        instruction = "Нажмите кнопку для оплаты:" if url else "Ссылка недоступна. Проверьте счёт или обратитесь в поддержку."
        text = render(DB_PATH,"text_checkout",tariff=name,target_line=Fragment(target_text),
                      price=f"{price:.2f} ₽",checkout_details=Fragment(details),duration_days=days,
                      payment_instruction=instruction)
        await render_screen(callback.message,text,reply_markup=kb,parse_mode="HTML",
                            checkout_payment_id=getattr(checkout,"payment_id",None) if url else None)
    except ReservationBusy:
        token=await asyncio.to_thread(prepare_full_price,DB_PATH,callback.from_user.id,
                                      tariff_id,price,action,subscription_id)
        buttons=[]
        if token:
            text=(f"📋 <b>{escape(name)}</b>\n"+target_text
                  + f"💰 <b>{price:.2f} ₽</b> без скидки\n\n"
                  "Скидка остаётся в отложенном счёте. Старую ссылку всё ещё можно оплатить; "
                  "если оплатить оба счёта, будут обработаны обе покупки.\n\n"
                  "Создать отдельный счёт за полную стоимость?")
            buttons.append([types.InlineKeyboardButton(text=f"✅ Подтвердить {price:.2f} ₽ без скидки",
                callback_data=f"promo_full_{token}")])
        else:
            text="У вас уже есть счёт с зарезервированной скидкой. Проверьте его или отложите, чтобы выбрать другой тариф."
        buttons.append([types.InlineKeyboardButton(text="🔄 Проверить ожидающий счёт",callback_data="promo_pending")])
        buttons.append([types.InlineKeyboardButton(text="⬅️ Назад",callback_data=back_to)])
        await render_screen(callback.message,text,reply_markup=types.InlineKeyboardMarkup(inline_keyboard=buttons),parse_mode="HTML")
    except PriceChanged:
        await callback.answer("Цена тарифа изменилась. Откройте список тарифов заново.",show_alert=True)
        return
    except ZeroPayable:
        await callback.answer("Нулевая сумма не поддерживается. Обратитесь в поддержку.",show_alert=True)
        return
    except Exception as exc:
        logging.error("Checkout requires review: %s",type(exc).__name__)
        kb=types.InlineKeyboardMarkup(inline_keyboard=[
            [types.InlineKeyboardButton(text="🔄 Проверить ожидающий счёт",callback_data="promo_pending")],
            [types.InlineKeyboardButton(text="⬅️ Назад",callback_data=back_to)]])
        await render_screen(callback.message,"Не удалось подтвердить создание счёта. Проверьте ожидающий счёт или обратитесь в поддержку.",reply_markup=kb)
    await callback.answer()


def current_checkout_button(callback):
    """Require the action to be displayed on the current bot screen."""
    message=callback.message
    if not is_current_screen(message,getattr(message,"message_id",None)):
        return False
    markup=getattr(message,"reply_markup",None)
    return any(b.callback_data==callback.data for row in getattr(markup,"inline_keyboard",[]) for b in row)


@router.callback_query(F.data.startswith("pr:") | F.data.startswith("br:") | F.data.startswith("pb:"))
async def select_renewal_payment(callback: types.CallbackQuery):
    from manual_balance_renewal import candidate, pay, expiry_token
    if not current_checkout_button(callback):
        await callback.answer("Выберите тариф заново.",show_alert=True)
        return
    try:
        parts=callback.data.split(":")
        method=parts[0]
        if method=="pb":
            _,tid,amount,days,nonce=parts
            tid,amount,days=map(int,(tid,amount,days))
            sid=None
        elif method in ("pr","br"):
            _,sid,tid,amount,days,token,nonce=parts
            sid,tid,amount,days=map(int,(sid,tid,amount,days))
            rows=renewable_subscriptions(DB_PATH,callback.from_user.id,sid)
            if not rows or expiry_token(rows[0][1])!=token:
                raise ValueError("Subscription changed")
        else:
            raise ValueError("Invalid payment method")
        tariff=renewal_tariff(DB_PATH,tid)
        if not tariff or kopecks(tariff[2])!=amount or tariff[3]!=days:
            raise ValueError("Price changed")
        if method=="br":
            await asyncio.to_thread(candidate,DB_PATH,callback.from_user.id,sid,tid,amount,days,token)
    except (ValueError,TypeError,sqlite3.Error):
        await callback.answer("Условия оплаты изменились. Выберите тариф заново.",show_alert=True)
        return
    if method in ("pr","pb"):
        # The same displayed button maps to one provider idempotency key.
        intent=f"{callback.from_user.id}:{callback.data}"
        await process_payment(callback,*tariff,action="renew" if sid else "new_key",subscription_id=sid,
            back_to=f"renew_from_key_{sid}" if sid else "back_to_tariffs",provider_selected=True,provider_intent=intent)
        return
    await callback.answer("Проверяем оплату с баланса")
    from xui_client import XUIClient
    from subscription_renewal import owned_key_names,display_key_name
    try:
        end=await asyncio.to_thread(pay,DB_PATH,callback.from_user.id,sid,tid,amount,days,token,XUIClient)
    except Exception as exc:
        logging.warning("Balance renewal not confirmed: %s",type(exc).__name__)
        await render_screen(callback.message,
            "Продление не подтверждено. Проверьте баланс и срок ключа; при необходимости обратитесь в поддержку. Повторно не оплачивайте до сверки.",
            reply_markup=get_back_keyboard_for_renewal(sid))
        return
    name=display_key_name(owned_key_names(DB_PATH,callback.from_user.id).get(sid))
    await render_screen(callback.message,
        f"✅ <b>Ключ продлён!</b>\n\nКлюч: {escape(name)}\nСписано с баланса: {rubles(amount):.2f} ₽\n"
        f"Новый срок: {end:%d.%m.%Y}",
        parse_mode="HTML",reply_markup=get_back_keyboard_for_renewal(sid))


def get_back_keyboard_for_renewal(sid):
    return types.InlineKeyboardMarkup(inline_keyboard=[
        [types.InlineKeyboardButton(text="⬅️ К ключу",callback_data=f"key_{sid}")]])


@router.callback_query(F.data.startswith("promo_full_"))
async def confirm_full_price(callback: types.CallbackQuery):
    token=callback.data.removeprefix("promo_full_")
    if not current_checkout_button(callback):
        await callback.answer("Выберите тариф заново.",show_alert=True)
        return
    details=await asyncio.to_thread(full_price_details,DB_PATH,token,callback.from_user.id)
    if not details:
        await callback.answer("Подтверждение устарело. Выберите тариф заново.",show_alert=True)
        return
    tariff=renewal_tariff(DB_PATH,details["tariff_id"])
    if not tariff or kopecks(tariff[2])!=details["original_kopecks"]:
        await callback.answer("Тариф или стоимость изменились. Выберите заново.",show_alert=True)
        return
    subscription_id=details["subscription_id"]
    await process_payment(callback,*tariff,action=details["action"],subscription_id=subscription_id,
        back_to=f"renew_from_key_{subscription_id}" if subscription_id else "back_to_tariffs",
        full_price_token=token)


@router.callback_query(F.data.startswith("promo_archive_") | F.data.startswith("promo_restore_"))
async def change_promo_archive(callback: types.CallbackQuery):
    if not current_checkout_button(callback):
        await callback.answer("Откройте ожидающий счёт заново.",show_alert=True)
        return
    try:
        order_id=int(callback.data.rsplit("_",1)[1])
        archived=callback.data.startswith("promo_archive_")
    except ValueError:
        await callback.answer("Некорректный счёт.",show_alert=True)
        return
    if not await asyncio.to_thread(set_archived,DB_PATH,callback.from_user.id,order_id,archived):
        await callback.answer("Состояние счёта изменилось. Проверьте статус.",show_alert=True)
        return
    await promo_pending(callback)


@router.callback_query(F.data == "promo_pending")
async def promo_pending(callback: types.CallbackQuery):
    checkout=None
    try:
        from payment_provider import get_yookassa_client
        provider=await asyncio.to_thread(get_yookassa_client,DB_PATH)
        checkout=await asyncio.to_thread(check_open_checkout,DB_PATH,provider,callback.from_user.id)
        status,amount,url=checkout
    except Exception as exc:
        logging.warning("Discount checkout lookup failed: %s",type(exc).__name__)
        status,amount,url="review",None,None
    texts={
        "none":"Нет ожидающего счёта со скидкой.",
        "pending":"Счёт ожидает оплаты. Скидка зарезервирована.",
        "canceled":"ЮKassa подтвердила отмену. Резерв скидки снят; действующий промокод снова доступен.",
        "paid":"Оплата подтверждена ЮKassa. Ожидается обработка платежа.",
        "review":"Статус счёта требует сверки. Скидка не списана повторно. Обратитесь в поддержку.",
    }
    text=texts[status]
    buttons=[]
    if amount is not None:
        text+=f"\nСумма: {rubles(amount):.2f} ₽"
    if status=="pending":
        info=await asyncio.to_thread(archive_info,DB_PATH,callback.from_user.id)
        if info and info["archived"]:
            text+="\n\nСчёт отложен. Скидка остаётся в резерве, старая платёжная ссылка не отменена. Можно выбрать другой тариф без скидки."
            buttons.append([types.InlineKeyboardButton(text="↩️ Вернуть счёт к оплате",callback_data=f"promo_restore_{info['order_id']}")])
        else:
            if url:
                buttons.append([types.InlineKeyboardButton(text="💳 Оплатить",url=url)])
            if info:
                text+="\n\nМожно отложить счёт, но это не отменит платёжную ссылку и не освободит скидку."
                buttons.append([types.InlineKeyboardButton(text="📁 Отложить счёт",callback_data=f"promo_archive_{info['order_id']}")])
    if status in ("pending","paid","review"):
        buttons.append([types.InlineKeyboardButton(text="🔄 Обновить статус",callback_data="promo_pending")])
    buttons.append([types.InlineKeyboardButton(text="⬅️ Назад",callback_data="promo_achievements")])
    has_link=any(getattr(button,"url",None) for row in buttons for button in row)
    await render_screen(callback.message,text,reply_markup=types.InlineKeyboardMarkup(inline_keyboard=buttons),
                        checkout_payment_id=getattr(checkout,"payment_id",None) if has_link else None)
    await callback.answer()

# ============================================================
# ПРОДЛЕНИЕ (ПРЯМОЙ ВЫЗОВ)
# ============================================================

@router.callback_query(F.data.regexp(r"^renew_[0-9]+_[0-9]+$"))
async def handle_renew(callback: types.CallbackQuery):
    """Legacy explicit-ID buttons; never infer a target."""
    tariff_id,subscription_id=map(int,callback.data.split("_")[1:])
    tariff=renewal_tariff(DB_PATH,tariff_id)
    if not tariff or not renewable_subscriptions(DB_PATH,callback.from_user.id,subscription_id):
        await callback.answer("Продление недоступно",show_alert=True)
        return
    await process_payment(callback,*tariff,action="renew",subscription_id=subscription_id,
                          back_to=f"renew_from_key_{subscription_id}")


# ============================================================
# НАВИГАЦИЯ
# ============================================================

@router.callback_query(F.data == "back_to_tariffs")
async def back_to_tariffs(callback: types.CallbackQuery):
    """Возврат к списку тарифов"""
    from customer_texts import render
    await render_screen(callback.message,
        render(DB_PATH,"text_choose_tariff"),
        reply_markup=get_tariffs_keyboard(telegram_id=callback.from_user.id),
        parse_mode="HTML"
    )
    await callback.answer()

@router.callback_query(F.data == "back_to_renew_select")
async def back_to_renew_select(callback: types.CallbackQuery):
    """Возврат к выбору ключа для продления"""
    await render_screen(callback.message, 
        "Выберите тариф, затем подписку для продления:",
        reply_markup=get_tariffs_keyboard(telegram_id=callback.from_user.id),
        parse_mode="HTML"
    )
    await callback.answer()
