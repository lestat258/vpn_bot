from admin_form_navigation import callback_is_current, private_admin
from screen_navigation import render_screen, render_update_notice
from aiogram.exceptions import TelegramAPIError
import asyncio
from aiogram import types, F
from .admin_registry import ADMIN_ID, router


def release_buttons(status):
    buttons = []
    if status.get("state") == "ready" and not status["recovery_required"]:
        if status["installable"]:
            buttons.append([types.InlineKeyboardButton(text="📦 Установить обновление",
                callback_data="upd_ask_i_" + status["candidate"])])
        if status["rollbackable"]:
            buttons.append([types.InlineKeyboardButton(text="Откатить обновление",
                callback_data="upd_ask_r_" + status["installed"])])
    buttons.extend([
        [types.InlineKeyboardButton(text="📋 История обновлений", callback_data="upd_history_0")],
        [types.InlineKeyboardButton(text="🔄 Проверить обновления", callback_data="admin_check_updates")],
        [types.InlineKeyboardButton(text="⬅️ Назад", callback_data="admin_section_service")],
    ])
    return types.InlineKeyboardMarkup(inline_keyboard=buttons)


def release_status_text(discovery, status):
    import release_control_client as control
    channel = discovery["channel"] if discovery else "не подтверждён"
    lines = ["📦 Обновления VPN4US", "", "Канал: " + channel]
    if status.get("state") == "ready":
        description=control.describe(status).removeprefix("📦 Обновления VPN4US\n\n")
        if discovery and discovery["candidate"] and discovery["candidate"]!=status["installed"]:
            description=description.replace("✅ Установлена актуальная одобренная версия.","Установлена последняя одобренная версия; новая версия в GitHub ещё не допущена.")
        lines.append(description)
    else:
        if discovery:
            lines.append("Установленная версия: " + discovery["installed"][:12])
        lines.append(control.describe(status) if status else "Исполнитель недоступен.")
    if not discovery:
        lines.append("\nКанал GitHub недоступен.")
    elif discovery["candidate"] and discovery["candidate"] not in (
            status.get("candidate"), status.get("installed", discovery["installed"])):
        lines.append("\nВерсия в GitHub: " + discovery["candidate"][:12] +
                     " (не является одобренным пакетом).")
    return "\n".join(lines)


@router.callback_query(F.data == "admin_check_updates")
async def admin_check_updates(callback: types.CallbackQuery):
    if not private_admin(callback, ADMIN_ID) or not callback_is_current(callback):
        await callback.answer("⛔ Доступ запрещён или кнопка устарела.", show_alert=True)
        return
    await callback.answer("Проверяю обновления…")
    import release_control_client as control
    from release_check import query
    discovery = None
    status = {}
    try:
        discovery = await query()
    except (OSError, ValueError, TimeoutError, RuntimeError):
        pass
    try:
        status = await control.query()
    except (OSError, ValueError, TimeoutError, RuntimeError, TypeError):
        status = {}
    refresh_notice=""
    if status.get("state")=="ready" and not status["recovery_required"]:
        # A current release is not a download request. If discovery failed,
        # retain the updater-controlled refresh path rather than guessing a ref.
        remote = discovery["candidate"] if discovery else None
        needs_refresh = (not discovery and not status["installable"]) or (
            remote is not None and remote != status["installed"] and
            (not status["installable"] or remote != status["candidate"]))
        if needs_refresh:
            try:
                outcome=await control.query("refresh")
            except (OSError,ValueError,TimeoutError,RuntimeError,TypeError):
                refresh_notice="\n\nЗапрос загрузки не подтверждён. Повторите проверку позже."
            else:
                state=outcome["state"]
                if state=="refresh_requested":
                    refresh_notice="\n\nЗагрузка подписанного пакета запрошена. Проверьте обновления после её завершения."
                elif state=="busy":
                    refresh_notice="\n\nЗагрузчик занят или действует интервал между проверками."
                else:
                    refresh_notice="\n\nРучной запрос загрузки не принят установщиком. Действует штатная проверка по расписанию."
    text = release_status_text(discovery, status)+refresh_notice
    if status.get("state")=="ready" and status["installable"] and not status["recovery_required"]:
        from release_notes import describe
        text += "\n\n" + await describe(status["installed"],status["candidate"])
    await render_screen(callback.message, text, reply_markup=release_buttons(status))


def release_action(callback_data, prefix):
    import re
    match = re.fullmatch(prefix + r"([ir])_([0-9a-f]{40})", callback_data)
    if not match:
        raise ValueError("Invalid update action")
    return ("install" if match[1] == "i" else "rollback"), match[2]


def release_action_allowed(status, action, target):
    return status.get("state") == "ready" and not status["recovery_required"] and (
        (action == "install" and status["installable"] and status["candidate"] == target) or
        (action == "rollback" and status["rollbackable"] and status["installed"] == target))


@router.callback_query(F.data == "upd_dismiss")
async def release_dismiss_notice(callback: types.CallbackQuery):
    from callback_navigation import notice_button
    if not private_admin(callback, ADMIN_ID) or not notice_button(callback.message, callback.data):
        await callback.answer("⛔ Доступ запрещён или кнопка устарела.", show_alert=True)
        return
    try:
        await callback.message.delete()
    except TelegramAPIError:
        await callback.answer("Не удалось удалить сообщение. Возможно, истёк срок удаления в Telegram.", show_alert=True)
        return
    await callback.answer()


@router.callback_query(F.data.startswith("upd_notice_"))
async def release_notice_confirm(callback: types.CallbackQuery):
    from callback_navigation import notice_button
    if not private_admin(callback, ADMIN_ID) or not notice_button(callback.message, callback.data):
        await callback.answer("⛔ Доступ запрещён или кнопка устарела.", show_alert=True)
        return
    await render_release_confirmation(callback, "install", callback.data.removeprefix("upd_notice_"), notice=True)


