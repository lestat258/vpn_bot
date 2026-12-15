"""Screen-scoped administrative forms with step-by-step navigation.

Only these form states are managed here. Other admin workflows retain their
existing routing until separately migrated.
"""
import secrets
from html import escape
from aiogram import BaseMiddleware, types
from states import AddTariff, EditTariff, EditText, AddServer, SendMessageToUser, AdminAddKey, AdminExtendKey, AdminEditKeyTerms, AdminDeposit, AdminWithdraw
from aiogram.exceptions import TelegramAPIError
from form_navigation import is_current_screen, menu_navigation, FORM_SCREEN
from screen_navigation import render_screen, render_command, clean_form_input, _key, _read

PARENTS = {s.state: "admin_tariffs" for s in (*AddTariff.__all_states__, *EditTariff.__all_states__)}
PARENTS[EditText.waiting.state] = "admin_texts"
SELECT = EditTariff.tariff_id.state
PARENTS.update({s.state: "admin_servers_menu" for s in AddServer.__all_states__})
SEND = SendMessageToUser.message_text.state
PARENTS[SEND] = "admin_users"
ISSUE_SELECT=AdminAddKey.tariff_id.state
SELECT_STATES={SELECT,ISSUE_SELECT}
BALANCE_STATES={s.state for s in (*AdminDeposit.__all_states__,*AdminWithdraw.__all_states__)}
BALANCE_CONFIRM_STATES={AdminDeposit.confirm.state,AdminWithdraw.confirm.state}
CONFIRM_STATES={AdminAddKey.confirm.state,AdminExtendKey.confirm.state,AdminEditKeyTerms.confirm.state}|BALANCE_CONFIRM_STATES
PARENTS.update({s:"admin_users" for s in BALANCE_STATES})
PARENTS.update({s.state:"admin_users" for s in (*AdminAddKey.__all_states__,*AdminExtendKey.__all_states__,*AdminEditKeyTerms.__all_states__)})
STARTS = {"admin_add_tariff", "admin_edit_tariff", "admin_add_server"}


def parent_for(current, fields):
    if current in BALANCE_STATES:
        user=fields.get("user_id")
        if type(user) is int and user>0:
            return f"user_balance_{user}"
    if current.startswith(("AdminExtendKey:","AdminEditKeyTerms:")):
        sub=fields.get("subscription_id")
        if type(sub) is int and sub>0:
            return f"admin_key_detail_{sub}"
    if current == SEND or current.startswith("AdminAddKey:"):
        user = fields.get("user_id")
        if type(user) is int and user > 0:
            return f"user_back_to_{user}"
    return PARENTS[current]
PROMPT = "admin_form_prompt"
HISTORY = "admin_form_history"
BACK_TOKEN = "admin_form_back"
SKIP_TOKEN = "admin_form_skip_token"
TARIFF_SKIP_STATES = {s.state for s in EditTariff.__all_states__ if s.state != SELECT}
KEY_ISSUE_STATES = {AdminAddKey.days.state,AdminAddKey.traffic.state,AdminAddKey.ip_limit.state,AdminAddKey.device_limit.state}
KEY_EDIT_STATES = {AdminEditKeyTerms.days.state,AdminEditKeyTerms.traffic.state,AdminEditKeyTerms.ip_limit.state}
KEY_SKIP_STATES = KEY_ISSUE_STATES | KEY_EDIT_STATES
SERVER_INPUT_STATES = {s.state for s in AddServer.__all_states__}
SKIP_STATES = TARIFF_SKIP_STATES | KEY_SKIP_STATES | {EditText.waiting.state}
SELECT_KEYBOARD = "admin_form_select_keyboard"
CONFIRM_TOKEN = "admin_form_confirm_token"
STATES = {s.state:s for group in (AddTariff,EditTariff,EditText,AddServer,SendMessageToUser,AdminAddKey,AdminExtendKey,AdminEditKeyTerms,AdminDeposit,AdminWithdraw)
          for s in group.__all_states__}
