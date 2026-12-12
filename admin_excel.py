"""Bounded XLSX reports, generated in memory without external packages.

Only explicit business fields are exported. Text cells are never formulas.
Telegram identifiers are strings, preserving all digits in Excel.
"""
from io import BytesIO
from math import isfinite
from zipfile import ZipFile,ZIP_DEFLATED
from xml.sax.saxutils import escape,quoteattr
from pathlib import Path
from contextlib import closing
import sqlite3

LIMIT=20000
MAX_CELLS=600000
MAX_TEXT=32767
NS="http://schemas.openxmlformats.org/spreadsheetml/2006/main"
REL="http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PKG="http://schemas.openxmlformats.org/package/2006/relationships"
TYPES="http://schemas.openxmlformats.org/package/2006/content-types"
XML='<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'

def clean(value):
    s=str(value)
    s="".join(c for c in s if c in "\t\n\r" or 32<=ord(c)<=0xd7ff or 0xe000<=ord(c)<=0xfffd or 0x10000<=ord(c)<=0x10ffff)
    if len(s.encode("utf-16-le"))//2>MAX_TEXT:
        raise ValueError("Слишком длинное значение для Excel")
    # OOXML's escaped UTF-16 notation is reserved; preserve literal text.
    import re
    return re.sub(r"_x[0-9a-fA-F]{4}_",lambda m:"_x005F_"+m.group()[1:],s)

def column(index):
    result=""
    while index:
        index,r=divmod(index-1,26)
        result=chr(65+r)+result
    return result

def cell(value,address,header=False):
    style=' s="1"' if header else ''
    if value is None:
        return '<c r="'+address+'"/>'
    if isinstance(value,(int,float)) and not isinstance(value,bool) and isfinite(value) and abs(value)<1e15 and not header:
        return '<c r="'+address+'"><v>'+str(value)+'</v></c>'
    return '<c r="'+address+'"'+style+' t="inlineStr"><is><t xml:space="preserve">'+escape(clean(value))+'</t></is></c>'

def workbook(sheets):
    out=BytesIO()
    total=0
    xml_size=0
    with ZipFile(out,"w",compression=ZIP_DEFLATED,compresslevel=5) as z:
        links=[];names=[];types=[]
        for i,(name,headers,rows) in enumerate(sheets,1):
            if not headers or len(headers)>100:raise ValueError("Некорректный отчёт")
            rows=list(rows)
            if len(rows)>LIMIT:raise ValueError("Слишком много строк для Excel (лимит 20 000 на лист).")
            total+=(len(rows)+1)*len(headers)
            if total>MAX_CELLS:raise ValueError("Отчёт слишком большой. Используйте фильтры.")
            last=column(len(headers))+str(len(rows)+1)
            parts=[XML+'<worksheet xmlns="'+NS+'"><dimension ref="A1:'+last+'"/>',
                   '<sheetViews><sheetView workbookViewId="0"><pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/></sheetView></sheetViews>',
                   '<sheetFormatPr defaultRowHeight="15"/><cols>']
            for c,h in enumerate(headers,1):
                width=min(42,max(15,len(h)+4))
                parts.append(f'<col min="{c}" max="{c}" width="{width}" customWidth="1"/>')
            parts.append('</cols><sheetData>')
            for r,values in enumerate([headers,*rows],1):
                if len(values)!=len(headers):raise ValueError("Некорректная строка отчёта")
                row=f'<row r="{r}">'+''.join(cell(v,column(c)+str(r),r==1) for c,v in enumerate(values,1))+'</row>'
                xml_size+=len(row.encode("utf-8"))
                if xml_size>32*1024*1024:raise ValueError("Отчёт слишком большой. Используйте фильтры.")
                parts.append(row)
            parts.append('</sheetData><autoFilter ref="A1:'+last+'"/></worksheet>')
            z.writestr(f"xl/worksheets/sheet{i}.xml","".join(parts))
            names.append(f'<sheet name={quoteattr(name)} sheetId="{i}" r:id="rId{i}"/>')
            links.append(f'<Relationship Id="rId{i}" Type="{REL}/worksheet" Target="worksheets/sheet{i}.xml"/>')
            types.append(f'<Override PartName="/xl/worksheets/sheet{i}.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>')
        if not names:raise ValueError("Пустой отчёт")
        links.append(f'<Relationship Id="styles" Type="{REL}/styles" Target="styles.xml"/>')
        z.writestr("[Content_Types].xml",XML+f'<Types xmlns="{TYPES}"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/><Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'+''.join(types)+'</Types>')
        z.writestr("_rels/.rels",XML+f'<Relationships xmlns="{PKG}"><Relationship Id="rId1" Type="{REL}/officeDocument" Target="xl/workbook.xml"/></Relationships>')
        z.writestr("xl/_rels/workbook.xml.rels",XML+f'<Relationships xmlns="{PKG}">'+''.join(links)+'</Relationships>')
        z.writestr("xl/workbook.xml",XML+f'<workbook xmlns="{NS}" xmlns:r="{REL}"><sheets>'+''.join(names)+'</sheets></workbook>')
        z.writestr("xl/styles.xml",XML+f'<styleSheet xmlns="{NS}"><fonts count="2"><font><sz val="11"/><name val="Calibri"/></font><font><b/><color rgb="FFFFFFFF"/><sz val="11"/><name val="Calibri"/></font></fonts><fills count="3"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill><fill><patternFill patternType="solid"><fgColor rgb="FF245DAA"/><bgColor indexed="64"/></patternFill></fill></fills><borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders><cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs><cellXfs count="2"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/><xf numFmtId="0" fontId="1" fillId="2" borderId="0" xfId="0" applyFont="1" applyFill="1"/></cellXfs><cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles></styleSheet>')
    return out.getvalue()

