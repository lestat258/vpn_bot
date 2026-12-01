"""Calendar periods in Moscow time; both endpoints inclusive."""
from datetime import date,datetime,timedelta,timezone
from calendar import monthrange

PERIODS={"all":"Все даты","week":"Текущая неделя","month":"Текущий месяц","quarter":"Текущий квартал","year":"Текущий год","archive":"Выбранный месяц","custom":"Произвольный период"}

def date_range(period="",month="",start="",end="",*,today=None):
    today=today or datetime.now(timezone(timedelta(hours=3))).date()
    if not period:period="archive" if month else "all"
    if period not in PERIODS:raise ValueError("Неизвестный период")
    if period=="all":return period,"","",""
    if period=="archive":
        if not month:return "all","","",""
        first=date.fromisoformat(month+"-01")
        last=first.replace(day=monthrange(first.year,first.month)[1])
    elif period=="custom":
        if not isinstance(start,str) or not isinstance(end,str) or len(start)!=10 or len(end)!=10:
            raise ValueError("Укажите обе даты периода")
        first,last=date.fromisoformat(start),date.fromisoformat(end)
        if first>last:raise ValueError("Начало периода позже окончания")
    elif period=="week":
        first=today-timedelta(days=today.weekday());last=first+timedelta(days=6)
    elif period=="month":
        first=today.replace(day=1);last=today.replace(day=monthrange(today.year,today.month)[1])
    elif period=="quarter":
        m=(today.month-1)//3*3+1
        first=date(today.year,m,1);last=date(today.year,m+2,monthrange(today.year,m+2)[1])
    else:
        first=date(today.year,1,1);last=date(today.year,12,31)
    return period,month if period=="archive" else "",first.isoformat(),last.isoformat()
