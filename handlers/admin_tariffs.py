from runtime_config import DB_PATH
from admin_form_navigation import begin as form_begin, step as form_step, retry as form_retry, finish as form_finish
from screen_navigation import render_screen
from contextlib import closing
from html import escape
import math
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
    with closing(sqlite3.connect(DB_PATH)) as conn:
        tariffs = conn.execute('SELECT id, name, price_rub, duration_days, traffic_gb, ip_limit, is_active FROM tariffs').fetchall()
    text = "📦 <b>Тарифы:</b>\n\n"
    for t in tariffs:
        status = "✅" if t[6] else "❌"
        tr = f"{t[4]:.0f} ГБ" if t[4] else "∞"
        text += f"{status} <b>{escape(t[1])}</b> — {t[2]:.2f}₽ / {t[3]}дн / {tr} / IP:{t[5]}\n"
    kb = types.InlineKeyboardMarkup(inline_keyboard=[
        [types.InlineKeyboardButton(text="➕ Добавить тариф", callback_data="admin_add_tariff")],
        [types.InlineKeyboardButton(text="✏️ Редактировать тариф", callback_data="admin_edit_tariff")],
        [types.InlineKeyboardButton(text="Снять тариф с продажи", callback_data="admin_delete_tariff")],
        [types.InlineKeyboardButton(text="⬅️ Назад", callback_data="admin_settings_menu")]
    ])
    await render_screen(callback.message,text,reply_markup=kb,parse_mode="HTML")
    await callback.answer()


def tariff_number(text, *, integer=False, minimum=0):
    value = int(text) if integer else float(text)
    if not math.isfinite(value) or value < minimum:
        raise ValueError("Invalid tariff value")
    return value


@router.callback_query(F.data == "admin_add_tariff")
async def admin_add_tariff_start(callback: types.CallbackQuery, state: FSMContext):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("⛔ Доступ запрещён")
        return
    extend_temp.pop(callback.from_user.id,None)
    await form_begin(callback,state,AddTariff.name,"Название тарифа:")


@router.message(AddTariff.name)
async def tariff_name(message: types.Message, state: FSMContext):
    await form_step(message,state,AddTariff.price,"Цена (₽):",name=message.text.strip())


@router.message(AddTariff.price)
async def tariff_price(message: types.Message, state: FSMContext):
    try:
        price=tariff_number(message.text)
    except (ValueError,TypeError,OverflowError):
        await form_retry(message,state,"❌ Введите неотрицательное число.")
        return
    await form_step(message,state,AddTariff.days,"Дней:",price=price)


@router.message(AddTariff.days)
async def tariff_days(message: types.Message, state: FSMContext):
    try:
        days=tariff_number(message.text,integer=True,minimum=1)
    except (ValueError,TypeError,OverflowError):
        await form_retry(message,state,"❌ Введите целое число больше нуля.")
        return
    await form_step(message,state,AddTariff.traffic,"Трафик (ГБ, 0=∞):",days=days)


@router.message(AddTariff.traffic)
async def tariff_traffic(message: types.Message, state: FSMContext):
    try:
        traffic=tariff_number(message.text)
    except (ValueError,TypeError,OverflowError):
        await form_retry(message,state,"❌ Введите неотрицательное число.")
        return
    await form_step(message,state,AddTariff.ip_limit,"Лимит IP:",traffic=traffic)


@router.message(AddTariff.ip_limit)
async def tariff_ip(message: types.Message, state: FSMContext):
    try:
        ip_limit=tariff_number(message.text,integer=True)
    except (ValueError,TypeError,OverflowError):
        await form_retry(message,state,"❌ Введите неотрицательное целое число.")
        return
    data=await state.get_data()
    try:
        with closing(sqlite3.connect(DB_PATH)) as conn,conn:
            conn.execute('INSERT INTO tariffs (name, price_rub, duration_days, traffic_gb, ip_limit) VALUES (?,?,?,?,?)',
                (data['name'],data['price'],data['days'],data['traffic'],ip_limit))
    except (sqlite3.Error,OverflowError):
        logging.exception("Admin tariff insert failed")
        await form_finish(message,state,"Не удалось подтвердить создание тарифа. Проверьте список перед повтором.")
        return
    await form_finish(message,state,f"✅ Тариф «{data['name']}» создан!")


