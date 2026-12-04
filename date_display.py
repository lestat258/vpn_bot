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
