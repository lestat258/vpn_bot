from runtime_config import DB_PATH
from admin_form_navigation import begin as form_begin, step as form_step, retry as form_retry, finish as form_finish
from admin_form_navigation import SKIP_TOKEN, private_admin, callback_is_current
from screen_navigation import render_screen
import asyncio
from catalog_admin import list_tariffs,tariff_snapshot,create_tariff,update_tariff,archive_tariff
from html import escape
import logging
import sqlite3
from aiogram import types, F
from aiogram.fsm.context import FSMContext
from states import AddTariff, EditTariff
from .admin_registry import ADMIN_ID, router, extend_temp


# ============================================================
# АДМИН: ТАРИФЫ
# ============================================================

@router.callback_query(F.data == "admin_tariffs")
async def admin_tariffs(callback: types.CallbackQuery):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("⛔ Доступ запрещён")
        return
    tariffs=await asyncio.to_thread(list_tariffs,DB_PATH,include_visibility=True)
    from tariff_device_limits import catalog_map,label
    limits=await asyncio.to_thread(catalog_map,DB_PATH,tariffs)
    text = "📦 <b>Тарифы:</b>\n\n"
    for t in tariffs:
        status = "✅" if t[6] else "❌"
        tr = f"{t[4]:.0f} ГБ" if t[4] else "∞"
        scope_label={"campaign":" · только акции","manual":" · ручная выдача"}.get(t[7],"")
        text += f"{status} <b>{escape(t[1])}</b>{scope_label} — {t[2]:.2f}₽ / {t[3]}дн / {tr} / Устройства: {label(limits[t[0]])}\n"
    kb = types.InlineKeyboardMarkup(inline_keyboard=[
        [types.InlineKeyboardButton(text="➕ Добавить тариф", callback_data="admin_add_tariff")],
        [types.InlineKeyboardButton(text="✏️ Редактировать тариф", callback_data="admin_edit_tariff")],
        [types.InlineKeyboardButton(text="Снять тариф с продажи", callback_data="admin_delete_tariff")],
        [types.InlineKeyboardButton(text="⬅️ Назад", callback_data="admin_settings_menu")]
    ])
    await render_screen(callback.message,text,reply_markup=kb,parse_mode="HTML")
    await callback.answer()


def tariff_number(text, *, field):
    from catalog_admin import tariff_field
    return tariff_field(field,text)


@router.callback_query(F.data == "admin_add_tariff")
async def admin_add_tariff_start(callback: types.CallbackQuery, state: FSMContext):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("⛔ Доступ запрещён")
        return
    extend_temp.pop(callback.from_user.id,None)
    await form_begin(callback,state,AddTariff.name,"Название тарифа:")


@router.message(AddTariff.name)
async def tariff_name(message: types.Message, state: FSMContext):
    from catalog_admin import tariff_field
    try:
        name=tariff_field("name",message.text)
    except ValueError as exc:
        await form_retry(message,state,str(exc))
        return
    await form_step(message,state,AddTariff.price,"Цена (₽):",name=name)


@router.message(AddTariff.price)
async def tariff_price(message: types.Message, state: FSMContext):
    try:
        price=tariff_number(message.text,field="price")
    except (ValueError,TypeError,OverflowError):
        await form_retry(message,state,"❌ Введите неотрицательное число.")
        return
    await form_step(message,state,AddTariff.days,"Дней:",price=price)


@router.message(AddTariff.days)
async def tariff_days(message: types.Message, state: FSMContext):
    try:
        days=tariff_number(message.text,field="days")
    except (ValueError,TypeError,OverflowError):
        await form_retry(message,state,"❌ Введите целое число больше нуля.")
        return
    await form_step(message,state,AddTariff.traffic,"Трафик (ГБ, 0=∞):",days=days)