@router.callback_query(F.data == "admin_edit_tariff")
async def admin_edit_tariff_select(callback: types.CallbackQuery, state: FSMContext):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("⛔ Доступ запрещён")
        return
    with closing(sqlite3.connect(DB_PATH)) as conn:
        tariffs=conn.execute('SELECT id, name, price_rub, duration_days, is_active FROM tariffs').fetchall()
    if not tariffs:
        await callback.answer("Нет тарифов для редактирования",show_alert=True)
        return
    kb=types.InlineKeyboardMarkup(inline_keyboard=[
        [types.InlineKeyboardButton(text=f"{'✅' if t[4] else '❌'} {t[1]} — {t[2]}₽ / {t[3]} дн.",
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
    with closing(sqlite3.connect(DB_PATH)) as conn:
        tariff=conn.execute('SELECT id, name, price_rub, duration_days, traffic_gb, ip_limit, is_active FROM tariffs WHERE id=?',
                            (tariff_id,)).fetchone()
    if not tariff:
        await callback.answer("Тариф не найден. Вернитесь назад.",show_alert=True)
        return
    text=(f"✏️ Редактирование тарифа\n\n"
          f"📛 Название: {tariff[1]}\n"
          f"💰 Цена: {tariff[2]} ₽\n"
          f"📅 Дней: {tariff[3]}\n"
          f"📊 Трафик: {tariff[4] or '∞'} ГБ\n"
          f"📱 IP: {tariff[5]}\n"
          f"📊 Статус: {'✅ Активен' if tariff[6] else '❌ Неактивен'}\n\n"
          "Введите новое название или /skip для пропуска:")
    await form_begin(callback,state,EditTariff.name,text,fields={"tariff_id":tariff_id,"tariff":tariff})


async def edit_tariff_field(message,state,target,prompt,field,index,*,integer=False,minimum=0):
    data=await state.get_data()
    try:
        value=data['tariff'][index] if message.text=="/skip" else tariff_number(message.text,integer=integer,minimum=minimum)
    except (ValueError,TypeError,OverflowError):
        await form_retry(message,state,"❌ Введите допустимое число или /skip.")
        return
    await form_step(message,state,target,prompt,**{field:value})


@router.message(EditTariff.name)
async def edit_tariff_name(message: types.Message, state: FSMContext):
    data=await state.get_data()
    name=data['tariff'][1] if message.text=="/skip" else message.text.strip()
    await form_step(message,state,EditTariff.price,"💰 Введите новую цену (или /skip):",name=name)


@router.message(EditTariff.price)
async def edit_tariff_price(message: types.Message, state: FSMContext):
    await edit_tariff_field(message,state,EditTariff.days,"📅 Введите новое количество дней (или /skip):",
        "price",2)


@router.message(EditTariff.days)
async def edit_tariff_days(message: types.Message, state: FSMContext):
    await edit_tariff_field(message,state,EditTariff.traffic,"📊 Введите новый трафик (ГБ, 0 = ∞) (или /skip):",
        "days",3,integer=True,minimum=1)


@router.message(EditTariff.traffic)
async def edit_tariff_traffic(message: types.Message, state: FSMContext):
    await edit_tariff_field(message,state,EditTariff.ip_limit,"📱 Введите новый лимит IP (или /skip):",
        "traffic",4)


@router.message(EditTariff.ip_limit)
async def edit_tariff_ip_limit(message: types.Message, state: FSMContext):
    data=await state.get_data()
    old=data['tariff']
    try:
        ip_limit=old[5] if message.text=="/skip" else tariff_number(message.text,integer=True)
    except (ValueError,TypeError,OverflowError):
        await form_retry(message,state,"❌ Введите допустимое целое число или /skip.")
        return
    name,price,days,traffic=(data.get(k,old[i]) for k,i in (("name",1),("price",2),("days",3),("traffic",4)))
    try:
        with closing(sqlite3.connect(DB_PATH)) as conn,conn:
            # Do not overwrite a concurrent web-admin change or active status.
            changed=conn.execute("""UPDATE tariffs SET name=?, price_rub=?, duration_days=?, traffic_gb=?, ip_limit=?
                WHERE id=? AND name IS ? AND price_rub IS ? AND duration_days IS ? AND traffic_gb IS ?
                AND ip_limit IS ? AND is_active IS ?""",
                (name,price,days,traffic,ip_limit,*old)).rowcount
    except (sqlite3.Error,OverflowError):
        logging.exception("Admin tariff update failed")
        await form_finish(message,state,"Не удалось подтвердить обновление тарифа. Проверьте список.")
        return
    if changed!=1:
        await form_finish(message,state,"Тариф изменён или удалён в другом сеансе. Откройте его заново.")
        return
    await form_finish(message,state,
        f"✅ Тариф обновлён!\n\n📛 Название: {name}\n💰 Цена: {price} ₽\n"
        f"📅 Дней: {days}\n📊 Трафик: {traffic or '∞'} ГБ\n📱 IP: {ip_limit}")


@router.callback_query(F.data == "admin_delete_tariff")
async def admin_delete_tariff_start(callback: types.CallbackQuery):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("⛔ Доступ запрещён")
        return

    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("SELECT id,name,price_rub,duration_days,is_active FROM tariffs WHERE is_active=1 AND lower(trim(name))!='admin tariff'")
    tariffs = c.fetchall()
    conn.close()

    if not tariffs:
        await callback.answer("📭 Нет тарифов в продаже",show_alert=True)
        return

    kb = types.InlineKeyboardMarkup(inline_keyboard=[
        [types.InlineKeyboardButton(
            text=f"🗑️ {'✅' if t[4] else '❌'} {t[1]} — {t[2]}₽ / {t[3]} дн.",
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

    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute('SELECT id, name FROM tariffs WHERE id = ?', (tariff_id,))
    tariff = c.fetchone()
    conn.close()

    if not tariff:
        await callback.answer("❌ Тариф не найден",show_alert=True)
        return

    kb = types.InlineKeyboardMarkup(inline_keyboard=[
        [types.InlineKeyboardButton(text="Да, снять с продажи", callback_data=f"admin_delete_tariff_execute_{tariff_id}")],
        [types.InlineKeyboardButton(text="⬅️ Назад", callback_data="admin_tariffs")]
    ])

    await render_screen(callback.message,
        f"⚠️ <b>Снятие тарифа с продажи</b>\n\n"
        f"📦 Тариф: {tariff[1]}\n\n"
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

    from catalog_admin import archive_tariff
    try:
        archive_tariff(DB_PATH,tariff_id)
    except ValueError as exc:
        await callback.answer(str(exc),show_alert=True)
        return
    await callback.answer("Тариф снят с продажи",show_alert=True)
    await admin_tariffs(callback)
