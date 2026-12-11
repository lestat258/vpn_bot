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
from broadcast_queue import recent_history, repeat_content
from broadcast_personalization import example_values, render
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


def audiences_keyboard(fields=None):
    rows=[[(label,PREFIX+"aud_"+kind)] for kind,label in AUDIENCES.items()]
    if fields and fields.get("kind") in AUDIENCES:
        rows.append([("Пропустить",PREFIX+"keep_audience")])
    return keyboard(rows+[[("Назад",PREFIX+"back_button")],[("Отмена",CANCEL)]])


def individual_keyboard(fields):
    rows=[[("Пропустить",PREFIX+"keep_individual")]] if fields.get("kind")=="individual" and fields.get("ids") else []
    return keyboard(rows+[[("Назад",PREFIX+"back_audience")],[("Отмена",CANCEL)]])


def content_keyboard(fields):
    rows=[[("Пропустить",PREFIX+"keep_content")]] if fields.get("message") or fields.get("photo") is not None else []
    return keyboard(rows+[[("Отмена",CANCEL)]])


def confirmation_keyboard(due=None):
    return keyboard([[("Отправить тест администратору",PREFIX+"test")],
                     [("Запланировать рассылку" if due is not None else "Подтвердить рассылку",PREFIX+"send")],
                     [("Изменить время" if due is not None else "Отложить отправку",PREFIX+"schedule")],
                     *([ [("Отправить сразу",PREFIX+"now")] ] if due is not None else []),
                     [("Сохранить / заменить черновик",PREFIX+"save")],
                     [("Выбрать другую аудиторию",PREFIX+"audiences")],
                     [("Изменить текст / фото",PREFIX+"edit_content"),("Изменить кнопку",PREFIX+"edit_button")],
                     [("Удалить фото",PREFIX+"remove_photo")],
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


def draft_card(fields):
    raw=fields.get("message")
    plain=validate_message(raw,photo=fields.get("photo") is not None) if raw is not None else None
    content="—" if plain is None else (escape(plain[:450])+("…" if len(plain)>450 else "") if plain else "без подписи")
    button=fields.get("button")
    label=escape(button[0][:100]) if button else ("Без кнопки" if "button" in fields else "—")
    audience=escape(AUDIENCES.get(fields.get("kind"),"—"))
    if fields.get("targets"):
        audience+=f" · {len(fields['targets'])}"
    return "\n".join(("<b>Рассылка</b>","",f"Текст: {content}",
        "Фото: "+("прикреплено" if fields.get("photo") is not None else ("нет" if "photo" in fields else "—")),
        "Кнопка: "+label,"Получатели: "+audience,
        "Отправка: "+schedule_label(fields.get("due_at"))))


async def show(event,state,target,text,markup,fields):
    if target!=AdminBroadcast.confirm:
        steps={AdminBroadcast.content.state:1,AdminBroadcast.button.state:2,AdminBroadcast.audience.state:3,
               AdminBroadcast.individual.state:3,AdminBroadcast.schedule.state:4}
        text=draft_card(fields)+f"\n\nШаг {steps[target.state]} из 4\n"+text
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
    button=render("",data.get("button"),example_values())[1]
    lines=["<b>Подтверждение рассылки</b>",
           f"Получатели: {escape(AUDIENCES[data['kind']])} · {len(data['targets'])}",
           "Отправка: "+schedule_label(data.get("due_at")),
           "Изображение: "+("прикреплено" if data["photo"] is not None else "нет"),
           "Текст: "+(escape(plain) if plain else "без подписи")]
    if button:
        lines.append("Кнопка: "+escape(button[0])+"\n"+escape(button[1][:256])+("…" if len(button[1])>256 else ""))
    else:
        lines.append("Кнопка: Без кнопки")
    lines.append("Персональные теги показаны на условном примере. Отправьте тест, чтобы увидеть точное сообщение в Telegram. Тест не запускает рассылку.")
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
                   audiences_keyboard(fields),fields)
        return
    fields.update(kind=kind,ids=ids,targets=targets)
    await show(event,state,AdminBroadcast.confirm,summary(fields),confirmation_keyboard(fields.get("due_at")),fields)


def button_keyboard(fields):
    rows=[[("Поделиться с другом",PREFIX+"share")]]
    if fields.get("button"):
        rows.append([("Пропустить",PREFIX+"keep_button")])
        rows.append([("Без кнопки",PREFIX+"skip")])
    else:
        rows.append([("Пропустить",PREFIX+"skip")])
    return keyboard(rows+[[("Назад",PREFIX+"back_content")],[("Отмена",CANCEL)]])


async def open_broadcast(callback,state,admin_id,value,current):
    if value.startswith((PREFIX+"history_",PREFIX+"repeat_")):
        if current is not None:
            await callback.answer("Сначала завершите текущую форму.",show_alert=True)
            return
        try:
            number=int(value.rsplit("_",1)[1])
            if value.startswith(PREFIX+"history_"):
                rows=await asyncio.to_thread(recent_history,DB_PATH)
                eligible=[r for r in rows if r[3] in ("sent","partial","failed","cancelled")]
                page_size=8
                if not 0<=number<=max(0,(len(eligible)-1)//page_size):
                    raise ValueError("Страница недоступна")
                visible=eligible[number*page_size:(number+1)*page_size]
                buttons=[]
                for bid,message,kind,status,sent,*_ in visible:
                    title=" ".join(message.split())[:36] or "Фото"
                    if status=="cancelled":
                        title="Отменена · "+title
                    buttons.append([(f"#{bid} · {title}",PREFIX+"repeat_"+str(bid))])
                nav=[]
                if number>0:
                    nav.append(("Назад",PREFIX+"history_"+str(number-1)))
                if (number+1)*page_size<len(eligible):
                    nav.append(("Далее",PREFIX+"history_"+str(number+1)))
                if nav:
                    buttons.append(nav)
                buttons.append([("К рассылкам",PREFIX+"start")])
                await callback.answer()
                await render_screen(callback.message,"<b>Повтор рассылки</b>\nВыберите завершённую рассылку из общей истории." if visible else "Нет завершённых рассылок.",parse_mode="HTML",reply_markup=keyboard(buttons))
                return
            saved=await asyncio.to_thread(repeat_content,DB_PATH,number)
            if not saved["message"] and saved["photo"] is None:
                raise ValueError("Исходное содержимое недоступно")
        except (ValueError,TypeError,sqlite3.Error):
            await callback.answer("Рассылка или история недоступна.",show_alert=True)
            return
        await callback.answer()
        fields={k:saved[k] for k in ("message","photo","button","kind","ids")}
        fields.update(started=time.monotonic(),due_at=None)
        notice=("Восстановлены сохранившиеся данные. Изображение и кнопка могли быть удалены.\n" if saved["legacy"] else "Рассылка скопирована без отправки.\n")
        await show(callback,state,AdminBroadcast.audience,notice+"Выберите получателей новой рассылки:",audiences_keyboard(fields),fields)
        return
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
                   audiences_keyboard(fields),fields)
        return
    if value==PREFIX+"start":
        if current is not None:
            await callback.answer("Сначала завершите текущую форму.",show_alert=True)
            return
        await callback.answer()
        await render_screen(callback.message,"<b>Рассылки</b>",parse_mode="HTML",
                            reply_markup=keyboard([[("Новая рассылка",PREFIX+"new")],
                                [("Открыть черновик",PREFIX+"open")],
                                [("Повторить рассылку",PREFIX+"history_0")],
                                [("Назад","admin_back_to_menu")]]))
        return
    if value==PREFIX+"new":
        if current is not None:
            await callback.answer("Сначала завершите текущую форму.",show_alert=True)
            return
        await callback.answer()
        await show(callback,state,AdminBroadcast.content,
                   "<b>Новая рассылка</b>\nОтправьте текст, фото с подписью или фото без текста. Теги: {referral_link}, {referral_share}, {referral_percent}, {referral_days}, {referral_count}.",
                   cancel_keyboard(),{"started":time.monotonic()})
        return


async def choose_audience(callback,state,fields,value):
    kind=value.removeprefix(PREFIX+"aud_")
    if kind not in AUDIENCES:
        await callback.answer("Неизвестный фильтр",show_alert=True)
        return
    await callback.answer()
    if kind=="individual":
        await show(callback,state,AdminBroadcast.individual,"Введите Telegram ID через пробел или запятую (до 100).",individual_keyboard(fields),fields)
    else:
        await select(callback,state,kind)
    return


async def confirm_broadcast(callback,state,admin_id,fields,value):
    if value in {PREFIX+"edit_content",PREFIX+"edit_button",PREFIX+"remove_photo"}:
        await callback.answer()
        if value==PREFIX+"edit_content":
            await show(callback,state,AdminBroadcast.content,
                "Отправьте новый текст или фото с подписью. При отправке только текста прежнее фото сохранится.",
                content_keyboard(fields),fields)
        elif value==PREFIX+"edit_button":
            await show(callback,state,AdminBroadcast.button,
                "Введите название и HTTPS-ссылку или тег {referral_link} / {referral_share} на двух строках.",
                button_keyboard(fields),fields)
        else:
            try:
                validate_message(fields["message"])
            except ValueError:
                await show(callback,state,AdminBroadcast.confirm,summary(fields)+"\n\nДобавьте текст перед удалением фото.",confirmation_keyboard(fields.get("due_at")),fields)
                return
            fields["photo"]=None
            await show(callback,state,AdminBroadcast.confirm,summary(fields),confirmation_keyboard(fields.get("due_at")),fields)
        return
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
                   keyboard([[("Пропустить",PREFIX+"back_confirm")],[("Отмена",CANCEL)]]),fields)
        return
    if value==PREFIX+"now":
        await callback.answer()
        fields["due_at"]=None
        await show(callback,state,AdminBroadcast.confirm,summary(fields),confirmation_keyboard(),fields)
        return
    if value==PREFIX+"audiences":
        await callback.answer()
        await show(callback,state,AdminBroadcast.audience,"Выберите получателей:",audiences_keyboard(fields),fields)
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
            await show(callback,state,AdminBroadcast.audience,"Список получателей изменился или недоступен. Выберите аудиторию заново.",audiences_keyboard(fields),fields)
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