@router.message(AddTariff.traffic)
async def tariff_traffic(message: types.Message, state: FSMContext):
    try:
        traffic=tariff_number(message.text,field="traffic")
    except (ValueError,TypeError,OverflowError):
        await form_retry(message,state,"❌ Введите неотрицательное число.")
        return
    await form_step(message,state,AddTariff.ip_limit,"Лимит IP:",traffic=traffic)


@router.message(AddTariff.ip_limit)
async def tariff_ip(message: types.Message, state: FSMContext):
    try:
        ip_limit=tariff_number(message.text,field="ip")
    except (ValueError,TypeError,OverflowError):
        await form_retry(message,state,"❌ Введите неотрицательное целое число.")
        return
    await form_step(message,state,AddTariff.device_limit,"Лимит устройств (0–100, 0 — без ограничения):",ip_limit=ip_limit)


@router.message(AddTariff.device_limit)
async def tariff_devices(message: types.Message,state: FSMContext):
    from tariff_device_limits import validate,label
    try:
        devices=validate(message.text)
    except ValueError:
        await form_retry(message,state,"Введите целое число от 0 до 100.")
        return
    data=await state.get_data()
    ip_limit=data["ip_limit"]
    try:
        await asyncio.to_thread(create_tariff,DB_PATH,data['name'],data['price'],data['days'],data['traffic'],ip_limit,device_limit=devices)
    except ValueError as exc:
        await form_finish(message,state,str(exc))
        return
    except (sqlite3.Error,OverflowError):
        logging.exception("Admin tariff insert failed")
        await form_finish(message,state,"Не удалось подтвердить создание тарифа. Проверьте список перед повтором.")
        return
    await form_finish(message,state,
        f"✅ Тариф создан!\n\n📛 Название: {escape(data['name'])}\n💰 Цена: {data['price']:.2f} ₽\n"
        f"📅 Дней: {data['days']}\n📊 Трафик: {data['traffic'] or '∞'} ГБ\n📱 Устройства: {label(devices)}")


@router.callback_query(F.data == "admin_edit_tariff")
async def admin_edit_tariff_select(callback: types.CallbackQuery, state: FSMContext):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("⛔ Доступ запрещён")
        return
    tariffs=await asyncio.to_thread(list_tariffs,DB_PATH,editable=True)
    if not tariffs:
        await callback.answer("Нет тарифов для редактирования",show_alert=True)
        return
    kb=types.InlineKeyboardMarkup(inline_keyboard=[
        [types.InlineKeyboardButton(text=f"{'✅' if t[6] else '❌'} {t[1]} — {t[2]}₽ / {t[3]} дн.",
            callback_data=f"admin_edit_tariff_select_{t[0]}")] for t in tariffs
    ]+[[types.InlineKeyboardButton(text="⬅️ Назад",callback_data="admin_tariffs")]])
    extend_temp.pop(callback.from_user.id,None)
    await form_begin(callback,state,EditTariff.tariff_id,"✏️ Выберите тариф для редактирования:",keyboard=kb)


@router.callback_query(F.data.startswith("admin_edit_tariff_select_"))
async def admin_edit_tariff_start(callback: types.CallbackQuery, state: FSMContext):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("⛔ Доступ запрещён")
        return
    try:
        tariff_id=int(callback.data.removeprefix("admin_edit_tariff_select_"))
    except ValueError:
        await callback.answer("Некорректный тариф",show_alert=True)
        return
    tariff=await asyncio.to_thread(tariff_snapshot,DB_PATH,tariff_id)
    if not tariff:
        await callback.answer("Тариф не найден. Вернитесь назад.",show_alert=True)
        return
    from manual_key_terms import is_admin_tariff
    if is_admin_tariff(tariff[1]):
        await callback.answer("Admin Tariff предназначен только для ручной выдачи.",show_alert=True)
        return
    from tariff_device_limits import read
    old_devices=await asyncio.to_thread(read,DB_PATH,tariff_id)
    await form_begin(callback,state,EditTariff.name,"Введите новое название:",fields={"tariff_id":tariff_id,"tariff":tariff,"old_device_limit":old_devices})


