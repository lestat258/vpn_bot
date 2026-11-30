"""Read-only Telegram screens for personal referral achievements."""
from decimal import Decimal
from date_display import display_date
from html import escape
import sqlite3
import time
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from referral_accrual import snapshot


def days(n):
    return format(Decimal(n)/100,".2f").rstrip("0").rstrip(".").replace(".",",")


def keyboard(*buttons):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=label,callback_data=action)] for label,action in buttons])


def screen(path,user_id,username,page):
    back=("🔙 Назад","referral_main")
    try:
        s=snapshot(path,user_id)
    except (sqlite3.Error,ValueError,TypeError):
        return "⚠️ Реферальная статистика временно недоступна.",keyboard(("🔙 Назад","back_to_main"))
    threshold,name,rate=s["current"]
    if page=="levels":
        lines=["🏆 <b>Уровни и условия</b>",""]
        for i,(target,label,percent) in enumerate(s["levels"],1):
            mark="✅" if target<=s["paid"] else "🔒"
            suffix=" — ваш уровень" if target==threshold else ""
            lines.append(f"{mark} {i}. <b>{escape(label)}</b> — {percent}%{suffix}\nОт {target} платящих друзей")
        lines.extend(["","<b>Как это работает?</b>",
                      "Приглашайте друзей и получайте бонусные дни за каждую их платную покупку и продление.",
                      "Чем больше платящих друзей, тем выше уровень и вознаграждение.",
                      "Дни автоматически добавляются к действующему ключу. Бонус округляется вверх."])
        return "\n".join(lines),keyboard(back)
    if page=="history":
        lines=["📊 <b>История начислений</b>","Последние 10 операций:"]
        for date,action,duration,percent,units,valid in s["history"]:
            label="Продление" if action=="renew" else "Покупка"
            state=f"+{days(units)} дн." if valid else "На сверке"
            lines.append(f"\n{escape(display_date(date))} · {label} на {duration} дн.\n{percent}% · <b>{state}</b>")
        if not s["history"]:
            lines.append("\nНачислений пока нет.")
        return "\n".join(lines),keyboard(back)
    if page=="spend":
        text=(f"🎁 <b>Бонусные дни</b>\n\nВсего заработано: {days(s['centidays'])} дн.\n"
              f"Добавлено к ключам: {days(s['applied_centidays'])} дн.\n"
              f"Ожидают добавления: {days(max(0,s['centidays']-s['applied_centidays']))} дн.")
        if s["centidays"]<s["applied_centidays"]:
            text+=f"\n\nСледующие {days(s['applied_centidays']-s['centidays'])} бонусных дн. будут учтены в счёт ранее предоставленных дней по возвращённым платежам."
        if not s["application_enabled"]:
            text+="\n\nАвтоматическое продление пока не активировано."
        else:
            text+="\n\nДни добавляются автоматически к действующему ключу."
        from referral_redemption import key_choices
        try:
            choices,selected=key_choices(path,user_id,time.time_ns()//1000000)
        except (sqlite3.Error,ValueError,TypeError):
            return text+"\n\nВыбор ключа временно недоступен.",keyboard(back)
        if selected is not None:
            text+=f"\n\nОсновной ключ: №{selected}" if any(sid==selected for sid,_ in choices) else "\n\nОсновной ключ недоступен. Выберите действующий ключ."
        elif len(choices)==1:
            text+=f"\n\nБонусы будут добавляться к ключу №{choices[0][0]}."
        elif len(choices)>1:
            text+="\n\nВыберите основной ключ для бонусов."
        else:
            text+="\n\nНет действующего ключа. Бонусы сохраняются."
        buttons=[("🔑 Выбрать основной ключ","referral_primary")] if choices and (len(choices)>1 or selected is not None) else []
        return text,keyboard(*buttons,back)
    if page=="primary":
        from referral_redemption import key_choices
        try:
            choices,selected=key_choices(path,user_id,time.time_ns()//1000000)
        except (sqlite3.Error,ValueError,TypeError):
            return "⚠️ Выбор ключа временно недоступен.",keyboard(("🔙 Назад","referral_spend"))
        lines=["🔑 <b>Основной ключ для бонусов</b>","Выберите, какой ключ будет автоматически продлеваться."]
        buttons=[]
        for sid,end in choices:
            mark="✅ " if sid==selected else ""
            buttons.append((f"{mark}Ключ №{sid} · до {display_date(end)}",f"referral_primary_set:{sid}"))
        if not choices:
            lines.append("Нет действующих ключей.")
        return "\n\n".join(lines),keyboard(*buttons,("🔙 Назад","referral_spend"))
    lines=["🎁 <b>Реферальная программа</b>","",
           f"🏅 Ваш уровень: <b>{escape(name)}</b>",
           f"Вознаграждение: <b>{rate}%</b>","",
           f"👥 Приглашено друзей: {s['invited']}",
           f"💳 Платящие рефералы: {s['paid']}",
           f"🎁 Подтверждено бонусов: {days(s['centidays'])} дн.",
           f"📅 Начислено за месяц: {days(s['month_centidays'])} дн.",""]
    if s["next"]:
        target,label,percent=s["next"]
        filled=min(10,s["paid"]*10//target)
        lines.extend([f"Следующий уровень: <b>{escape(label)}</b> ({percent}%)",
                      "▓"*filled+"░"*(10-filled)+f" {s['paid']}/{target}",
                      f"Ещё {target-s['paid']} платящих друзей до повышения."])
    else:
        lines.append("🏆 Достигнут максимальный уровень!")
    lines.extend(["","🔗 Ваша ссылка:",f"<code>https://t.me/{escape(username)}?start=ref_{user_id}</code>"])
    if not s["enabled"]:
        lines.append("\n⚠️ Начисление пока не активировано.")
    return "\n".join(lines),keyboard(("🏆 Все уровни и условия","referral_levels"),
        ("🎁 Бонусные дни","referral_spend"),("📊 История начислений","referral_history"),
        ("🔙 Назад","back_to_main"))