INPUT_FIELDS = {
    s.state:k for group,keys in (
        (AddTariff,("name","price","days","traffic","ip_limit","device_limit")),
        (EditTariff,("tariff_id","name","price","days","traffic","ip_limit","device_limit")),
        (AddServer,("name","url")),
        (AdminAddKey,("user_id","tariff_id","days","traffic_gb","ip_limit","device_limit")),
        (AdminExtendKey,("days",)),
        (AdminEditKeyTerms,("days","traffic_gb","ip_limit")),
        (AdminDeposit,("amount",)),
        (AdminWithdraw,("amount",)),
    ) for s,k in zip(group.__all_states__,keys)
}


TARIFF_FIELDS = (
    ("name","📛 Название"),
    ("price","💰 Цена"),
    ("days","📅 Дней"),
    ("traffic","📊 Трафик"),
    ("ip_limit","Технический IP"),
    ("device_limit","📱 Устройства"),
)
TARIFF_INPUT_STATES={s.state for s in AddTariff.__all_states__}|TARIFF_SKIP_STATES


def tariff_field_display(field,value):
    if field=="name":
        value=str(value)
        return escape(value if len(value)<=300 else value[:299]+"…")
    if field=="price":
        return f"{value:.2f} ₽"
    if field=="days":
        return str(value)
    if field=="traffic":
        return f"{value:g} ГБ" if value else "∞ ГБ"
    if field in ("ip_limit","device_limit"):
        return str(value) if value else "Без ограничений"
    raise ValueError("Unknown tariff field")


KEY_FIELDS=(("days","Срок"),("traffic_gb","Трафик"),("ip_limit","Технический IP"))
ISSUE_FIELDS=KEY_FIELDS+(("device_limit","Лимит устройств"),)


def key_field_display(field,value,*,editing=False,original_date=None):
    if field=="days":
        if value=="/skip":
            return original_date
        return "Бессрочно" if value==0 else f"{value} дн."+(" с текущего дня" if editing else "")
    if field=="traffic_gb":
        return f"{value:g} ГБ" if value else "Без ограничений"
    return str(value) if value else "Без ограничений"


def key_form_text(current,fields,prompt,error=None):
    from date_display import display_date
    editing=current in KEY_EDIT_STATES
    active=INPUT_FIELDS[current]
    field_defs=KEY_FIELDS if editing else ISSUE_FIELDS
    index=next(i for i,(key,_) in enumerate(field_defs) if key==active)
    if editing:
        snap=fields["snapshot"]
        date="Бессрочно" if not snap["end"] else display_date(snap["end"],with_time=True)
        defaults=("/skip",snap["traffic_gb"],snap["ip_limit"])
        lines=["<b>Редактирование ключа</b>",f"Шаг {index+1} из 3","",
               "Ключ: "+escape(snap["email"].removeprefix("user_"))]
    else:
        date=None
        tariff=fields["tariff"]
        defaults=(*tariff[3:6],tariff[6] if len(tariff)==7 else 0)
        lines=["<b>Выдача нового ключа</b>",f"Шаг {index+1} из 4","",
               f"Пользователь: {fields['user_id']}","Тариф: "+escape(str(tariff[1]))]
    def shown(key,value):
        return key_field_display(key,value,editing=editing,original_date=date)
    for i,(key,label) in enumerate(field_defs):
        lines.append(f"{label}: "+(shown(key,fields[key]) if i<index and key in fields else "—"))
    lines.append("")
    if error:
        lines.extend((error,""))
    if active in fields:
        lines.append("Ранее введено: "+shown(active,fields[active]))
    lines.append(("Текущее значение: " if editing else "Значение тарифа: ")+shown(active,defaults[index]))
    lines.extend((prompt,"Пропустить — "+("оставить текущее значение." if editing else "использовать значение тарифа.")))
    return "\n".join(lines)


def server_form_text(current,fields,prompt,error=None):
    index=(AddServer.name.state,AddServer.url.state,AddServer.token.state).index(current)
    lines=["<b>Добавление сервера</b>",f"Шаг {index+1} из 3",""]
    for i,(field,label) in enumerate((("name","Название"),("url","Адрес панели"),("token","API Token"))):
        value=escape(str(fields[field])[:300]) if i<index and field!="token" and field in fields else "—"
        lines.append(label+": "+value)
    lines.append("")
    if error:
        lines.extend((error,""))
    field=INPUT_FIELDS.get(current)
    if field and field in fields:
        lines.append("Ранее введено: "+escape(str(fields[field])[:300]))
    lines.append(prompt)
    return "\n".join(lines)