def text_id(v):
    return str(v) if v is not None else None

def payment_report(path,**filters):
    from payment_admin_view import load_journal
    from subscription_renewal import display_key_name
    data=load_journal(path,all_rows=True,**filters)
    rows=[]
    for p in data["payments"]:
        rows.append((p["id"],p["payment_id"],text_id(p["telegram_id"]),p["customer"],p["tariff"],p["amount_rub"],
                     p["payment_display"]["label"],p["provider_display"]["label"],p["vpn_display"]["label"],
                     p["tax_display"]["label"],p["refund_display"]["label"],display_key_name(p["key_name"]) if p["key_name"] else None,p["display_date"],
                     "Пробный" if p["is_trial"] else "Новый" if p["is_new"] else "Исторический"))
    stats=data["stats"]
    summary=[("Раздел",data["journal_title"]),("Фильтр",data["filters"][data["selected"]]),("Начало периода",data["start"] or "Все даты"),
             ("Конец периода",data["end"] or "Все даты"),("Поиск",data["q"]),("Всего записей",data["count"]),
             ("Оплачено без возвратов, руб.",data["paid_without_refunds"]),("Полные завершённые возвраты, руб.",stats["completed_refunds"]),
             ("Важно","Даты создания заказа. Оплачено без возвратов: исключены все заказы с записью о возврате, включая частичные и незавершённые. Отсутствие записи не подтверждает отсутствие возврата у провайдера.")]
    return workbook([("Сводка",("Показатель","Значение"),summary),
                     (data["journal_title"] if data["section"] else "Оплаты",("Заказ","ID платежа","Telegram ID","Покупатель","Тариф","Сумма, руб.","Оплата","ЮKassa","Исполнение","Чек ФНС","Возврат","Имя ключа","Дата заказа","Тип записи"),rows)])

def user_report(path,**filters):
    from admin_user_list import load_users
    from subscription_renewal import display_key_name
    data=load_users(path,include_keys=True,all_rows=True,**filters)
    users=[];keys=[]
    for u in data["users"]:
        balance,referrer=data["export_details"][u[1]]
        users.append((text_id(u[1]),u[3],u[2],u[7],"Да" if u[4] else "Нет","Да" if u[6] else "Нет",balance,text_id(referrer)))
        for k in data["keys_by_user"].get(u[1],[]):
            keys.append((text_id(u[1]),display_key_name(k["name"]),k["end_date"],{"active":"Активен","expired":"Истёк","inactive":"Неактивен"}[k["state"]]))
    return workbook([("Пользователи",("Telegram ID","Имя","Username","Регистрация","Активный ключ","Заблокирован","Баланс, руб.","Пригласил"),users),
                     ("Подписки",("Telegram ID","Имя ключа","Дата окончания","Статус"),keys)])

