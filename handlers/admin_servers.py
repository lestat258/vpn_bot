from runtime_config import DB_PATH
from admin_form_navigation import begin as form_begin, step as form_step, retry as form_retry, finish as form_finish
from screen_navigation import render_screen
from contextlib import closing
from html import escape
from urllib.parse import urlsplit
from encryption import encrypt
from aiogram.exceptions import TelegramAPIError
import logging
import sqlite3
import asyncio
from aiogram import types, F
from aiogram.fsm.context import FSMContext
from states import AddServer
from .admin_registry import ADMIN_ID, router, extend_temp


# ============================================================
# АДМИН: СЕРВЕРЫ
# ============================================================

@router.callback_query(F.data == "admin_servers_menu")
async def admin_servers_menu(callback: types.CallbackQuery):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("Доступ запрещён")
        return
    from server_telemetry import snapshot
    servers=await asyncio.to_thread(snapshot,DB_PATH)
    lines=["<b>Серверы и VPN-ноды</b>"]
    buttons=[]
    for panel in servers:
        lines.append(f"\n<b>{escape(panel['name'])}</b>")
        for card in panel["cards"]:
            name=escape(card["name"])
            lines.append(f"{name}: {card['state']}")
        buttons.append([types.InlineKeyboardButton(text=panel["name"][:64],callback_data=f"server_detail_{panel['id']}")])
    if not servers:
        lines.append("Серверы не добавлены")
    buttons.extend([[types.InlineKeyboardButton(text="Обновить",callback_data="servers_refresh")],
                    [types.InlineKeyboardButton(text="Добавить сервер",callback_data="admin_add_server")],
                    [types.InlineKeyboardButton(text="Назад",callback_data="admin_section_keys")]])
    await render_screen(callback.message,"\n".join(lines),reply_markup=types.InlineKeyboardMarkup(inline_keyboard=buttons),parse_mode="HTML")
    await callback.answer()


@router.callback_query(F.data == "servers_refresh")
async def servers_refresh(callback: types.CallbackQuery):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("Доступ запрещён")
        return
    from server_telemetry import refresh
    await callback.answer("Обновляю данные")
    try:
        await refresh(DB_PATH)
    except Exception as exc:
        logging.warning("Telemetry refresh unavailable: %s",type(exc).__name__)
    await admin_servers_menu(callback)


async def render_server_metrics(callback,server_id):
    from server_telemetry import snapshot,time_label,metric_label,traffic_label,meter
    rows=await asyncio.to_thread(snapshot,DB_PATH,server_id)
    if not rows:
        await callback.answer("Сервер не найден",show_alert=True)
        return
    panel=rows[0]
    lines=[f"<b>{escape(panel['name'])}</b>"]
    for card in panel["cards"]:
        lines.append("")
        if card["name"]!=panel["name"] or card["id"]!=0:
            lines.append(f"<b>{escape(card['name'])}</b> · {card['role']}")
        lines.append(card["state"])
        if card.get("reason"):
            lines.append(escape(card["reason"]))
        lines.extend(["","<b>Нагрузка</b>",
            f"CPU: {meter(card['cpu'])}",
            f"RAM: {meter(card['memory'])}",
            f"Диск: {meter(card['disk'])}",
            "","<b>Клиенты</b>",
            f"Онлайн: {metric_label(card['online'])}",
            f"Зарегистрировано: {metric_label(card['registered'])}",
            "","<b>Трафик</b>",
            f"↑ {traffic_label(card['up'])}    ↓ {traffic_label(card['down'])}"])
    if not panel["nodes_known"]:
        lines.append("\nСписок нод не подтверждён.")
    elif len(panel["cards"])==1:
        lines.append("\nПодключённых нод нет.")
    lines.append("\nПроверено: "+time_label(panel["checked_at"]))
    lines.append("Трафик — с последнего сброса. Онлайн — по данным 3X-UI.")
    kb=types.InlineKeyboardMarkup(inline_keyboard=[
        [types.InlineKeyboardButton(text="Проверить",callback_data=f"server_check_{server_id}")],
        [types.InlineKeyboardButton(text="Удалить сервер",callback_data=f"server_delete_{server_id}")],
        [types.InlineKeyboardButton(text="Назад к списку",callback_data="admin_servers_menu")]])
    await render_screen(callback.message,"\n".join(lines),reply_markup=kb,parse_mode="HTML")


@router.callback_query(F.data.startswith("server_detail_"))
async def server_detail(callback: types.CallbackQuery):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("Доступ запрещён")
        return
    server_id=int(callback.data.removeprefix("server_detail_"))
    await render_server_metrics(callback,server_id)
    await callback.answer()


