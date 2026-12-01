"""Input normalizers shared by authenticated admin listings."""

import re


def normalize_month(value):
    return value if isinstance(value, str) and re.fullmatch(r"[0-9]{4}-(0[1-9]|1[0-2])", value) else ""


def normalize_search(value):
    return value.strip()[:100] if isinstance(value, str) else ""


def normalize_page(value):
    try:
        return max(1, int(value))
    except (ValueError, TypeError):
        return 1


def fold(value):
    return (value or "").casefold()