# Every expression is a fixed source-owned allowlist. No SELECT * and no
# credentials, settings, session tokens, VPN UUID/SubID, subscription URLs,
# taxpayer data, free-form log details or receipt links.
TABLES=(
("Пользователи","users",(("id","ID"),("CAST(telegram_id AS TEXT)","Telegram ID"),("first_name","Имя"),("username","Username"),("CAST(referrer_id AS TEXT)","Пригласил"),("balance","Баланс, руб."),("is_blocked","Заблокирован"),("created_at","Регистрация"))),
("Подписки","subscriptions",(("id","ID"),("CAST(telegram_id AS TEXT)","Telegram ID"),("tariff_id","Тариф ID"),("xui_email","Имя ключа"),("start_date","Начало"),("end_date","Окончание"),("traffic_used_gb","Трафик, ГБ"),("is_active","Активность"),("auto_renew","Автопродление"),("server_id","Сервер ID"),("managed_by_vpn4us","Управляется ботом"))),
("Тарифы","tariffs",(("id","ID"),("name","Название"),("price_rub","Цена, руб."),("duration_days","Дней"),("traffic_gb","Трафик, ГБ"),("ip_limit","IP лимит"),("is_active","Активность"),("created_at","Создан"))),
("Реферальные начисления","referral_purchase_awards",(("payment_id","ID платежа"),("CAST(payer_id AS TEXT)","Плательщик"),("CAST(recipient_id AS TEXT)","Получатель"),("subscription_id","Подписка"),("duration_days","Дней оплаты"),("level_name","Уровень"),("rate_percent","Процент"),("centidays/100.0","Дней начислено"),("action","Действие"),("created_at","Создано"))),
("Использование бонусов","referral_redemptions",(("CAST(owner AS TEXT)","Telegram ID"),("subscription_id","Подписка"),("days","Дней"),("state","Статус"),("created_at","Создано"),("updated_at","Обновлено"))),
("Промокоды","promocodes",(("id","ID"),("code","Код"),("discount_percent","Скидка, %"),("discount_amount","Скидка, руб."),("valid_until","Действует до"),("max_uses","Лимит"),("used_count","Использовано"),("is_active","Активность"))),
("Баланс операции","balance_operations",(("operation_id","ID операции"),("CAST(telegram_id AS TEXT)","Telegram ID"),("kind","Тип"),("delta_kopecks/100.0","Изменение, руб."),("before_kopecks/100.0","До, руб."),("after_kopecks/100.0","После, руб."),("payment_id","ID платежа"),("created_at","Создано"))),
("Акции","marketing_campaigns",(("id","ID"),("title","Название"),("starts_at","Начало"),("ends_at","Окончание"),("tariff_id","Тариф"),("price_kopecks/100.0","Цена, руб."),("paid_days","Оплачено дней"),("bonus_days","Бонусных дней"),("audience","Аудитория"),("state","Статус"))),
("Источники акций","marketing_sources",(("id","ID"),("campaign_id","Акция"),("kind","Тип"),("label","Название"),("code","Код источника"))),
("Пробные доступы","trial_claims",(("CAST(telegram_id AS TEXT)","Telegram ID"),("tariff_id","Тариф"),("state","Статус"),("subscription_id","Подписка"),("created_at","Создано"))),
)
def select_rows(db,sql):
    rows=db.execute(sql+" LIMIT "+str(LIMIT+1)).fetchall()
    if len(rows)>LIMIT:raise ValueError("Слишком много строк в общей выгрузке. Используйте отдельные фильтры.")
    return rows

