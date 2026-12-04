from runtime_config import DB_PATH
from admin_form_navigation import callback_is_current, private_admin
from screen_navigation import render_screen
from html import escape
import asyncio
from aiogram import types, F
from keyboards import get_back_keyboard
from .admin_registry import ADMIN_ID, router


# Synchronization administration: private chat, current screen, one-use previews.
from admin_broadcast import Previews as SyncPreviews
_sync_previews=SyncPreviews()


async def _sync_show(callback,notice=""):
    import sync_admin as service
    data=await asyncio.to_thread(service.overview,DB_PATH)
    cfg=data["config"]
    lines=["🔁 Синхронизация",escape(notice),
        f"Сверка: {cfg['sync_interval_minutes']} мин.",
        f"Исправление: {cfg['repair_interval_minutes']} мин. — {'вкл' if data['repair_active'] else 'выкл'}",
        f"Очистка: {cfg['archive_interval_hours']} ч. — {'вкл' if data['archive_active'] else 'выкл'}",
        f"Ожидание: {cfg['expired_archive_delay_days']} дн."]
    for kind,report in data["reports"].items():
        if report:
            lines.append(("Сверка" if kind=="sync" else "Очистка")+": "+report["created_at"]+" UTC · "+service.label(report["status"]))
            if kind=="sync" and report.get("unconfigured_server_ids"):
                lines.append("Есть подписки без настроенного сервера. Автоисправление заблокировано.")
            lines.extend(f"{service.label(k)}: {v}" for k,v in report["counts"].items())
            if kind=="sync":
                lines.extend(f"{service.label(k)}: {v}" for k,v in report.get("unlinked_counts",{}).items())
    lines.append(f"Резервных копий ключей: {data['snapshot_count']}")
    lines.append("Восстановление отсутствующих: "+("разрешено" if data["recovery_gate"] else "заблокировано на сервере"))
    kb=types.InlineKeyboardMarkup(inline_keyboard=[
        [types.InlineKeyboardButton(text="🔍 Панель → БД: сверка и трафик",callback_data="admin_sync_scan_sync")],
        [types.InlineKeyboardButton(text="🧹 Проверить очистку",callback_data="admin_sync_scan_archive")],
        [types.InlineKeyboardButton(text="БД → панель: исправление срока",callback_data="admin_sync_list_repair_0")],
        [types.InlineKeyboardButton(text="Архивировать ключ",callback_data="admin_sync_list_archive_0")],
        [types.InlineKeyboardButton(text="Восстановить отсутствующий ключ",callback_data="admin_sync_list_recover_0")],
        [types.InlineKeyboardButton(text="🔄 Массовое восстановление",callback_data="admin_sync_batch_recover")],
        [types.InlineKeyboardButton(text="Лишние ключи",callback_data="admin_sync_orphans_0")],
        [types.InlineKeyboardButton(text="⚙️ Настройки",callback_data="admin_sync_settings"),
         types.InlineKeyboardButton(text="📋 Журнал",callback_data="admin_sync_journal")],
        [types.InlineKeyboardButton(text="⬅️ Назад",callback_data="admin_section_keys")]])
    await render_screen(callback.message,"\n".join(lines),reply_markup=kb)


@router.callback_query(F.data=="admin_sync_menu")
async def admin_sync_menu(callback:types.CallbackQuery):
    if not private_admin(callback,ADMIN_ID) or not callback_is_current(callback):
        await callback.answer("Откройте актуальное меню",show_alert=True)
        return
    await callback.answer()
    await _sync_show(callback)


@router.callback_query(F.data.startswith("admin_sync_scan_"))
async def admin_sync_scan(callback:types.CallbackQuery):
    if not private_admin(callback,ADMIN_ID) or not callback_is_current(callback):
        await callback.answer("Откройте актуальное меню",show_alert=True)
        return
    await callback.answer("Запущена проверка")
    import sync_admin as service
    try:
        report=await asyncio.to_thread(service.scan,DB_PATH,callback.data.removeprefix("admin_sync_scan_"))
        notice=service.label(report["status"])
    except Exception:
        notice="Проверка недоступна"
    await _sync_show(callback,notice)