def form_text(current,fields,prompt,*,error=None):
    if current in KEY_SKIP_STATES:
        return key_form_text(current,fields,prompt,error)
    if current in SERVER_INPUT_STATES:
        return server_form_text(current,fields,prompt,error)
    if current not in TARIFF_INPUT_STATES:
        return (error+"\n\n" if error else "")+prompt
    editing=current in TARIFF_SKIP_STATES
    active=INPUT_FIELDS[current]
    index=next(i for i,(key,_) in enumerate(TARIFF_FIELDS) if key==active)
    old=fields.get("tariff") if editing else None
    lines=[f"✏️ <b>{'Редактирование тарифа' if editing else 'Создание тарифа'}</b>",
           f"Шаг {index+1} из {len(TARIFF_FIELDS)}",""]
    for i,(key,label) in enumerate(TARIFF_FIELDS):
        value=(tariff_field_display(key,fields[key]) if i<index and key in fields else "—")
        lines.append(f"{label}: {value}")
    lines.append("")
    if error:
        lines.extend((error,""))
    if active in fields:
        lines.append(f"Ранее введено: {tariff_field_display(active,fields[active])}")
    if old is not None:
        lines.append(f"Текущее значение: {tariff_field_display(active,fields["old_device_limit"] if active=="device_limit" else old[index+1])}")
    lines.append(prompt)
    return "\n".join(lines)


def active_keyboard(current,fields):
    parent=parent_for(current,fields)
    buttons=[]
    if fields.get(HISTORY):
        buttons.append([types.InlineKeyboardButton(text="⬅️ Назад",callback_data=fields[BACK_TOKEN])])
    if current in SKIP_STATES:
        buttons.insert(0,[types.InlineKeyboardButton(text="Пропустить",callback_data=fields[SKIP_TOKEN])])
    if current in CONFIRM_STATES:
        buttons.insert(0,[types.InlineKeyboardButton(text="✅ Подтвердить",callback_data=fields[CONFIRM_TOKEN])])
    if current in SELECT_STATES and fields.get(SELECT_KEYBOARD):
        for row in fields[SELECT_KEYBOARD]["inline_keyboard"]:
            buttons.append([types.InlineKeyboardButton(**b) for b in row
                            if b.get("callback_data")!=parent])
        buttons=[row for row in buttons if row]
    buttons.append([types.InlineKeyboardButton(text="❌ Отмена",callback_data=parent)])
    return types.InlineKeyboardMarkup(inline_keyboard=buttons)


def new_back_token(fields,current):
    if current in SKIP_STATES:
        prefix="admin_key_skip_" if current in KEY_SKIP_STATES else ("admin_text_skip_" if current==EditText.waiting.state else "admin_form_skip_")
        fields[SKIP_TOKEN]=prefix+secrets.token_hex(12)
    else:
        fields.pop(SKIP_TOKEN,None)
    if fields.get(HISTORY):
        fields[BACK_TOKEN]="admin_form_back_"+secrets.token_hex(12)
    else:
        fields.pop(BACK_TOKEN,None)
    return fields


def snapshot(current,fields):
    return {"state":current,"data":{k:v for k,v in fields.items()
            if k not in (HISTORY,BACK_TOKEN,FORM_SCREEN,CONFIRM_TOKEN,SKIP_TOKEN)}}


async def go_back(callback,state,current,fields):
    history=fields.get(HISTORY,[])
    if not history:
        await callback.answer("Предыдущего шага нет.",show_alert=True)
        return
    frame=history[-1]
    previous=frame["state"]
    restored={**frame["data"],HISTORY:history[:-1]}
    field=INPUT_FIELDS.get(previous)
    prompt=restored[PROMPT]
    if previous not in SELECT_STATES and field and field in fields:
        restored[field]=fields[field]
        if previous not in TARIFF_INPUT_STATES | KEY_SKIP_STATES | SERVER_INPUT_STATES:
            value=str(fields[field])[:500]
            prompt+=f"\n\nРанее введено: {value}\nВведите значение заново."
    new_back_token(restored,previous)
    await render_screen(callback.message,form_text(previous,restored,prompt),reply_markup=active_keyboard(previous,restored))
    restored[FORM_SCREEN]=tracked_id(callback.message,command=False)
    await state.set_data(restored)
    await state.set_state(STATES[previous])
    await callback.answer()