@router.callback_query(F.data.startswith("server_check_"))
async def server_check(callback: types.CallbackQuery):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("Доступ запрещён")
        return
    from server_telemetry import refresh
    server_id=int(callback.data.removeprefix("server_check_"))
    await callback.answer("Проверяю сервер")
    try:
        await refresh(DB_PATH,server_id)
    except Exception as exc:
        logging.warning("Server check unavailable: %s",type(exc).__name__)
    await render_server_metrics(callback,server_id)


@router.callback_query(F.data.startswith("server_delete_"))
async def server_delete_handler(callback: types.CallbackQuery):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("⛔ Доступ запрещён")
        return

    data = callback.data

    if data.startswith("server_delete_execute_"):
        server_id = int(data.replace("server_delete_execute_", ""))

        from catalog_admin import remove_server
        try:
            remove_server(DB_PATH,server_id)
        except ValueError as exc:
            await callback.answer(str(exc),show_alert=True)
            return
        await callback.answer("Сервер удалён",show_alert=True)
        await admin_servers_menu(callback)
        return

    if data.startswith("server_delete_"):
        server_id = int(data.replace("server_delete_", ""))

        conn = sqlite3.connect(DB_PATH)
        c = conn.cursor()
        c.execute('SELECT name FROM servers WHERE id = ?', (server_id,))
        server = c.fetchone()
        conn.close()

        if not server:
            await callback.answer("❌ Сервер не найден", show_alert=True)
            await admin_servers_menu(callback)
            return

        kb = types.InlineKeyboardMarkup(inline_keyboard=[
            [types.InlineKeyboardButton(text="✅ Да, удалить", callback_data=f"server_delete_execute_{server_id}")],
            [types.InlineKeyboardButton(text="❌ Отмена", callback_data=f"server_detail_{server_id}")]
        ])

        await render_screen(callback.message,
            f"⚠️ <b>Удаление сервера</b>\n\n"
            f"Сервер: <b>{escape(server[0])}</b>\n\n"
            f"<b>ВНИМАНИЕ!</b> Это действие удалит сервер из базы данных.\n\n"
            f"Вы уверены?",
            reply_markup=kb,
            parse_mode="HTML"
        )
        await callback.answer()
        return

@router.callback_query(F.data == "admin_add_server")
async def admin_add_server_start(callback: types.CallbackQuery, state: FSMContext):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("⛔ Доступ запрещён")
        return
    extend_temp.pop(callback.from_user.id,None)
    await form_begin(callback,state,AddServer.name,"Название сервера:")


@router.message(AddServer.name)
async def server_name(message: types.Message, state: FSMContext):
    from catalog_admin import server_name_value
    try:
        name=server_name_value(message.text)
    except ValueError as exc:
        await form_retry(message,state,str(exc))
        return
    await form_step(message,state,AddServer.url,"URL панели (HTTPS; HTTP только для локального loopback):",name=name)


def panel_url(value):
    from catalog_admin import panel_url_value
    return panel_url_value(value)


@router.message(AddServer.url)
async def server_url(message: types.Message, state: FSMContext):
    try:
        url=panel_url(message.text)
    except ValueError:
        await form_retry(message,state,"❌ Введите адрес панели без логина, пароля, параметров и фрагмента.")
        return
    await form_step(message,state,AddServer.token,
        "API Token (будет зашифрован в базе; бот попробует удалить сообщение с токеном):",url=url)


@router.message(AddServer.token)
async def server_token(message: types.Message, state: FSMContext):
    data=await state.get_data()
    token=message.text or ""
    removed=True
    try:
        await message.delete()
    except TelegramAPIError:
        removed=False
    notice="" if removed else "\nУдалите сообщение с токеном вручную."
    from catalog_admin import create_server,server_token_value
    try:
        token=server_token_value(token)
    except ValueError:
        await form_retry(message,state,"❌ Некорректный токен."+notice)
        return
    try:
        await asyncio.to_thread(create_server,DB_PATH,data["name"],data["url"],token,encode=encrypt)
        result=f"✅ Сервер «{data['name']}» добавлен. Проверка соединения ещё не выполнена."
    except ValueError as exc:
        result=str(exc)
    except Exception as exc:
        logging.warning("Admin server insert requires review: %s",type(exc).__name__)
        result="Не удалось подтвердить добавление сервера. Проверьте список перед повтором."
    await form_finish(message,state,result+notice)
