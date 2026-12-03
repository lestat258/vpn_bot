"""Private, screen-bound Telegram broadcast composer for V23.

Drafts live in the existing in-memory FSM. A restart discards drafts; already
claimed delivery jobs are never automatically replayed.
"""
import asyncio
import logging
import sqlite3
import time
from contextlib import closing
from html import escape
from io import BytesIO

from aiogram import BaseMiddleware, F, types
from aiogram.fsm.context import FSMContext
from admin_broadcast import AUDIENCES, select_audience, validate_message
from admin_form_navigation import private_admin, callback_is_current, tracked_id
from broadcast_content import validate_button, deliver_content
from broadcast_delivery import enqueue_broadcast
from broadcast_media import normalize_photo, MAX_PHOTO_BYTES
from broadcast_schedule import parse_schedule, schedule_label
import broadcast_drafts as drafts
from form_navigation import FORM_SCREEN, is_current_screen, menu_navigation
from screen_navigation import render_screen, render_command, clean_form_input, technical_notice
from runtime_config import DB_PATH
from states import AdminBroadcast

LOG=logging.getLogger(__name__)
PREFIX="bc23_"
STATES={s.state for s in AdminBroadcast.__all_states__}
CANCEL="bc23_cancel"
DRAFT_TTL=1800


class LimitedBuffer(BytesIO):
    def write(self,data):
        if self.tell()+len(data)>MAX_PHOTO_BYTES:
            raise ValueError("Фото превышает 5 МБ")
        return super().write(data)


def keyboard(rows):
    return types.InlineKeyboardMarkup(inline_keyboard=[
        [types.InlineKeyboardButton(text=label,callback_data=value) for label,value in row]
        for row in rows
    ])


def cancel_keyboard():
    return keyboard([[("Отмена",CANCEL)]])


def audiences_keyboard():
    return keyboard([[(label,PREFIX+"aud_"+kind)] for kind,label in AUDIENCES.items()]
                    +[[("Отмена",CANCEL)]])


def confirmation_keyboard(due=None):
    return keyboard([[("Отправить тест администратору",PREFIX+"test")],
                     [("Запланировать рассылку" if due is not None else "Подтвердить рассылку",PREFIX+"send")],
                     [("Изменить время" if due is not None else "Отложить отправку",PREFIX+"schedule")],
                     *([ [("Отправить сразу",PREFIX+"now")] ] if due is not None else []),
                     [("Сохранить / заменить черновик",PREFIX+"save")],
                     [("Выбрать другую аудиторию",PREFIX+"audiences")],
                     [("Отмена",CANCEL)]])


def recipients(kind,ids):
    with closing(sqlite3.connect(DB_PATH)) as db:
        return select_audience(db,kind,ids)


def draft_fresh(data):
    started=data.get("started")
    return isinstance(started,(int,float)) and 0<=time.monotonic()-started<=DRAFT_TTL


class BroadcastNavigation(BaseMiddleware):
    def __init__(self,admin_id):
        self.admin_id=admin_id

    async def __call__(self,handler,event,data):
        if getattr(event,"data",None)=="upd_dismiss":
            from callback_navigation import notice_button
            if notice_button(getattr(event,"message",None),event.data):
                return await handler(event,data)
        state=data.get("state")
        if state is None:
            return await handler(event,data)
        current=await state.get_state()
        if current not in STATES:
            return await handler(event,data)
        if not private_admin(event,self.admin_id):
            await state.clear()
            return
        callback=hasattr(event,"data") and hasattr(event,"message")
        if not callback and menu_navigation(getattr(event,"text",None)):
            await state.clear()
            data["raw_state"]=None
            return await handler(event,data)
        fields=await state.get_data()
        message=event.message if callback else event
        if not draft_fresh(fields) or not is_current_screen(message,fields.get(FORM_SCREEN),command=not callback):
            await state.clear()
            if callback:
                await event.answer("Черновик устарел. Откройте «Рассылки» заново.",show_alert=True)
            else:
                await technical_notice(event,"Черновик устарел. Откройте «Рассылки» заново.")
            return
        if callback and (not (event.data or "").startswith(PREFIX) or not callback_is_current(event)):
            await event.answer("Завершите рассылку или нажмите «Отмена».",show_alert=True)
            return
        return await handler(event,data)


async def show(event,state,target,text,markup,fields):
    callback=hasattr(event,"data") and hasattr(event,"message")
    message=event.message if callback else event
    if callback:
        await render_screen(message,text,reply_markup=markup,parse_mode="HTML")
    else:
        await render_command(message,text,reply_markup=markup,parse_mode="HTML")
    fields={**fields,FORM_SCREEN:tracked_id(message,command=not callback)}
    await state.set_data(fields)
    await state.set_state(target)
    if not callback:
        await clean_form_input(message)