def back_keyboard(parent):
    return types.InlineKeyboardMarkup(inline_keyboard=[
        [types.InlineKeyboardButton(text="⬅️ Назад", callback_data=parent)]
    ])


def callback_is_current(event):
    message = event.message
    if not is_current_screen(message, getattr(message, "message_id", None)):
        return False
    markup = getattr(message, "reply_markup", None)
    return any(getattr(button, "callback_data", None) == event.data
               for row in (getattr(markup, "inline_keyboard", None) or [])
               for button in row)


def private_admin(event, admin_id):
    message = getattr(event, "message", event)
    chat = getattr(message, "chat", None)
    return (getattr(getattr(event, "from_user", None), "id", None) == admin_id
            and getattr(chat, "type", None) == "private"
            and getattr(chat, "id", None) == admin_id)


def tracked_id(message, *, command):
    key = _key(message, command=command)
    row = _read(key) if key else None
    if not row:
        raise RuntimeError("Administrative form has no active screen")
    return row[0]


async def begin(callback, state, target, text, *, fields=None, keyboard=None):
    current=await state.get_state()
    old=await state.get_data()
    data={**(fields or {}),PROMPT:text,HISTORY:[]}
    if ((current==SELECT and target.state==EditTariff.name.state)
            or (current==ISSUE_SELECT and target.state==AdminAddKey.days.state)):
        data[HISTORY]=[*old.get(HISTORY,[]),snapshot(current,old)]
    if keyboard is not None:
        data[SELECT_KEYBOARD]=keyboard.model_dump(exclude_none=True)
    new_back_token(data,target.state)
    await state.clear()
    await render_screen(callback.message,form_text(target.state,data,text),reply_markup=active_keyboard(target.state,data))
    data[FORM_SCREEN]=tracked_id(callback.message,command=False)
    await state.set_data(data)
    await state.set_state(target)
    await callback.answer()


async def step(message, state, target, text, *, callback=None, **fields):
    current=await state.get_state()
    old=await state.get_data()
    data={**old,**fields,PROMPT:text,HISTORY:[*old.get(HISTORY,[]),snapshot(current,old)]}
    if target.state in CONFIRM_STATES:
        prefix="admin_balance_apply_" if target.state in BALANCE_CONFIRM_STATES else "admin_key_apply_"
        data[CONFIRM_TOKEN]=prefix+secrets.token_hex(12)
    new_back_token(data,target.state)
    text=form_text(target.state,data,text)
    if callback is not None:
        await render_screen(callback.message,text,reply_markup=active_keyboard(target.state,data))
        data[FORM_SCREEN]=tracked_id(callback.message,command=False)
    else:
        await render_command(message,text,reply_markup=active_keyboard(target.state,data))
        data[FORM_SCREEN]=tracked_id(message,command=True)
    await state.set_data(data)
    await state.set_state(target)


async def retry(message, state, error, *, callback=None):
    current=await state.get_state()
    data=await state.get_data()
    text=form_text(current,data,data[PROMPT],error=error)
    new_back_token(data,current)
    if callback is not None:
        await render_screen(callback.message,text,reply_markup=active_keyboard(current,data))
        data[FORM_SCREEN]=tracked_id(callback.message,command=False)
    else:
        await render_command(message,text,reply_markup=active_keyboard(current,data))
        data[FORM_SCREEN]=tracked_id(message,command=True)
    await state.set_data(data)


async def finish(message, state, text, *, clean_cancel=False, callback=None):
    current = await state.get_state()
    parent = parent_for(current, await state.get_data())
    # Clear before displaying result: an ambiguous Telegram response must not
    # repeat an already committed administrative operation.
    await state.clear()
    if callback is not None:
        await render_screen(callback.message,text,reply_markup=back_keyboard(parent))
    else:
        await render_command(message, text, reply_markup=back_keyboard(parent), clean_cancel=clean_cancel)