@router.callback_query(F.data.startswith("admin_sync_list_"))
async def admin_sync_list(callback:types.CallbackQuery):
    if not private_admin(callback,ADMIN_ID) or not callback_is_current(callback):
        await callback.answer("Откройте актуальное меню",show_alert=True)
        return
    import sync_admin as service
    try:
        action,page=callback.data.removeprefix("admin_sync_list_").split("_")
        page=int(page)
        if action not in ("repair","archive","recover") or page<0:
            raise ValueError()
        data=await asyncio.to_thread(service.overview,DB_PATH)
        report=data["reports"]["archive" if action=="archive" else "sync"] or {}
        wanted={"repair":"EXPIRY_DIFFERS","archive":"WOULD_ARCHIVE","recover":"ABSENT_ON_CHECKED_PANELS"}[action]
        candidates=[r for r in report.get("subscriptions",[]) if r["status"]==wanted]
    except Exception:
        await callback.answer("Отчёт недоступен",show_alert=True)
        return
    rows=[[types.InlineKeyboardButton(text=row["email"].removeprefix("user_"),callback_data=f"admin_sync_preview_{action}_{row['subscription_id']}")] for row in candidates[page*8:page*8+8]]
    if page:
        rows.append([types.InlineKeyboardButton(text="← Предыдущие",callback_data=f"admin_sync_list_{action}_{page-1}")])
    if len(candidates)>(page+1)*8:
        rows.append([types.InlineKeyboardButton(text="Следующие →",callback_data=f"admin_sync_list_{action}_{page+1}")])
    rows.append([types.InlineKeyboardButton(text="⬅️ Назад",callback_data="admin_sync_menu")])
    await render_screen(callback.message,f"Кандидаты из последнего отчёта: {len(candidates)}\nПеред изменением будет выполнена новая проверка.",reply_markup=types.InlineKeyboardMarkup(inline_keyboard=rows))
    await callback.answer()


@router.callback_query(F.data.startswith("admin_sync_orphans_"))
async def admin_sync_orphans(callback:types.CallbackQuery):
    if not private_admin(callback,ADMIN_ID) or not callback_is_current(callback):
        await callback.answer("Откройте актуальное меню",show_alert=True)
        return
    import sync_admin as service
    try:
        page=int(callback.data.removeprefix("admin_sync_orphans_"))
        if page<0:
            raise ValueError()
        data=await asyncio.to_thread(service.overview,DB_PATH)
        from orphan_key_removal import candidate_list
        candidates=await asyncio.to_thread(candidate_list,DB_PATH)
        rows=[[types.InlineKeyboardButton(text=f"{r['email'].removeprefix('user_')[:45]} · сервер {r['server_id']}",callback_data="admin_sync_orphan_"+r["fingerprint"])] for r in candidates[page*8:page*8+8]]
        if page:
            rows.append([types.InlineKeyboardButton(text="← Предыдущие",callback_data=f"admin_sync_orphans_{page-1}")])
        if len(candidates)>(page+1)*8:
            rows.append([types.InlineKeyboardButton(text="Следующие →",callback_data=f"admin_sync_orphans_{page+1}")])
        rows.append([types.InlineKeyboardButton(text="⬅️ Назад",callback_data="admin_sync_menu")])
        text=f"Лишние ключи. Найдено: {len(candidates)}.\nВыберите ключ для подробной проверки. Личные ключи защищены.\nРучное удаление: "+("разрешено" if data["orphan_gate"] else "заблокировано на сервере")
        await render_screen(callback.message,text,reply_markup=types.InlineKeyboardMarkup(inline_keyboard=rows))
        await callback.answer()
    except Exception:
        await callback.answer("Отчёт недоступен",show_alert=True)