async def finish(event,state,text):
    await state.clear()
    callback=hasattr(event,"data") and hasattr(event,"message")
    message=event.message if callback else event
    markup=keyboard([[("Назад в админ-панель","admin_back_to_menu")]])
    if callback:
        await render_screen(message,text,reply_markup=markup)
    else:
        await render_command(message,text,reply_markup=markup)
        await clean_form_input(message)


async def read_content(message):
    file=None
    if message.photo:
        file=message.photo[-1]
    elif message.document:
        file=message.document
        if file.mime_type not in ("image/jpeg","image/png"):
            raise ValueError("Отправьте JPG или PNG")
    photo=None
    if file is not None:
        if not isinstance(file.file_size,int) or not 0<file.file_size<=MAX_PHOTO_BYTES:
            raise ValueError("Изображение должно быть не больше 5 МБ")
        with LimitedBuffer() as dest:
            await asyncio.wait_for(message.bot.download(file,destination=dest),timeout=30)
            photo=await asyncio.to_thread(normalize_photo,dest.getvalue())
    raw=message.caption if file is not None else message.text
    if isinstance(raw,str) and raw.startswith("/") and photo is None:
        raise ValueError("Отправьте текст, а не команду")
    text=escape(raw or "",quote=False)
    if photo is not None and not text.strip():
        text=""
    validate_message(text,photo=photo is not None)
    return text,photo


def summary(data):
    plain=validate_message(data["message"],photo=data["photo"] is not None)
    if len(plain)>650:
        plain=plain[:650]+"…"
    button=data.get("button")
    lines=["<b>Подтверждение рассылки</b>",
           f"Получатели: {escape(AUDIENCES[data['kind']])} · {len(data['targets'])}",
           "Отправка: "+schedule_label(data.get("due_at")),
           "Изображение: "+("прикреплено" if data["photo"] is not None else "нет"),
           "Текст: "+(escape(plain) if plain else "без подписи")]
    if button:
        lines.append("Кнопка: "+escape(button[0])+"\n"+escape(button[1][:256])+("…" if len(button[1])>256 else ""))
    lines.append("Отправьте тест, чтобы увидеть точное сообщение в Telegram. Тест не запускает рассылку.")
    return "\n\n".join(lines)


async def select(event,state,kind,ids=""):
    fields=await state.get_data()
    try:
        targets=await asyncio.to_thread(recipients,kind,ids)
        if not targets:
            raise ValueError("Нет получателей по выбранному фильтру")
    except Exception as exc:
        detail=escape(str(exc)) if isinstance(exc,ValueError) else "Не удалось получить аудиторию"
        await show(event,state,AdminBroadcast.audience,detail+"\nВыберите аудиторию:",
                   audiences_keyboard(),fields)
        return
    fields.update(kind=kind,ids=ids,targets=targets)
    await show(event,state,AdminBroadcast.confirm,summary(fields),confirmation_keyboard(fields.get("due_at")),fields)


