"""Read-only Telegram screens for personal referral achievements."""
from decimal import Decimal
from date_display import display_date
from html import escape
import sqlite3
import time
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from referral_accrual import snapshot
from customer_texts import render, Fragment
from referral_invitation import invitation_text, share_url


def days(n):
    return format(Decimal(n)/100,".2f").rstrip("0").rstrip(".").replace(".",",")


def paying_friends(count):
    tail=count%100
    unit=count%10
    noun=("платящий друг" if unit==1 and tail!=11 else
          "платящих друга" if 2<=unit<=4 and not 12<=tail<=14 else "платящих друзей")
    return f"{count} {noun}"


def keyboard(*buttons):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=label,callback_data=action)] for label,action in buttons])


def screen(path,user_id,username,page):
    back=("⬅️ Назад","referral_main")
    try:
        s=snapshot(path,user_id)
    except (sqlite3.Error,ValueError,TypeError):
        return "⚠️ Реферальная статистика временно недоступна.",keyboard(("⬅️ Назад","back_to_main"))
    threshold,name,rate=s["current"]
    policy_note="\n\nУровень зависит от друзей с действующей платной подпиской. При окончании срока уровень пересчитывается; ранее заработанные дни сохраняются." if s.get("active_tiers") else ""
    if page=="levels":
        lines=["🏆 <b>Уровни и условия</b>",""]
        for i,(target,label,percent) in enumerate(s["levels"],1):
            mark="✅" if target<=s["paid"] else "🔒"
            suffix=" — ваш уровень" if target==threshold else ""
            lines.append(f"{mark} {i}. <b>{escape(label)}</b> — {percent}%{suffix}\nПлатящих друзей: от {target}")
        lines.extend(["",render(path,"text_referral_terms")])
        availability=("\n\nНачисление бонусов пока не активировано." if not s["enabled"] else
                      "\n\nАвтоматическое применение бонусов пока не активировано." if not s["application_enabled"] else "")
        return "\n".join(lines)+policy_note+availability,keyboard(back)
    if page=="history":
        lines=[]
        for date,action,duration,percent,units,valid in s["history"]:
            label="Продление" if action=="renew" else "Покупка"
            state=f"+{days(units)} дн." if valid else "На сверке"
            lines.append(f"\n{escape(display_date(date))} · {label} на {duration} дн.\n{percent}% · <b>{state}</b>")
        if not s["history"]:
            lines.append("\nНачислений пока нет.")
        return render(path,"text_referral_history",history=Fragment("\n".join(lines))),keyboard(back)
    if page=="spend":
        text=""
        def spend_text(details):
            return render(path,"text_referral_spend",earned_days=days(s["centidays"]),applied_days=days(s["applied_centidays"]),
                available_days=days(max(0,s["centidays"]-s["applied_centidays"])),application_details=Fragment(details))
        if s["centidays"]<s["applied_centidays"]:
            text+=f"\n\nСледующие {days(s['applied_centidays']-s['centidays'])} бонусных дн. будут учтены в счёт ранее предоставленных дней по возвращённым платежам."
        if not s["application_enabled"]:
            text+="\n\nАвтоматическое применение бонусов пока не активировано."
        else:
            text+="\n\nДни добавляются автоматически к действующему ключу."
        from referral_redemption import key_choices
        try:
            choices,selected=key_choices(path,user_id,time.time_ns()//1000000)
            from subscription_renewal import owned_key_names, display_key_name
            names=owned_key_names(path,user_id) if choices else {}
        except (sqlite3.Error,ValueError,TypeError):
            return spend_text(text+"\n\nВыбор ключа временно недоступен."),keyboard(back)
        if selected is not None:
            text+=f"\n\nОсновной ключ: {escape(display_key_name(names.get(selected)))}" if any(sid==selected for sid,_ in choices) else "\n\nОсновной ключ недоступен. Выберите действующий ключ."
        elif len(choices)==1:
            text+=f"\n\nБонусы будут добавляться к ключу {escape(display_key_name(names.get(choices[0][0])))}."
        elif len(choices)>1:
            text+="\n\nВыберите основной ключ для бонусов."
        else:
            text+="\n\nНет доступного срочного ключа для бонусного продления. Бонусы сохраняются."
        buttons=[("🔑 Выбрать основной ключ","referral_primary")] if choices and (len(choices)>1 or selected is not None) else []
        return spend_text(text),keyboard(*buttons,back)
    if page=="primary":
        from referral_redemption import key_choices
        try:
            choices,selected=key_choices(path,user_id,time.time_ns()//1000000)
            from subscription_renewal import owned_key_names, display_key_name
            names=owned_key_names(path,user_id) if choices else {}
        except (sqlite3.Error,ValueError,TypeError):
            return "⚠️ Выбор ключа временно недоступен.",keyboard(("⬅️ Назад","referral_spend"))
        lines=[]
        buttons=[]
        for sid,end in choices:
            mark="✅ " if sid==selected else ""
            buttons.append((f"{mark}{display_key_name(names.get(sid))} · до {display_date(end)}",f"referral_primary_set:{sid}"))
        if not choices:
            lines.append("\n\nНет действующих ключей.")
        return render(path,"text_referral_primary",key_availability=Fragment("".join(lines))),keyboard(*buttons,("⬅️ Назад","referral_spend"))
    lines=[]
    if s["next"]:
        target,label,percent=s["next"]
        filled=min(10,s["paid"]*10//target)
        lines.extend([f"Следующий уровень: <b>{escape(label)}</b> ({percent}%)",
                      "▓"*filled+"░"*(10-filled)+f" {s['paid']}/{target}",
                      f"Ещё {paying_friends(target-s['paid'])} до повышения."])
    else:
        lines.append("🏆 Достигнут максимальный уровень!")
    text=render(path,"text_referral_main",level=name,rate=rate,invited=s["invited"],paid=s["paid"],
        earned_days=days(s["centidays"]),month_days=days(s["month_centidays"]),
        progress=Fragment("\n".join(lines)),referral_url=f"https://t.me/{username}?start=ref_{user_id}",
        disabled_notice=Fragment("\n⚠️ Начисление пока не активировано." if not s["enabled"] else ""))
    markup=keyboard(("🏆 Все уровни и условия","referral_levels"),
        ("🎁 Бонусные дни","referral_spend"),("📊 История начислений","referral_history"),
        ("⬅️ Назад","back_to_main"))
    try:
        url=share_url(username,user_id,invitation_text(path))
        markup.inline_keyboard.insert(0,[InlineKeyboardButton(text="Поделиться с другом",url=url)])
    except ValueError:
        pass
    return text+policy_note,markup