@router.callback_query(F.data.startswith("admin_sync_orphan_"))
async def admin_sync_orphan(callback:types.CallbackQuery):
    if not private_admin(callback,ADMIN_ID) or not callback_is_current(callback):
        await callback.answer("Откройте актуальное меню",show_alert=True)
        return
    await callback.answer("Проверяю ключ")
    import sync_admin as service
    try:
        plan=await asyncio.to_thread(service.orphan_preview,DB_PATH,callback.data.removeprefix("admin_sync_orphan_"))
        await _sync_confirm_screen(callback,plan,escape(service.describe(plan)))
    except Exception:
        await _sync_show(callback,"Ключ защищён или проверка не завершена.")


@router.callback_query(F.data=="admin_sync_batch_recover")
async def admin_sync_batch_recover(callback:types.CallbackQuery):
    if not private_admin(callback,ADMIN_ID) or not callback_is_current(callback):
        await callback.answer("Откройте актуальное меню",show_alert=True)
        return
    await callback.answer("Проверяю отсутствующие ключи")
    import sync_admin as service
    try:
        plan=await asyncio.to_thread(service.batch_preview,DB_PATH)
        if not plan["plans"]:
            await render_screen(callback.message,escape(service.describe(plan)),
                                reply_markup=get_back_keyboard("admin_sync_menu"))
            return
        await _sync_confirm_screen(callback,plan,escape(service.describe(plan)))
    except Exception:
        await _sync_show(callback,"Массовое восстановление недоступно: панель не проверена.")


async def _sync_confirm_screen(callback,plan,summary):
    if plan["action"]=="orphan":
        from orphan_key_removal import activated
        if not activated():
            await render_screen(callback.message,
                summary+"\n\nРучное удаление не разрешено на сервере. Ключ не удалён.",
                reply_markup=get_back_keyboard("admin_sync_orphans_0"))
            return
    token=_sync_previews.create(str(ADMIN_ID),plan,None,None,None)
    kb=types.InlineKeyboardMarkup(inline_keyboard=[
        [types.InlineKeyboardButton(text="Удалить ключ" if plan["action"]=="orphan" else "Подтвердить",callback_data=f"admin_sync_apply_{token}")],
        [types.InlineKeyboardButton(text="⬅️ Отмена",callback_data="admin_sync_menu")]])
    await render_screen(callback.message,summary,reply_markup=kb)


@router.callback_query(F.data.startswith("admin_sync_preview_"))
async def admin_sync_preview(callback:types.CallbackQuery):
    if not private_admin(callback,ADMIN_ID) or not callback_is_current(callback):
        await callback.answer("Откройте актуальное меню",show_alert=True)
        return
    await callback.answer("Проверяю ключ")
    import sync_admin as service
    try:
        action,sid=callback.data.removeprefix("admin_sync_preview_").split("_")
        plan=await asyncio.to_thread(service.preview,DB_PATH,action,int(sid))
        await _sync_confirm_screen(callback,plan,escape(service.describe(plan)))
    except Exception:
        await _sync_show(callback,"Операция недоступна. Требуется сверка.")


