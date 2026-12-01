"""Presentation-only vocabulary for legacy operator-edited Telegram templates.
Only known service labels are changed. HTML attributes, URLs, code and variables
remain untouched; arbitrary user data is substituted after normalization.
"""
import re

LABELS = {
    "🔙 ":"⬅️ ",
    "🍏 ":"🍎 ",
    "🖥 Windows":"💻 Windows",
    "💻 macOS":"🍎 macOS",
    "📋 Купить ключ":"💳 Купить ключ",
    "🔧 Админ-панель":"⚙️ Админ-панель",
    "💳 Баланс":"💰 Баланс",
    "📦 Трафик":"📊 Трафик",
    "📋 Тарифы":"📦 Тарифы",
    "📋 Всего ключей":"🔑 Всего ключей",
    "🏅 Ваш уровень":"🏆 Ваш уровень",
    "🎁 Скидка":"🏷️ Скидка",
    "💰 Скидка":"🏷️ Скидка",
    "🏷️ Ввести промокод":"🎫 Ввести промокод",
    "☝️ Нажмите":"👆 Нажмите",
    "📲 Скачать Incy":"📥 Скачать Incy",
    "💻 Скачать Incy":"📥 Скачать Incy",
    "📲 Incy Connect":"📥 Incy Connect",
    "📲 Оригинальный Incy":"📥 Оригинальный Incy",
    "Авто-продление":"Автопродление",
    "авто-продление":"автопродление",
}
# Match known labels split by a bold tag without changing that tag.
BOLD = {
    "📱":"🤖",
    "💳":"💰",
    "📋":"📦",
    "🔧":"⚙️",
}
BOLD_LABELS = {
    "📱":("Настройка для Android",),
    "💳":("Баланс","Ваш баланс"),
    "📋":("Тарифы","Выберите тариф","{tariff}"),
    "🔧":("Админ-панель",),
}
def normalize_template(value):
    if not isinstance(value,str):
        return value
    parts=re.split(r'(<[^>]*>)',value)
    code_depth=0
    for i,part in enumerate(parts):
        if part.startswith("<"):
            if re.match(r'<(?:code|pre)(?:\s|>)',part,re.I):
                code_depth+=1
            elif re.match(r'</(?:code|pre)\s*>',part,re.I):
                code_depth=max(0,code_depth-1)
            continue
        if code_depth:
            continue
        for old,new in LABELS.items():
            part=part.replace(old,new)
        if i+2<len(parts) and parts[i+1].lower() in ("<b>","<strong>"):
            for old,labels in BOLD_LABELS.items():
                if part.endswith(old+" ") and parts[i+2].startswith(labels):
                    part=part[:-len(old+" ")]+BOLD[old]+" "
        parts[i]=part
    return "".join(parts)