def full_report(path):
    sheets=[]
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True,timeout=10)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        existing={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for name,table,fields in TABLES:
            if table not in existing:continue
            columns,headers=zip(*fields)
            if table=="referral_purchase_awards" and "credited_centidays" in {r[1] for r in db.execute("PRAGMA table_info(referral_purchase_awards)")}:
                columns=tuple("COALESCE(credited_centidays,centidays)/100.0" if c=="centidays/100.0" else c for c in columns)
            rows=select_rows(db,"SELECT "+",".join(columns)+" FROM "+table)
            if table=="subscriptions" and "xui_email" in columns:
                from subscription_renewal import display_key_name
                index=columns.index("xui_email")
                rows=[tuple(display_key_name(value) if i==index else value for i,value in enumerate(row)) for row in rows]
            sheets.append((name,headers,rows))
        sheets.insert(2,("Оплаты",("Заказ","ID платежа","Telegram ID","Тариф ID","Сумма, руб.","Статус","Дата заказа","Происхождение","Статус провайдера","Исполнение","ФНС","Возврат","Подписка"),
            select_rows(db,"""SELECT p.id,p.payment_id,CAST(p.telegram_id AS TEXT),p.tariff_id,p.amount_rub,p.status,p.created_at,p.origin,
            j.payment_state,j.vpn_state,j.tax_state,j.refund_state,j.subscription_id
            FROM payments p LEFT JOIN payment_processing j USING(payment_id) ORDER BY p.id DESC""")))
    return workbook([("Описание",("Раздел","Примечание"),[("Общая выгрузка","Бизнес-данные SQLite на момент экспорта. Не резервная копия для восстановления."),("Статусы","Служебные статусы и даты приведены как в базе. Отсутствие возврата в журнале не подтверждает отсутствие возврата у провайдера."),("Безопасность","Пароли, токены, сессии, ссылки на ключи, UUID и налоговые реквизиты исключены.")]),*sheets])


def analytics_report(path,period="month",*,today=None):
    from business_reports import analytics_data
    data=analytics_data(Path(path),period,today=today)
    def val(value):
        from decimal import Decimal
        return float(value) if isinstance(value,Decimal) else value
    summary=[("Период",data["period_label"]),("Начало МСК",data["first"]),("Конец МСК",data["last"]),
        ("Всего пользователей",data["total_users"]),("Пользователи с подпиской",data["active_users"]),
        ("Действующие ключи",data["active_keys"]),("Оплат без возвратов",data["total_payments"]),
        ("Оплачено без возвратов, руб.",data["total_revenue"]),("Полные возвраты, руб.",data["total_refunds"])]
    sections=[("Продажи",data["sales_summary"],{
        "new_keys":"Новые ключи","renewals":"Продления","unknown":"Заказы без подтверждённого типа",
        "balance_renewals":"Автопродления с баланса","direct_rub":"Подтверждённые покупки и продления, руб.",
        "deposit_rub":"Подтверждённые пополнения, руб.","historical_rub":"Оплаты без подтверждённого типа, руб.",
        "invalid_amounts":"Некорректные суммы","paid_users":"Ранее платившие","without_active_key":"Ранее платившие без ключа"}),
        ("Повторные покупки",data["purchases"],{"order_count":"Платные заказы подписок","buyers":"Покупатели за период",
        "repeat_buyers":"Повторные покупатели","repeat_share":"Доля повторных, %","average_rub":"Средний чек, руб.",
        "previous_buyers":"Покупали до периода","returning_buyers":"Вернулись к покупке","returning_share":"Доля вернувшихся, %","invalid_amounts":"Некорректные суммы"}),
        ("Привлечение",data["marketing"],{"registered":"Новые пользователи","first_buyers":"Первые покупатели","trials":"Пробные доступы","converted":"Купили подписку","conversion":"Конверсия, %"}),
        ("Финансовый контроль",data["financial_control"],{"balance_rub":"Сумма балансов, руб.","balance_mismatch":"Расхождения журнала",
        "balance_without_history":"Ненулевые балансы без истории","invalid_balances":"Некорректные балансы",
        "vpn_review":"VPN-операции на сверке","tax_review":"Чеки на сверке","refund_review":"Возвраты на сверке",
        "deposit_refund_review":"Несверенные возвраты пополнений","referral_review":"Реферальные записи на сверке"})]
    comparison=data["comparison"]
    comparison_rows=[(r["label"],val(r["current"]),val(r["previous"]),val(r["change"])) for r in comparison["rows"]]
    return workbook([("Сводка",("Показатель","Значение"),summary),
        *((name,("Показатель","Значение"),[(label,val(metrics.get(key))) for key,label in labels.items()]) for name,metrics,labels in sections),
        ("Динамика продаж",("Показатель","Текущий","Предыдущий","Изменение, %"),[
            ("Начало МСК",comparison["current_first"],comparison["previous_first"],None),
            ("Конец МСК",comparison["current_last"],comparison["previous_last"],None),
            ("Завершённых дней",comparison["days"],comparison["days"],None),
            *comparison_rows,
            ("Некорректные суммы",comparison["invalid_current"],comparison["invalid_previous"],None)]),
        ("Оплаты по дням",("Дата МСК","Руб."),data["payments_daily"]),
        ("Действующие тарифы",("Тариф","Ключей"),data["top_tariffs"]),
        ("Удержание по дням",("Дата МСК","Время наблюдения UTC","Аудитория","С ключом","Сопоставимо","Потеряли ключ","Вернулись","Вне аудитории","Доля потерь, %"),
            [(r["day"],r["observed_at"],r["eligible"],r["active"],r["comparable"],r["lost"],r["reactivated"],r["outside"],r["rate"]) for r in data["retention"]]),
        ("Методика",("Показатель","Описание"),[
          ("Оплаты","Дата создания заказа. Исключаются заказы с известными возвратами. Локальные данные, не сверка с провайдером."),
          ("Средний чек","Платные заказы подписок без известных возвратов; пополнения исключены."),
          ("Повторные покупки","Предыдущая оплата до периода или не менее двух заказов за период."),
          ("Действующие ключи","Текущий снимок; отсутствие ключа не является историческим оттоком."),
          ("История удержания","Снимки фактического состояния; сравниваются только соседние даты. Доля потерь — среди ранее активных, оставшихся в аудитории. Не окончательный уход."),
          ("Динамика продаж","Соседние равные периоды завершённых дней МСК. Платные заказы подписок по дате создания, без пополнений и известных возвратов. Нулевая база или некорректные суммы: процент не рассчитан."),
          ("Пустые ячейки","Данные недоступны или знаменатель равен нулю; не нулевое значение.")])])