@router.callback_query(F.data=="admin_sync_settings")
async def admin_sync_settings(callback:types.CallbackQuery):
    if not private_admin(callback,ADMIN_ID) or not callback_is_current(callback):
        await callback.answer("Откройте актуальное меню",show_alert=True)
        return
    import sync_admin as service
    cfg=await asyncio.to_thread(service.current,DB_PATH)
    rows=[]
    for short,key,name in (("s","lifecycle_sync_enabled","Сверка"),("r","lifecycle_repair_enabled","Исправление"),("a","expired_archive_enabled","Очистка")):
        val="false" if cfg[key]=="true" else "true"
        rows.append([types.InlineKeyboardButton(text=f"{name}: {'выключить' if val=='false' else 'включить'}",callback_data=f"admin_sync_set_{short}_{val}")])
    for short,key,name,choices in (("i","sync_interval_minutes","Сверка, мин",(5,15,30)),("j","repair_interval_minutes","Исправление, мин",(30,60,120)),("h","archive_interval_hours","Очистка, ч",(12,24,48)),("d","expired_archive_delay_days","Ожидание, дней",(3,7,14,30))):
        rows.append([types.InlineKeyboardButton(text=f"{name}: {n}",callback_data=f"admin_sync_set_{short}_{n}") for n in choices])
    rows.append([types.InlineKeyboardButton(text="⬅️ Назад",callback_data="admin_sync_menu")])
    await render_screen(callback.message,"Настройки синхронизации\nИзменение требует подтверждения. Дополнительные интервалы доступны в веб-админке.",reply_markup=types.InlineKeyboardMarkup(inline_keyboard=rows))
    await callback.answer()


@router.callback_query(F.data.startswith("admin_sync_set_"))
async def admin_sync_set(callback:types.CallbackQuery):
    if not private_admin(callback,ADMIN_ID) or not callback_is_current(callback):
        await callback.answer("Откройте актуальное меню",show_alert=True)
        return
    import sync_admin as service
    try:
        short,value=callback.data.removeprefix("admin_sync_set_").split("_")
        key={"s":"lifecycle_sync_enabled","r":"lifecycle_repair_enabled","a":"expired_archive_enabled","i":"sync_interval_minutes","j":"repair_interval_minutes","h":"archive_interval_hours","d":"expired_archive_delay_days"}[short]
        before=await asyncio.to_thread(service.current,DB_PATH)
        values=service.validate({**before,key:value})
        await _sync_confirm_screen(callback,{"action":"settings","before":before,"values":values},
            f"Настройка: {key}\n{before[key]} → {value}\nЗапись в панели требует серверного допуска.")
        await callback.answer()
    except Exception:
        await callback.answer("Проверьте интервалы",show_alert=True)


@router.callback_query(F.data.startswith("admin_sync_apply_"))
async def admin_sync_apply(callback:types.CallbackQuery):
    if not private_admin(callback,ADMIN_ID) or not callback_is_current(callback):
        await callback.answer("Подтверждение устарело",show_alert=True)
        return
    import sync_admin as service
    try:
        plan,*_=_sync_previews.take(str(ADMIN_ID),callback.data.removeprefix("admin_sync_apply_"))
    except ValueError:
        await callback.answer("Подтверждение устарело",show_alert=True)
        return
    await callback.answer("Проверяю подтверждение")
    try:
        if plan["action"]=="settings":
            result=await asyncio.to_thread(service.change,DB_PATH,plan["values"],plan["before"])
        else:
            result=await asyncio.to_thread(service.apply,DB_PATH,plan)
        notice={"SETTINGS_SAVED":"Настройки сохранены","EXPIRY_DIFFERS":"Запись в панель выключена","WOULD_ARCHIVE":"Очистка выключена"}.get(result,service.label(result))
    except Exception:
        notice="Операция не подтверждена. Проверьте журнал."
    await _sync_show(callback,notice)


@router.callback_query(F.data=="admin_sync_journal")
async def admin_sync_journal(callback:types.CallbackQuery):
    if not private_admin(callback,ADMIN_ID) or not callback_is_current(callback):
        await callback.answer("Откройте актуальное меню",show_alert=True)
        return
    import sync_admin as service
    data=await asyncio.to_thread(service.overview,DB_PATH)
    lines=["Журнал синхронизации (последние 15)"]
    lines.extend(f"{escape(r['email'].removeprefix('user_'))} · {r['kind']} · {r['state']} · {r['updated_at']}" for r in data["journal"][:15])
    await render_screen(callback.message,"\n".join(lines),reply_markup=get_back_keyboard("admin_sync_menu"))
    await callback.answer()
