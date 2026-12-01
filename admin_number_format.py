"""Presentation-only Russian number formatting. Never use for IDs or input values."""
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, localcontext


def display_number(value, decimals=None):
    if value is None or isinstance(value, bool):
        return "—"
    try:
        n = Decimal(str(value))
        if not n.is_finite() or abs(n) >= Decimal("1e30"):
            return "—"
        with localcontext() as ctx:
            ctx.prec = 64
            if decimals is not None:
                n = n.quantize(Decimal(1).scaleb(-decimals), rounding=ROUND_HALF_UP)
            if not n:
                n = abs(n)
            raw = format(n, ",f")
        if decimals is None and "." in raw:
            raw = raw.rstrip("0").rstrip(".")
        return raw.replace(",", "\u00a0").replace(".", ",")
    except (InvalidOperation, ValueError, TypeError):
        return "—"


def display_money(value):
    return display_number(value, 2)


def register_number_filters(env):
    env.filters["ru_number"] = display_number
    env.filters["ru_money"] = display_money