def register(router,admin_id):
    @router.callback_query(F.data.startswith("bc23_"))
    async def action(callback:types.CallbackQuery,state:FSMContext):
        if not private_admin(callback,admin_id) or not callback_is_current(callback):
            await callback.answer("Откройте актуальный раздел админки.",show_alert=True)
            return
        value=callback.data
        current=await state.get_state()
        if value in {PREFIX+"open",PREFIX+"start",PREFIX+"new"} or value.startswith((PREFIX+"history_",PREFIX+"repeat_")):
            return await open_broadcast(callback,state,admin_id,value,current)
        fields=await state.get_data()
        if current not in STATES or not draft_fresh(fields):
            await callback.answer("Черновик закрыт.",show_alert=True)
            return
        if value==CANCEL:
            await callback.answer()
            await finish(callback,state,"Рассылка отменена. Ничего не отправлено пользователям.")
            return
        if current==AdminBroadcast.content.state and value==PREFIX+"keep_content":
            if not fields.get("message") and fields.get("photo") is None:
                await callback.answer("Нет сохранённого содержимого.",show_alert=True)
                return
            await callback.answer()
            await show(callback,state,AdminBroadcast.button,"Настройте кнопку рассылки.",button_keyboard(fields),fields)
            return
        if current==AdminBroadcast.button.state and value==PREFIX+"back_content":
            await callback.answer()
            await show(callback,state,AdminBroadcast.content,"Отправьте текст или фото. Пропуск сохраняет содержимое.",content_keyboard(fields),fields)
            return
        if current==AdminBroadcast.audience.state and value==PREFIX+"back_button":
            await callback.answer()
            await show(callback,state,AdminBroadcast.button,"Введите название и HTTPS-ссылку на двух строках.",button_keyboard(fields),fields)
            return
        if current==AdminBroadcast.individual.state and value==PREFIX+"back_audience":
            await callback.answer()
            await show(callback,state,AdminBroadcast.audience,"Выберите получателей:",audiences_keyboard(fields),fields)
            return
        if current==AdminBroadcast.audience.state and value==PREFIX+"keep_audience":
            if fields.get("kind") not in AUDIENCES:
                await callback.answer("Выберите аудиторию.",show_alert=True)
                return
            await callback.answer()
            await select(callback,state,fields["kind"],fields.get("ids",""))
            return
        if current==AdminBroadcast.individual.state and value==PREFIX+"keep_individual":
            if fields.get("kind")!="individual" or not fields.get("ids"):
                await callback.answer("Введите список получателей.",show_alert=True)
                return
            await callback.answer()
            await select(callback,state,"individual",fields["ids"])
            return
        if current==AdminBroadcast.button.state and value in {PREFIX+"skip",PREFIX+"share",PREFIX+"keep_button"}:
            if value==PREFIX+"keep_button" and not fields.get("button"):
                await callback.answer("Кнопка недоступна.",show_alert=True)
                return
            await callback.answer()
            if value==PREFIX+"skip":
                fields["button"]=None
            elif value==PREFIX+"share":
                fields["button"]=validate_button("Поделиться с другом","{referral_share}")
            await show(callback,state,AdminBroadcast.audience,"Выберите получателей:",audiences_keyboard(fields),fields)
            return
        if current==AdminBroadcast.audience.state and value.startswith(PREFIX+"aud_"):
            return await choose_audience(callback,state,fields,value)
        if current==AdminBroadcast.schedule.state and value==PREFIX+"back_confirm":
            await callback.answer()
            await show(callback,state,AdminBroadcast.confirm,summary(fields),confirmation_keyboard(fields.get("due_at")),fields)
            return
        if current==AdminBroadcast.confirm.state:
            return await confirm_broadcast(callback,state,admin_id,fields,value)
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
            if photo is None and fields.get("photo") is not None:
                photo=fields["photo"]
                validate_message(text,photo=True)
        except Exception as exc:
            detail=escape(str(exc)) if isinstance(exc,ValueError) else "Не удалось обработать файл"
            await show(message,state,AdminBroadcast.content,detail+"\nОтправьте текст или фото заново.",content_keyboard(fields),fields)
            return
        fields.update(message=text,photo=photo)
        await show(message,state,AdminBroadcast.button,
                   "Добавить кнопку? Отправьте название и HTTPS-ссылку или тег {referral_link} / {referral_share} на двух строках.",
                   button_keyboard(fields),fields)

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
                raise ValueError("Введите кнопку или нажмите «Пропустить»")
        except ValueError as exc:
            await show(message,state,AdminBroadcast.button,escape(str(exc)),
                       button_keyboard(fields),fields)
            return
        fields["button"]=button
        await show(message,state,AdminBroadcast.audience,"Выберите получателей:",audiences_keyboard(fields),fields)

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
                       keyboard([[("Пропустить",PREFIX+"back_confirm")],[("Отмена",CANCEL)]]),fields)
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
