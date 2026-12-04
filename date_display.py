"""Presentation-only dates. Do not use for database fields, API or date filters."""
from datetime import date, datetime


def display_date(value, default="—", *, with_time=False):
    """Format ISO dates/timestamps without changing their calendar day or zone.

    Date-only values stay date-only. Unknown values never leak raw ISO text.
    """
    if isinstance(value, datetime):
        parsed=value
    elif isinstance(value, date):
        parsed=value
    elif isinstance(value,str):
        raw=value.strip()
        if not raw:
            return default
        try:
            if len(raw)==10:
                try:
                    parsed=date.fromisoformat(raw)
                except ValueError:
                    parsed=datetime.strptime(raw,"%d.%m.%Y").date()
            else:
                parsed=datetime.fromisoformat(raw.replace("Z","+00:00"))
        except (ValueError,TypeError):
            return default
    else:
        return default
    result=f"{parsed.day:02d}.{parsed.month:02d}.{parsed.year:04d}"
    if with_time and isinstance(parsed,datetime):
        result+=f" {parsed.hour:02d}:{parsed.minute:02d}"
    return result


def display_utc_msk(value, default="—"):
    """Use only for fields known to store UTC; date-only values stay dates."""
    from datetime import timezone,timedelta
    try:
        if not value:return default
        if isinstance(value,str):
            if len(value.strip())==10:return display_date(value,default)
            parsed=datetime.fromisoformat(value.strip().replace("Z","+00:00"))
        elif isinstance(value,datetime):parsed=value
        else:return default
        if parsed.tzinfo is None:parsed=parsed.replace(tzinfo=timezone.utc)
        return display_date(parsed.astimezone(timezone(timedelta(hours=3))),default,with_time=True)+" МСК"
    except (ValueError,TypeError,OverflowError):
        return default