@router.callback_query(F.data.startswith("upd_ask_"))
async def release_confirm(callback: types.CallbackQuery):
    if not private_admin(callback, ADMIN_ID) or not callback_is_current(callback):
        await callback.answer("⛔ Доступ запрещён или кнопка устарела.", show_alert=True)
        return
    try:
        action, target = release_action(callback.data, "upd_ask_")
    except ValueError:
        await callback.answer("Некорректная версия.", show_alert=True)
        return
    await render_release_confirmation(callback, action, target)


async def render_release_confirmation(callback, action, target, *, notice=False):
    import release_control_client as control
    try:
        control.revision(target)
        status = await control.query()
        if not release_action_allowed(status, action, target):
            raise ValueError("Not admitted")
    except (OSError, ValueError, TimeoutError, RuntimeError, TypeError):
        await callback.answer("Версия недоступна. Проверьте обновления заново.", show_alert=True)
        return
    verb = "Установить обновление" if action == "install" else "Откатить обновление"
    key = "i" if action == "install" else "r"
    kb = types.InlineKeyboardMarkup(inline_keyboard=[
        [types.InlineKeyboardButton(text="✅ Подтвердить", callback_data=f"upd_do_{key}_{target}")],
        [types.InlineKeyboardButton(text="❌ Отмена", callback_data="admin_check_updates")],
    ])
    text = (f"{verb}?\n\nВерсия: {target[:12]}\n"
            "Бот временно перезапустится. База не заменяется при откате.")
    if action == "install":
        from release_notes import describe
        text += "\n\n" + await describe(status["installed"],target)
    if notice:
        try:
            await render_update_notice(callback.message, callback.data, text, reply_markup=kb)
        except ValueError:
            await callback.answer("Кнопка устарела. Откройте раздел обновлений.", show_alert=True)
            return
    else:
        await render_screen(callback.message, text, reply_markup=kb)
    await callback.answer()


@router.callback_query(F.data.startswith("upd_do_"))
async def release_execute(callback: types.CallbackQuery):
    if not private_admin(callback, ADMIN_ID) or not callback_is_current(callback):
        await callback.answer("⛔ Доступ запрещён или кнопка устарела.", show_alert=True)
        return
    import release_control_client as control
    try:
        action, target = release_action(callback.data, "upd_do_")
    except ValueError:
        await callback.answer("Некорректная версия.", show_alert=True)
        return
    await callback.answer("Начинаю обновление…" if action == "install" else "Начинаю откат…")
    # Version is an advisory label from the current confirmation screen.
    # The exact callback SHA remains the only installation identity.
    import re
    source_text = getattr(callback.message, "text", "") or ""
    version = re.search(r"Что нового в (V[1-9][0-9]{0,5}):", source_text)
    verb = "Установка обновления" if action == "install" else "Возврат предыдущей версии"
    label = (" " + version.group(1)) if action == "install" and version else ""
    title = f"📦 Обновления VPN4US\n\n{verb}{label}\n\n"
    screen = await render_screen(callback.message,
        title + "Начинается обновление. Бот может быть временно недоступен.\n\n"
        "По завершении здесь появится результат. Если окно закрыто, придёт отдельное уведомление.",
        reply_markup=release_buttons({}))
    from release_screen import register, forget
    import sqlite3
    try:
        handle=register(screen,action,target)
    except (OSError,ValueError,RuntimeError,TypeError,sqlite3.Error):
        handle=None
    try:
        outcome = await control.query(action, target)
    except (OSError, ValueError, TimeoutError, RuntimeError, TypeError):
        text = "⚠️ Не удалось подтвердить начало операции. Проверьте состояние обновления перед повторной попыткой."
        if handle is not None:
            # Keep the original generation available to a real completion event.
            return
    else:
        if outcome["state"] == "accepted":
            # The installer may stop this very process immediately after its
            # acknowledgement. The durable screen is already in place.
            return
        try:
            forget(handle)
        except (OSError,sqlite3.Error):
            pass
        text = "Не удалось начать операцию. Проверьте состояние обновлений."
    await render_screen(screen or callback.message, title + text, reply_markup=release_buttons({}))


@router.callback_query(F.data.startswith("upd_history_"))
async def release_history_screen(callback: types.CallbackQuery):
    if not private_admin(callback, ADMIN_ID) or not callback_is_current(callback):
        await callback.answer("⛔ Доступ запрещён или кнопка устарела.", show_alert=True)
        return
    from release_history import load, page, page_notes
    try:
        raw = callback.data.removeprefix("upd_history_")
        if not raw.isascii() or not raw.isdecimal() or len(raw)>6:
            raise ValueError("Invalid history page")
        events = await asyncio.to_thread(load)
        notes=await page_notes(events,int(raw))
        text, current, total = page(events, int(raw),notes=notes)
    except (OSError, ValueError, TypeError):
        text = "⚠️ История обновлений недоступна."
        current, total = 0, 1
    navigation = []
    if current>0:
        navigation.append(types.InlineKeyboardButton(text="⬅️ Предыдущая",callback_data=f"upd_history_{current-1}"))
    if current+1<total:
        navigation.append(types.InlineKeyboardButton(text="Следующая ➡️",callback_data=f"upd_history_{current+1}"))
    buttons = [navigation] if navigation else []
    buttons.append([types.InlineKeyboardButton(text="⬅️ К обновлениям",callback_data="admin_check_updates")])
    await render_screen(callback.message,text,reply_markup=types.InlineKeyboardMarkup(inline_keyboard=buttons))
    await callback.answer()