def register(router,admin_id):
    @router.callback_query(F.data.startswith("bc23_"))
    async def action(callback:types.CallbackQuery,state:FSMContext):
        if not private_admin(callback,admin_id) or not callback_is_current(callback):
            await callback.answer("Откройте актуальный раздел админки.",show_alert=True)
            return
        value=callback.data
        current=await state.get_state()
        if value==PREFIX+"open":
            if current is not None:
                await callback.answer("Сначала завершите текущую форму.",show_alert=True)
                return
            try:
                fields=await asyncio.to_thread(drafts.load,DB_PATH,"telegram",admin_id)
            except Exception:
                fields=None
            if not fields:
                await callback.answer("Сохранённый черновик недоступен.",show_alert=True)
                return
            await callback.answer()
            fields["started"]=time.monotonic()
            notice=("Срок сохранённого расписания истёк. Выберите время заново или подтвердите немедленную отправку.\n"
                    if fields.pop("expired_schedule") else "")
            await show(callback,state,AdminBroadcast.audience,notice+"Выберите получателей сохранённого черновика:",
                       audiences_keyboard(),fields)
            return
        if value==PREFIX+"start":
            if current is not None:
                await callback.answer("Сначала завершите текущую форму.",show_alert=True)
                return
            await callback.answer()
            await render_screen(callback.message,"<b>Рассылки</b>",parse_mode="HTML",
                                reply_markup=keyboard([[("Новая рассылка",PREFIX+"new")],
                                    [("Открыть черновик",PREFIX+"open")],
                                    [("Назад","admin_back_to_menu")]]))
            return
        if value==PREFIX+"new":
            if current is not None:
                await callback.answer("Сначала завершите текущую форму.",show_alert=True)
                return
            await callback.answer()
            await show(callback,state,AdminBroadcast.content,
                       "<b>Новая рассылка</b>\nОтправьте текст, фото с подписью или фото без текста.",
                       cancel_keyboard(),{"started":time.monotonic()})
            return
        fields=await state.get_data()
        if current not in STATES or not draft_fresh(fields):
            await callback.answer("Черновик закрыт.",show_alert=True)
            return
        if value==CANCEL:
            await callback.answer()
            await finish(callback,state,"Рассылка отменена. Ничего не отправлено пользователям.")
            return
        if current==AdminBroadcast.button.state and value==PREFIX+"skip":
            await callback.answer()
            fields["button"]=None
            await show(callback,state,AdminBroadcast.audience,"Выберите получателей:",audiences_keyboard(),fields)
            return
        if current==AdminBroadcast.audience.state and value.startswith(PREFIX+"aud_"):
            kind=value.removeprefix(PREFIX+"aud_")
            if kind not in AUDIENCES:
                await callback.answer("Неизвестный фильтр",show_alert=True)
                return
            await callback.answer()
            if kind=="individual":
                await show(callback,state,AdminBroadcast.individual,"Введите Telegram ID через пробел или запятую (до 100).",cancel_keyboard(),fields)
            else:
                await select(callback,state,kind)
            return
        if current==AdminBroadcast.schedule.state and value==PREFIX+"back_confirm":
            await callback.answer()
            await show(callback,state,AdminBroadcast.confirm,summary(fields),confirmation_keyboard(fields.get("due_at")),fields)
            return
        if current==AdminBroadcast.confirm.state:
            if value==PREFIX+"save":
                await callback.answer()
                try:
                    ref=await asyncio.to_thread(drafts.save,DB_PATH,"telegram",admin_id,
                        fields["message"],fields["photo"],fields.get("button"),fields["kind"],fields["ids"],
                        fields.get("due_at"),expected=fields.get("draft_ref"))
                    fields["draft_ref"]=ref
                except Exception:
                    await show(callback,state,AdminBroadcast.confirm,summary(fields)+"\n\nНе удалось сохранить черновик.",
                               confirmation_keyboard(fields.get("due_at")),fields)
                    return
                await finish(callback,state,"Черновик сохранён. Рассылка не запущена.")
                return
            if value==PREFIX+"schedule":
                await callback.answer()
                await show(callback,state,AdminBroadcast.schedule,
                           "Введите дату и время по Москве (UTC+3): ДД.ММ.ГГГГ ЧЧ:ММ. Не более 90 дней вперёд.",
                           keyboard([[("Назад",PREFIX+"back_confirm")],[("Отмена",CANCEL)]]),fields)
                return
            if value==PREFIX+"now":
                await callback.answer()
                fields["due_at"]=None
                await show(callback,state,AdminBroadcast.confirm,summary(fields),confirmation_keyboard(),fields)
                return
            if value==PREFIX+"audiences":
                await callback.answer()
                await show(callback,state,AdminBroadcast.audience,"Выберите получателей:",audiences_keyboard(),fields)
                return
            if value==PREFIX+"test":
                last=fields.get("last_test")
                now=time.monotonic()
                if last is not None and now-last<15:
                    await callback.answer("Повторите тест не раньше чем через 15 секунд",show_alert=True)
                    return
                fields["last_test"]=now
                await state.set_data(fields)
                await callback.answer("Отправляю только администратору")
                try:
                    await asyncio.wait_for(deliver_content(callback.bot,admin_id,fields["message"],fields["photo"],fields.get("button")),timeout=30)
                    notice="\n\nТест доставлен администратору. Массовая рассылка не запущена."
                except Exception as exc:
                    LOG.warning("Telegram broadcast test not confirmed: %s",type(exc).__name__)
                    notice="\n\nТест не подтверждён. Проверьте личный чат."
                await show(callback,state,AdminBroadcast.confirm,summary(fields)+notice,confirmation_keyboard(fields.get("due_at")),fields)
                return
            if value==PREFIX+"send":
                await callback.answer("Проверяю аудиторию")
                try:
                    targets=await asyncio.to_thread(recipients,fields["kind"],fields["ids"])
                    if targets!=fields["targets"]:
                        raise ValueError("Аудитория изменилась")
                except Exception:
                    await show(callback,state,AdminBroadcast.audience,"Список получателей изменился или недоступен. Выберите аудиторию заново.",audiences_keyboard(),fields)
                    return
                # Consume the draft before starting an irreversible delivery.
                await state.clear()
                try:
                    bid=enqueue_broadcast(fields["message"],fields["kind"],targets,fields["photo"],fields.get("button"),ids=fields["ids"],due_at=fields.get("due_at"),draft_ref=fields.get("draft_ref"))
                    result=f"Рассылка #{bid} принята. Отправка: {schedule_label(fields.get('due_at'))}. Результаты — в истории веб-админки."
                except Exception as exc:
                    LOG.warning("Telegram broadcast enqueue not confirmed: %s",type(exc).__name__)
                    result="Создание рассылки не подтверждено. Проверьте историю. Не повторяйте отправку вслепую."
                await finish(callback,state,result)
                return
        await callback.answer("Кнопка устарела.",show_alert=True)

    @router.message(AdminBroadcast.content)
    async def content(message:types.Message,state:FSMContext):
        if not private_admin(message,admin_id):
            return
        fields=await state.get_data()
        if not draft_fresh(fields) or not is_current_screen(message,fields.get(FORM_SCREEN),command=True):
            await state.clear()
            return
        if message.text=="/cancel":
            await finish(message,state,"Рассылка отменена.")
            return
        try:
            text,photo=await read_content(message)
        except Exception as exc:
            detail=escape(str(exc)) if isinstance(exc,ValueError) else "Не удалось обработать файл"
            await show(message,state,AdminBroadcast.content,detail+"\nОтправьте текст или фото заново.",cancel_keyboard(),fields)
            return
        fields.update(message=text,photo=photo)
        await show(message,state,AdminBroadcast.button,
                   "Добавить кнопку? Отправьте её название и HTTPS-ссылку на двух строках.",
                   keyboard([[("Без кнопки",PREFIX+"skip")],[("Отмена",CANCEL)]]),fields)

    @router.message(AdminBroadcast.button)
    async def button_input(message:types.Message,state:FSMContext):
        if not private_admin(message,admin_id):
            return
        fields=await state.get_data()
        if not draft_fresh(fields) or not is_current_screen(message,fields.get(FORM_SCREEN),command=True):
            await state.clear()
            return
        if message.text=="/cancel":
            await finish(message,state,"Рассылка отменена.")
            return
        parts=(message.text or "").splitlines()
        try:
            if len(parts)!=2:
                raise ValueError("Нужны две строки: название и HTTPS-ссылка")
            button=validate_button(*parts)
            if not button:
                raise ValueError("Введите кнопку или нажмите «Без кнопки»")
        except ValueError as exc:
            await show(message,state,AdminBroadcast.button,escape(str(exc)),
                       keyboard([[("Без кнопки",PREFIX+"skip")],[("Отмена",CANCEL)]]),fields)
            return
        fields["button"]=button
        await show(message,state,AdminBroadcast.audience,"Выберите получателей:",audiences_keyboard(),fields)

    @router.message(AdminBroadcast.individual)
    async def individual_input(message:types.Message,state:FSMContext):
        if not private_admin(message,admin_id):
            return
        fields=await state.get_data()
        if not draft_fresh(fields) or not is_current_screen(message,fields.get(FORM_SCREEN),command=True):
            await state.clear()
            return
        if message.text=="/cancel":
            await finish(message,state,"Рассылка отменена.")
            return
        await select(message,state,"individual",message.text or "")

    @router.message(AdminBroadcast.schedule)
    async def schedule_message(message:types.Message,state:FSMContext):
        if not private_admin(message,admin_id):
            return
        fields=await state.get_data()
        if not draft_fresh(fields) or not is_current_screen(message,fields.get(FORM_SCREEN),command=True):
            await state.clear()
            return
        if message.text=="/cancel":
            await finish(message,state,"Рассылка отменена.")
            return
        try:
            due=parse_schedule(message.text or "")
            if due is None:
                raise ValueError("Укажите дату и время")
        except ValueError as exc:
            await show(message,state,AdminBroadcast.schedule,escape(str(exc)),
                       keyboard([[("Назад",PREFIX+"back_confirm")],[("Отмена",CANCEL)]]),fields)
            return
        fields["due_at"]=due
        await show(message,state,AdminBroadcast.confirm,summary(fields),confirmation_keyboard(due),fields)

    @router.message(AdminBroadcast.audience)
    @router.message(AdminBroadcast.confirm)
    async def use_buttons(message:types.Message,state:FSMContext):
        if not private_admin(message,admin_id):
            return
        if message.text=="/cancel":
            await finish(message,state,"Рассылка отменена.")
            return
        await technical_notice(message,"Используйте кнопки текущей формы.")
        await clean_form_input(message)
