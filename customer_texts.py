"""Safe presentation-only text templates. No writes, imports of database.py or business effects."""
import html
import logging
import re
import sqlite3
from contextlib import closing
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlsplit
from bot_text_defaults import DEFAULT_TEXTS, CUSTOM_TEXTS, TEXT_LABELS

LOG = logging.getLogger(__name__)
TOKEN = re.compile(r"\{([a-z][a-z0-9_]*)\}")
TAGS = {"b","strong","i","em","u","s","strike","del","code","pre","blockquote","a","tg-spoiler"}
MAX_SOURCE = 3500

class Fragment(str):
    """Only HTML assembled by trusted application code, never stored user text."""

class TelegramHTML(HTMLParser):
    def __init__(self, *, source=False):
        super().__init__(convert_charrefs=False)
        self.source=source
        self.stack=[]
        self.length=0
    def handle_starttag(self,tag,attrs):
        if tag not in TAGS or "{" in self.get_starttag_text() or "}" in self.get_starttag_text():
            raise ValueError("Недопустимый HTML-тег или переменная в атрибуте")
        if tag=="a":
            if len(attrs)!=1 or attrs[0][0]!="href" or not attrs[0][1]:
                raise ValueError("У ссылки должен быть только href")
            u=urlsplit(attrs[0][1])
            if u.scheme not in ("https","http","tg") or not u.netloc:
                raise ValueError("Недопустимая ссылка")
        elif attrs:
            raise ValueError("Атрибуты не поддерживаются")
        if self.stack and ("code" in self.stack or "pre" in self.stack):
            raise ValueError("Вложенное форматирование в code/pre")
        if tag=="a" and "a" in self.stack:
            raise ValueError("Вложенная ссылка")
        if tag=="blockquote" and "blockquote" in self.stack:
            raise ValueError("Вложенная цитата")
        self.stack.append(tag)
    def handle_endtag(self,tag):
        if not self.stack or self.stack.pop()!=tag:
            raise ValueError("Незакрытые или неправильно вложенные теги")
    def handle_startendtag(self,tag,attrs):
        raise ValueError("Самозакрывающиеся теги не поддерживаются")
    def handle_data(self,value):
        if self.source and self.stack and any(name in FRAGMENTS for name in TOKEN.findall(value)):
            raise ValueError("Системный блок нельзя заключать в HTML-тег")
        if "<" in value or ">" in value or "&" in value:
            raise ValueError("Используйте &lt;, &gt; и &amp; для специальных символов")
        self.length+=len(value.encode("utf-16-le"))//2
    def handle_entityref(self,name):
        if name not in ("lt","gt","amp","quot"):
            raise ValueError("Недопустимая HTML-сущность")
        self.length+=1
    def handle_charref(self,name):
        v=html.unescape("&#"+name+";")
        if not v or v=="\ufffd":
            raise ValueError("Недопустимый символ")
        self.length+=len(v.encode("utf-16-le"))//2
    def handle_comment(self,data):
        raise ValueError("Комментарии не поддерживаются")
    def handle_decl(self,decl):
        raise ValueError("Декларации не поддерживаются")
    def handle_pi(self,data):
        raise ValueError("Инструкции не поддерживаются")
    def unknown_decl(self,data):
        raise ValueError("Декларации не поддерживаются")

def html_length(value, *, source=False):
    parser=TelegramHTML(source=source)
    parser.feed(value)
    parser.close()
    if parser.stack:
        raise ValueError("Незакрытые HTML-теги")
    return parser.length

def variables(key):
    return tuple(dict.fromkeys(TOKEN.findall(DEFAULT_TEXTS[key])))

def validate(key,value):
    if not isinstance(value,str) or not value.strip() or len(value)>MAX_SOURCE:
        raise ValueError("Текст пуст или слишком длинный")
    found=TOKEN.findall(value)
    if set(found)!=set(variables(key)) or any(found.count(v)!=variables_count(key,v) for v in set(found)):
        raise ValueError("Сохраните все обязательные переменные без изменения их имён и количества")
    if any(c in TOKEN.sub("",value) for c in "{}"):
        raise ValueError("Неизвестная переменная")
    size=html_length(value,source=True)
    if size==0:
        raise ValueError("Пустое сообщение")
    if key in {"text_paid_key","text_paid_renew","text_paid_connection","text_paid_key_name","text_paid_added_days"} and size>1200:
        raise ValueError("Шаблон выдачи ключа слишком длинный (максимум 1200 символов до подстановки данных)")
    return value

def variables_count(key,name):
    return TOKEN.findall(DEFAULT_TEXTS[key]).count(name)

FRAGMENTS={"key_name_line","connection_block","added_days_line","target_line","checkout_details",
           "receipt_link","promotion_line","progress","disabled_notice","subscriptions","promo_details","history","application_details","key_availability"}

def _stored(path,key,db=None):
    try:
        if db is not None:
            row=db.execute("SELECT value FROM settings WHERE key=?",(key,)).fetchone()
        else:
            with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True,timeout=2)) as conn:
                row=conn.execute("SELECT value FROM settings WHERE key=?",(key,)).fetchone()
        return row[0] if row and row[0] else None
    except (sqlite3.Error,OSError,TypeError):
        return None

def render(path,key,*,db=None,use_default=False,**values):
    default=DEFAULT_TEXTS[key]
    if set(values)!=set(variables(key)):
        raise ValueError("Template arguments do not match registry: "+key)
    def apply(source):
        from bot_emoji_style import normalize_template
        source=normalize_template(source)
        # Adapt known legacy saved templates at render time, not in the database.
        if key=="text_renew_tariff":
            source=source.replace("Ключ №{key_id}: {key_name} ({status} {end_date})",
                                  "Ключ: {key_id} · {status} {end_date}").replace(
                                  "Ключ {key_id}: {key_name} ({status} {end_date})",
                                  "Ключ: {key_id} · {status} {end_date}")
        if key.startswith("text_expiry_"):
            source=source.replace("Ключ №{key_id}","Ключ: {key_id}")
        if key=="text_auto_renew_success":
            source=source.replace("Подписка №{key_id} автоматически продлена!","Ключ {key_id} автоматически продлён!")
        if key=="text_key_card":
            source=source.replace("Лимит IP: {ip_limit}","Лимит устройств: {device_limit}")
        if key=="text_trial_key":
            source=source.replace("Лимит IP: 10","Лимит устройств: {device_limit}")
        validate(key,source)
        def sub(m):
            name=m.group(1)
            val=values[name]
            if isinstance(val,Fragment):
                if name not in FRAGMENTS:
                    raise ValueError("Unexpected HTML fragment")
                return str(val)
            return html.escape(str(val),quote=True)
        text=TOKEN.sub(sub,source)
        limit=4000 if key=="text_trial_key" or key.startswith("text_expiry_") else 4096
        if html_length(text)>limit:
            raise ValueError("Сообщение длиннее лимита Telegram")
        return text
    value=None if use_default else _stored(path,key,db)
    if value and value!=default:
        try:
            return apply(value)
        except (ValueError,TypeError):
            LOG.warning("Invalid stored message template: %s; default used",key)
    return apply(default)

def editor_groups():
    groups={}
    for key,(group,label) in TEXT_LABELS.items():
        groups.setdefault(group,[]).append({"key":key,"label":label,"variables":variables(key),
             "protected_header":key=="text_trial_key" or key.startswith("text_expiry_")})
    return groups