class AdminFormNavigation(BaseMiddleware):
    def __init__(self, admin_id):
        self.admin_id = admin_id

    async def __call__(self, handler, event, data):
        # Dismissing an updater notice never changes the current form.
        if getattr(event, "data", None) == "upd_dismiss":
            from callback_navigation import notice_button
            if notice_button(getattr(event, "message", None), event.data):
                return await handler(event, data)
        state = data.get("state")
        if state is None:
            return await handler(event, data)
        current = await state.get_state()
        callback = hasattr(event, "data") and hasattr(event, "message")
        if callback:
            value = event.data or ""
            select = value.startswith(("admin_edit_tariff_select_","admin_tariff_select_"))
            start = value in STARTS or value.startswith(("edittext_", "user_send_message_","user_add_key_","admin_extend_key_","admin_edit_key_terms_","user_deposit_","user_withdraw_"))
            if current not in PARENTS:
                if value.startswith(("admin_form_back_","admin_form_skip_","admin_key_skip_","admin_text_skip_","admin_key_apply_","admin_balance_apply_","admin_balance_cancel_")):
                    await event.answer("Форма уже закрыта. Откройте её заново.",show_alert=True)
                    return
                if start or select:
                    if (current is not None or select or not private_admin(event, self.admin_id)
                            or not callback_is_current(event)):
                        await event.answer("Откройте актуальный раздел админки.", show_alert=True)
                        return
                return await handler(event, data)
            stored = (await state.get_data()).get(FORM_SCREEN)
            if (not private_admin(event, self.admin_id)
                    or getattr(event.message, "message_id", None) != stored
                    or not callback_is_current(event)):
                await event.answer("Откройте актуальную форму.", show_alert=True)
                return
            fields=await state.get_data()
            if value.startswith("admin_form_back_"):
                if value!=fields.get(BACK_TOKEN):
                    await event.answer("Кнопка устарела.",show_alert=True)
                    return
                await go_back(event,state,current,fields)
                return
            if value.startswith(("admin_form_skip_","admin_key_skip_","admin_text_skip_")):
                if current in SKIP_STATES and value==fields.get(SKIP_TOKEN):
                    return await handler(event,data)
                await event.answer("Кнопка устарела.",show_alert=True)
                return
            if value == parent_for(current, fields):
                await state.clear()
                data["raw_state"] = None
                return await handler(event, data)
            if ((current==SELECT and value.startswith("admin_edit_tariff_select_"))
                    or (current==ISSUE_SELECT and value.startswith("admin_tariff_select_"))
                    or (current in CONFIRM_STATES and value==fields.get(CONFIRM_TOKEN))):
                return await handler(event, data)
            await event.answer("Завершите ввод или нажмите «Отмена».", show_alert=True)
            return
        if current not in PARENTS:
            return await handler(event, data)
        if not private_admin(event, self.admin_id):
            await state.clear()
            return
        text = getattr(event, "text", None)
        if menu_navigation(text):
            await state.clear()
            data["raw_state"] = None
            return await handler(event, data)
        stored = (await state.get_data()).get(FORM_SCREEN)
        if not is_current_screen(event, stored, command=True):
            await state.clear()
            from screen_navigation import technical_notice
            await technical_notice(event,"Форма устарела. Откройте её заново.")
            return
        if text == "/cancel":
            await finish(event, state, "Ввод отменён. Изменения не сохранены.", clean_cancel=True)
            return
        if current in SELECT_STATES or current in CONFIRM_STATES:
            await retry(event,state,"Используйте кнопки формы.")
            await clean_form_input(event)
            return
        if not isinstance(text, str) or not text.strip():
            await retry(event, state, "❌ Отправьте текст.")
            await clean_form_input(event)
            return
        if text.startswith("/") and not (text == "/skip" and (current.startswith(("EditTariff:","AdminEditKeyTerms:")) or current in (AdminAddKey.days.state,AdminAddKey.traffic.state,AdminAddKey.ip_limit.state))):
            await retry(event, state, "❌ Команда не относится к этой форме.")
            await clean_form_input(event)
            return
        result=await handler(event,data)
        # API token handler already performs immediate sensitive-input cleanup
        # and warns explicitly on failure; do not make a second delete call.
        if current!=AddServer.token.state:
            await clean_form_input(event)
        return result