async def edit_tariff_field(message,state,target,prompt,field,index,*,callback=None):
    data=await state.get_data()
    try:
        value=data['tariff'][index] if callback is not None or message.text=="/skip" else tariff_number(message.text,field=field)
    except (ValueError,TypeError,OverflowError):
        await form_retry(message,state,"❌ Введите допустимое число.")
        return
    await form_step(message,state,target,prompt,callback=callback,**{field:value})


@router.message(EditTariff.name)
async def edit_tariff_name(message: types.Message, state: FSMContext, *, callback=None):
    data=await state.get_data()
    from catalog_admin import tariff_field
    try:
        name=data['tariff'][1] if callback is not None or message.text=="/skip" else tariff_field("name",message.text)
    except ValueError as exc:
        await form_retry(message,state,str(exc))
        return
    await form_step(message,state,EditTariff.price,"💰 Введите новую цену:",callback=callback,name=name)


@router.message(EditTariff.price)
async def edit_tariff_price(message: types.Message, state: FSMContext, *, callback=None):
    await edit_tariff_field(message,state,EditTariff.days,"📅 Введите новое количество дней:",
        "price",2,callback=callback)


@router.message(EditTariff.days)
async def edit_tariff_days(message: types.Message, state: FSMContext, *, callback=None):
    await edit_tariff_field(message,state,EditTariff.traffic,"📊 Введите новый трафик (ГБ, 0 = ∞):",
        "days",3,callback=callback)


@router.message(EditTariff.traffic)
async def edit_tariff_traffic(message: types.Message, state: FSMContext, *, callback=None):
    await edit_tariff_field(message,state,EditTariff.ip_limit,"📱 Введите новый лимит IP:",
        "traffic",4,callback=callback)


@router.message(EditTariff.ip_limit)
async def edit_tariff_ip_limit(message: types.Message, state: FSMContext, *, callback=None):
    data=await state.get_data()
    old=data['tariff']
    try:
        ip_limit=old[5] if callback is not None or message.text=="/skip" else tariff_number(message.text,field="ip")
    except (ValueError,TypeError,OverflowError):
        await form_retry(message,state,"❌ Введите допустимое целое число.")
        return
    await form_step(message,state,EditTariff.device_limit,"Введите новый лимит устройств (0–100):",callback=callback,ip_limit=ip_limit)


@router.message(EditTariff.device_limit)
async def edit_tariff_devices(message: types.Message,state: FSMContext,*,callback=None):
    from tariff_device_limits import validate,label
    data=await state.get_data()
    old=data["tariff"]
    ip_limit=data["ip_limit"]
    try:
        devices=validate("/skip" if callback is not None else message.text,data["old_device_limit"])
    except (ValueError,KeyError):
        await form_retry(message,state,"Введите целое число от 0 до 100.")
        return
    name,price,days,traffic=(data.get(k,old[i]) for k,i in (("name",1),("price",2),("days",3),("traffic",4)))
    try:
        name,price,days,traffic,ip_limit,_=await asyncio.to_thread(update_tariff,
            DB_PATH,data['tariff_id'],name,price,days,traffic,ip_limit,expected=old,device_limit=devices,expected_device_limit=data["old_device_limit"])
    except ValueError as exc:
        await form_finish(message,state,str(exc),callback=callback)
        return
    except (sqlite3.Error,OverflowError):
        logging.exception("Admin tariff update failed")
        await form_finish(message,state,"Не удалось подтвердить обновление тарифа. Проверьте список.",callback=callback)
        return
    await form_finish(message,state,
        f"✅ Тариф обновлён!\n\n📛 Название: {escape(name)}\n💰 Цена: {price:.2f} ₽\n"
        f"📅 Дней: {days}\n📊 Трафик: {traffic or '∞'} ГБ\n📱 Устройства: {label(devices)}",callback=callback)


