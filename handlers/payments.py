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
from utils import has_used_trial, get_tariff_by_id
from referral import referral_manager


ADMIN_ID = int(get_setting('admin_id') or 0)

router = Router()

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

    tariff = get_tariff_by_id(tariff_id, public_only=True)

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

    tariff = get_tariff_by_id(tariff_id, public_only=True)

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
        from vpn_issue_journal import trial_device_limit
        devices=await asyncio.to_thread(trial_device_limit,DB_PATH,owner,tariff_id)
        result=await vpn_service.create_subscription(
            telegram_id=owner,tariff_id=tariff_id,days=TRIAL_TERMS[1],
            traffic_gb=TRIAL_TERMS[2],ip_limit=TRIAL_TERMS[3],allow_additional_key=True,
            **({"device_limit":devices} if devices is not None else {}))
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
    from date_display import display_subscription_expiry
    from tariff_device_limits import label as device_limit_label
    text="✅ <b>Пробная подписка создана!</b>\n\n"+render(
        DB_PATH,"text_trial_key",tariff=TRIAL_NAME,end_date=display_subscription_expiry(DB_PATH,result.get("subscription_id"),result["end_date"]),
        subscription_url=link,device_limit=device_limit_label(result.get("device_limit")))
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

async def process_payment(callback, tariff_id, name, price, days, traffic_gb, ip_limit, action='new_key', subscription_id=None, back_to='back_to_tariffs', full_price_token=None):
    """Обрабатывает создание платежа"""
    from tariff_schedule import PriceChanged
    from promo_checkout import DeferredRenewalCheckout, RenewalUnavailable
    from marketing_checkout import CampaignBusy
    from payment_ledger import waiting_renewal, WAITING_RENEWAL_TEXT
    target_text = ""
    if action == "renew":
        if await asyncio.to_thread(waiting_renewal,DB_PATH,callback.from_user.id,subscription_id):
            await callback.answer(WAITING_RENEWAL_TEXT,show_alert=True)
            return
        rows = renewable_subscriptions(DB_PATH, callback.from_user.id, subscription_id) if subscription_id is not None else []
        if not rows or renewal_tariff(DB_PATH, tariff_id) != (tariff_id,name,price,days,traffic_gb,ip_limit):
            await callback.answer("Продление недоступно", show_alert=True)
            return
        target_id, end_date, target_name = rows[0]
        current,date_label,_ = expiry_presentation(end_date)
        from subscription_renewal import owned_key_names
        key_name=owned_key_names(DB_PATH,callback.from_user.id).get(target_id,"Без имени").removeprefix("user_")
        target_text = f"🔑 Продление ключа {escape(key_name)} ({'до' if current else 'истёк'} {date_label})\n"
    try:
        username = (await callback.bot.get_me()).username
        if not username:
            raise RuntimeError("Telegram bot username unavailable")
        from payment_provider import get_yookassa_client
        provider=await asyncio.to_thread(get_yookassa_client,DB_PATH)
        checkout = await asyncio.to_thread(
            create_checkout, DB_PATH, provider, request_key(callback.bot.id, full_price_token or callback.id),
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
    except DeferredRenewalCheckout:
        await callback.answer(WAITING_RENEWAL_TEXT,show_alert=True)
        return
    except RenewalUnavailable:
        await callback.answer("Продление временно недоступно. Счёт не создан. Попробуйте позже или обратитесь в поддержку.",show_alert=True)
        return
    except CampaignBusy:
        await render_screen(callback.message,"У вас есть незавершённый акционный счёт. Проверьте его перед новой покупкой.",
            reply_markup=types.InlineKeyboardMarkup(inline_keyboard=[
                [types.InlineKeyboardButton(text="Проверить акционный счёт",callback_data="campaign_check")],
                [types.InlineKeyboardButton(text="⬅️ Назад",callback_data=back_to)]]))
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


# Campaign purchase is explicit: ordinary tariff buttons and automatic
# ordinary renewal never applies marketing terms or consumes a saved promo code.
def _campaign_buttons(*,offer=None,url=None,amount=None,pending=False):
    from admin_number_format import display_money
    rows=[]
    if offer and offer.get("available"):
        label=(f"🎁 −{offer['discount_percent']}% · {offer['paid_days']} дн. за {display_money(rubles(offer['price_kopecks']))} ₽"
               if offer.get("discount_percent") else f"🎁 {offer['paid_days']} + {offer['bonus_days']} дн. за {display_money(rubles(offer['price_kopecks']))} ₽")
        rows.append([types.InlineKeyboardButton(text="Купить новый ключ" if offer.get("allow_renewals") else label,
            callback_data=f"campaign_buy_{offer['source_code']}_{offer['tag']}")])
        if offer.get("allow_renewals"):
            rows.append([types.InlineKeyboardButton(text="🔄 Продлить действующий ключ",
                callback_data=f"campaign_renew_{offer['source_code']}_{offer['tag']}")])
    if url:
        rows.append([types.InlineKeyboardButton(text=f"💳 Оплатить {display_money(rubles(amount))} ₽",url=url)])
    if pending:
        rows.append([types.InlineKeyboardButton(text="Проверить акционный счёт",callback_data="campaign_check")])
    if offer and offer.get("promo_open"):
        rows.append([types.InlineKeyboardButton(text="Проверить счёт с промокодом",callback_data="promo_pending")])
    if offer and offer.get("previous_count"):
        rows.append([types.InlineKeyboardButton(text="Проверить предыдущие счета",callback_data=f"campaign_previous_{offer['source_code']}")])
    rows.append([types.InlineKeyboardButton(text="⬅️ В главное меню",callback_data="back_to_main")])
    return types.InlineKeyboardMarkup(inline_keyboard=rows)


async def show_campaign_offer(message,code,*,callback=None):
    from admin_number_format import display_money
    owner=callback.from_user.id if callback is not None else message.from_user.id
    from marketing_checkout import visit
    from screen_navigation import render_command
    from manual_key_terms import limit_label
    from tariff_device_limits import label as device_limit_label
    try:
        offer=await asyncio.to_thread(visit,DB_PATH,code,owner)
        if offer["available"]:
            from marketing_schema import percent,list_price
            discount=percent(offer)
            terms=(f"Срок: {offer['paid_days']} дн.\nОбычная цена: {display_money(rubles(list_price(offer)))} ₽\n"
                   f"Скидка: {discount}% · Экономия: {display_money(rubles(list_price(offer)-offer['price_kopecks']))} ₽\n"
                   if discount else f"Оплаченный период: {offer['paid_days']} дн.\nПодарочный период: +{offer['bonus_days']} дн.\n")
            description=escape(offer["description"].strip())
            description_block=description+"\n\n" if description else ""
            text=(f"🎁 <b>{escape(offer['title'])}</b>\n\n"
                  f"{description_block}"
                  f"Тариф: {escape(offer['name'])}\n"
                  f"{terms}"
                  f"<b>Итого: {offer['paid_days']+offer['bonus_days']} дней за {display_money(rubles(offer['price_kopecks']))} ₽</b>\n"
                  f"Трафик: {limit_label(offer['traffic_gb'],' ГБ')}\n"
                  f"Лимит устройств: {device_limit_label(offer.get('device_limit'))}\n\n"
                  +("Акция на покупку или продление ключа. " if offer.get("allow_renewals") else "Акция на новый отдельный ключ. ")
                  +"Одно участие. Промокоды не суммируются; ваши сохранённые промокоды не расходуются.\n\n"
                  "Для покупки по акции нажмите кнопку именно под этим сообщением. Кнопка «Купить ключ» в главном меню открывает обычные тарифы.")
            if offer.get("previous_count"):
                text+="\n\n⚠️ У вас есть неоплаченные обычные счета. Они не входят в акцию и не отменяются автоматически. Оплачивайте только выбранный счёт: если оплатить оба, будут исполнены обе покупки."
        else:
            text=escape(offer["reason"])
    except Exception as exc:
        logging.warning("Campaign offer unavailable: %s",type(exc).__name__)
        offer={"available":False,"open":False}
        text="Не удалось проверить условия акции. Попробуйте позже."
    markup=_campaign_buttons(offer=offer,pending=offer.get("open",False))
    if callback is not None:
        from screen_navigation import render_screen
        await render_screen(message,text,campaign_caption=True,reply_markup=markup,parse_mode="HTML",disable_web_page_preview=True)
    else:
        await render_command(message,text,keyboard=get_main_keyboard(owner),reply_markup=markup,
            parse_mode="HTML",disable_web_page_preview=True,force_new=True)


@router.callback_query(F.data.startswith("campaign_open_"))
async def campaign_open_notice(callback:types.CallbackQuery):
    # Middleware checks private chat, sender and the displayed read-only button.
    from callback_navigation import campaign_notice
    if not campaign_notice(callback.message,callback.data):
        await callback.answer("Откройте актуальную ссылку акции.",show_alert=True)
        return
    await callback.answer()
    await show_campaign_offer(callback.message,callback.data.removeprefix("campaign_open_"),callback=callback)


def _campaign_current(callback):
    message=callback.message
    chat=getattr(message,"chat",None)
    return (getattr(chat,"type",None)=="private" and getattr(chat,"id",None)==callback.from_user.id
            and is_current_screen(message,getattr(message,"message_id",None)))


@router.callback_query(F.data.startswith("campaign_renew_"))
async def campaign_renew_select(callback:types.CallbackQuery):
    from marketing_checkout import visit
    from subscription_renewal import owned_key_names,key_button_label
    if not _campaign_current(callback):
        await callback.answer("Откройте актуальную ссылку акции.",show_alert=True)
        return
    try:
        code,tag=callback.data.removeprefix("campaign_renew_").rsplit("_",1)
        owner=callback.from_user.id
        offer=await asyncio.to_thread(visit,DB_PATH,code,owner)
        if not offer["available"] or not offer.get("allow_renewals") or offer["tag"]!=tag:
            raise ValueError("Offer changed")
        keys=await asyncio.to_thread(renewable_subscriptions,DB_PATH,owner)
        names=await asyncio.to_thread(owned_key_names,DB_PATH,owner)
        rows=[[types.InlineKeyboardButton(text=key_button_label(names.get(sid),end),
                callback_data=f"cr_{code}_{tag}_{sid:x}")] for sid,end,_ in keys if 0<sid<2**63]
        rows.extend(_campaign_buttons(offer=offer).inline_keyboard)
        await render_screen(callback.message,"Выберите ключ для акционного продления." if keys else
            "Нет доступных для продления ключей. Можно купить новый ключ.",
            campaign_caption=True,reply_markup=types.InlineKeyboardMarkup(inline_keyboard=rows))
        await callback.answer()
    except Exception as exc:
        logging.warning("Campaign renewal selection unavailable: %s",type(exc).__name__)
        await callback.answer("Не удалось открыть список ключей. Откройте ссылку акции заново.",show_alert=True)


@router.callback_query(F.data.startswith("cr_"))
@router.callback_query(F.data.startswith("campaign_buy_"))
async def campaign_buy(callback:types.CallbackQuery):
    from admin_number_format import display_money
    from marketing_checkout import create_checkout as create_campaign_checkout,CampaignBusy,CampaignConflict
    from payment_provider import get_yookassa_client
    if not _campaign_current(callback):
        await callback.answer("Откройте актуальную ссылку акции.",show_alert=True)
        return
    try:
        subscription_id=None
        if callback.data.startswith("cr_"):
            code,tag,encoded=callback.data.removeprefix("cr_").rsplit("_",2)
            subscription_id=int(encoded,16)
            if not 0<subscription_id<2**63:
                raise ValueError("Invalid key")
        else:
            code,tag=callback.data.removeprefix("campaign_buy_").rsplit("_",1)
    except ValueError:
        await callback.answer("Некорректная ссылка.",show_alert=True)
        return
    await callback.answer("Проверяем условия акции")
    try:
        username=(await callback.bot.get_me()).username
        provider=await asyncio.to_thread(get_yookassa_client,DB_PATH)
        row,pid,url=await asyncio.to_thread(create_campaign_checkout,DB_PATH,provider,
            request_key(callback.bot.id,callback.id),callback.from_user.id,code,tag,username,subscription_id=subscription_id)
        from marketing_schema import percent,list_price
        discount=percent(row)
        terms=(f"Срок: {row['paid_days']} дн.\nОбычная цена: {display_money(rubles(list_price(row)))} ₽\n"
               f"Скидка: {discount}% · Экономия: {display_money(rubles(list_price(row)-row['price_kopecks']))} ₽\n"
               if discount else f"Оплаченный период: {row['paid_days']} дн.\nПодарочный период: +{row['bonus_days']} дн.\n")
        text=(f"🎁 <b>Акционный счёт</b>\n\n"
              f"{terms}"
              f"<b>Итого: {row['paid_days']+row['bonus_days']} дней за {display_money(rubles(row['price_kopecks']))} ₽</b>\n"
              +("Продление выбранного ключа.\n\n" if subscription_id is not None else "Новый отдельный ключ.\n\n")
              +"Место в акции зарезервировано до подтверждения оплаты или отмены счёта ЮKassa. "
              "Условия сохраняются, даже если акция завершится.")
        await render_screen(callback.message,text,campaign_caption=True,
            reply_markup=_campaign_buttons(url=url,amount=row["price_kopecks"],pending=True),
            parse_mode="HTML",checkout_payment_id=pid if url else None)
    except (CampaignBusy,CampaignConflict) as exc:
        await render_screen(callback.message,escape(str(exc)),campaign_caption=True,
            reply_markup=_campaign_buttons(pending=True),parse_mode="HTML")
    except Exception as exc:
        logging.warning("Campaign checkout requires review: %s",type(exc).__name__)
        await render_screen(callback.message,"Не удалось подтвердить создание счёта. Проверьте его; повторная выдача не выполняется.",campaign_caption=True,
            reply_markup=_campaign_buttons(pending=True))


@router.callback_query(F.data == "campaign_check")
async def campaign_check(callback:types.CallbackQuery):
    from marketing_checkout import check_open
    from payment_provider import get_yookassa_client
    if not _campaign_current(callback):
        await callback.answer("Откройте актуальный раздел.",show_alert=True)
        return
    await callback.answer("Проверяем счёт")
    try:
        provider=await asyncio.to_thread(get_yookassa_client,DB_PATH)
        state,amount,url=await asyncio.to_thread(check_open,DB_PATH,provider,callback.from_user.id)
    except Exception as exc:
        logging.warning("Campaign payment check unavailable: %s",type(exc).__name__)
        state,amount,url="review",None,None
    text={"none":"Незавершённых акционных счетов нет. Для нового участия откройте ссылку акции.",
          "pending":"Счёт ожидает оплаты.",
          "paid":"ЮKassa подтвердила оплату. Повторно платить не нужно. Дождитесь исполнения заказа.",
          "canceled":"Отмена счёта подтверждена. Если акция ещё действует, откройте её ссылку заново.",
          "review":"Не удалось однозначно подтвердить состояние счёта. Обратитесь в поддержку."}[state]
    await render_screen(callback.message,text,campaign_caption=True,
        reply_markup=_campaign_buttons(url=url,amount=amount,pending=state in ("pending","paid","review")))


@router.callback_query(F.data.startswith("campaign_previous_"))
async def campaign_previous(callback:types.CallbackQuery):
    from marketing_checkout import check_previous
    from payment_provider import get_yookassa_client
    import re
    code=callback.data.removeprefix("campaign_previous_")
    if not _campaign_current(callback) or not re.fullmatch(r"m_[a-f0-9]{24}",code):
        await callback.answer("Откройте актуальную ссылку акции.",show_alert=True)
        return
    await callback.answer("Проверяем предыдущие счета")
    try:
        provider=await asyncio.to_thread(get_yookassa_client,DB_PATH)
        rows=await asyncio.to_thread(check_previous,DB_PATH,callback.from_user.id,provider)
        labels={"pending":"Ожидает оплаты","canceled":"Отмена подтверждена",
            "paid":"Оплачен, ожидает исполнения","waiting_for_capture":"Ожидает подтверждения",
            "review":"Требуется сверка"}
        text="Предыдущие счета:\n"+"\n".join(f"№{ident}: {labels.get(state,'Требуется сверка')}" for ident,state in rows) if rows else "Нет доступных для проверки неоплаченных счетов."
        username=(await callback.bot.get_me()).username
        if not isinstance(username,str) or not re.fullmatch(r"[A-Za-z0-9_]{5,32}",username):
            raise ValueError("Bot identity unavailable")
        buttons=_campaign_buttons().inline_keyboard
        buttons.insert(0,[types.InlineKeyboardButton(text="Вернуться к акции",callback_data=f"campaign_open_{code}")])
    except Exception as exc:
        logging.warning("Previous checkout lookup failed: %s",type(exc).__name__)
        text="Не удалось проверить предыдущие счета. Обратитесь в поддержку."
        buttons=_campaign_buttons().inline_keyboard
    await render_screen(callback.message,text,campaign_caption=True,reply_markup=types.InlineKeyboardMarkup(inline_keyboard=buttons))