@router.callback_query(F.data.startswith("admin_form_skip_"))
async def edit_tariff_skip(callback: types.CallbackQuery, state: FSMContext):
    fields=await state.get_data()
    current=await state.get_state()
    handler={
        EditTariff.name.state:edit_tariff_name,
        EditTariff.price.state:edit_tariff_price,
        EditTariff.days.state:edit_tariff_days,
        EditTariff.traffic.state:edit_tariff_traffic,
        EditTariff.ip_limit.state:edit_tariff_ip_limit,
        EditTariff.device_limit.state:edit_tariff_devices,
    }.get(current)
    if (handler is None or not private_admin(callback,ADMIN_ID)
            or not callback_is_current(callback) or callback.data!=fields.get(SKIP_TOKEN)):
        await callback.answer("Кнопка устарела.",show_alert=True)
        return
    await handler(callback.message,state,callback=callback)
    await callback.answer()


@router.callback_query(F.data == "admin_delete_tariff")
async def admin_delete_tariff_start(callback: types.CallbackQuery):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("⛔ Доступ запрещён")
        return

    tariffs=await asyncio.to_thread(list_tariffs,DB_PATH,editable=True,active_only=True)

    if not tariffs:
        await callback.answer("📭 Нет тарифов в продаже",show_alert=True)
        return

    kb = types.InlineKeyboardMarkup(inline_keyboard=[
        [types.InlineKeyboardButton(
            text=f"🗑️ {'✅' if t[6] else '❌'} {t[1]} — {t[2]}₽ / {t[3]} дн.",
            callback_data=f"admin_delete_tariff_confirm_{t[0]}"
        )] for t in tariffs
    ] + [[types.InlineKeyboardButton(text="⬅️ Назад", callback_data="admin_tariffs")]])

    await render_screen(callback.message,
        "🗑 <b>Выберите тариф для снятия с продажи:</b>",
        reply_markup=kb,
        parse_mode="HTML"
    )
    await callback.answer()

@router.callback_query(F.data.startswith("admin_delete_tariff_confirm_"))
async def admin_delete_tariff_confirm(callback: types.CallbackQuery):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("⛔ Доступ запрещён")
        return

    tariff_id = int(callback.data.replace("admin_delete_tariff_confirm_", ""))

    tariff=await asyncio.to_thread(tariff_snapshot,DB_PATH,tariff_id)
    if not tariff or not tariff[6] or tariff[1].strip().lower()=="admin tariff":
        await callback.answer("❌ Тариф не найден",show_alert=True)
        return

    kb = types.InlineKeyboardMarkup(inline_keyboard=[
        [types.InlineKeyboardButton(text="Да, снять с продажи", callback_data=f"admin_delete_tariff_execute_{tariff_id}")],
        [types.InlineKeyboardButton(text="⬅️ Назад", callback_data="admin_tariffs")]
    ])

    await render_screen(callback.message,
        f"⚠️ <b>Снятие тарифа с продажи</b>\n\n"
        f"📦 Тариф: {escape(tariff[1])}\n\n"
        f"<b>ВНИМАНИЕ!</b> После снятия с продажи оформленные заказы и подписки сохранятся.\n\n"
        f"Вы уверены?",
        reply_markup=kb,
        parse_mode="HTML"
    )
    await callback.answer()

@router.callback_query(F.data.startswith("admin_delete_tariff_execute_"))
async def admin_delete_tariff_execute(callback: types.CallbackQuery):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("⛔ Доступ запрещён")
        return

    tariff_id = int(callback.data.replace("admin_delete_tariff_execute_", ""))

    try:
        await asyncio.to_thread(archive_tariff,DB_PATH,tariff_id)
    except ValueError as exc:
        await callback.answer(str(exc),show_alert=True)
        return
    await callback.answer("Тариф снят с продажи",show_alert=True)
    await admin_tariffs(callback)
