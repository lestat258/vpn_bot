"""Non-secret configuration contract for the VPN4US 2.0 setup wizard.

This validates a draft only. It never writes application settings, performs
network requests, accepts credentials, opens payment processing or starts
services. Actual credentials belong in a separate protected secret store.
Restore mode must first validate a portable archive; no legacy settings are
silently overridden by a fresh draft.
"""
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import re
from urllib.parse import urlsplit

from vpn4us_next.topology import Placement, Topology, TopologyError


class SetupError(ValueError):
    """Fixed diagnostic codes; never includes submitted values."""


def fail(code):
    raise SetupError(code)


def object_fields(value, required, optional=()):
    if not isinstance(value, dict):
        fail("OBJECT_REQUIRED")
    if set(value) - set(required) - set(optional):
        fail("UNKNOWN_FIELD")
    if set(required) - set(value):
        fail("MISSING_FIELD")


def label(value, limit=100):
    if (not isinstance(value, str) or not value.strip() or len(value) > limit
            or any(ord(c) < 32 or ord(c) == 127 for c in value)):
        fail("INVALID_LABEL")
    return value.strip()


def integer(value, low, high):
    if type(value) is not int or not low <= value <= high:
        fail("INVALID_INTEGER")
    return value


def choice(value, options):
    if not isinstance(value, str) or value not in options:
        fail("INVALID_CHOICE")
    return value


def identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,95}", value):
        fail("INVALID_IDENTIFIER")
    return value


def https_url(value, *, origin=False):
    if (not isinstance(value, str) or len(value) > 1024
            or not value.startswith("https://")
            or any(c.isspace() or ord(c) < 32 for c in value)
            or "\\" in value):
        fail("INVALID_HTTPS_URL")
    try:
        p = urlsplit(value)
        port = p.port
        host = p.hostname
    except ValueError:
        fail("INVALID_HTTPS_URL")
    if (not host or p.username is not None or p.password is not None
            or p.query or p.fragment or "@" in p.netloc
            or not re.fullmatch(r"[A-Za-z0-9.-]+", host)
            or any(not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", x)
                   for x in host.split("."))
            or (port is not None and not 1 <= port <= 65535)
            or (origin and p.path not in ("", "/"))):
        fail("INVALID_HTTPS_URL")
    # Keep path exact for panel installations with a custom base path.
    return value.rstrip("/")


def _amount(value):
    # Decimal input as a string prevents binary float rounding of prices.
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,9}(?:\.[0-9]{1,2})?", value):
        fail("INVALID_PRICE")
    try:
        amount = Decimal(value)
    except InvalidOperation:
        fail("INVALID_PRICE")
    return int(amount * 100)


@dataclass(frozen=True)
class Panel:
    instance_id: str
    api_url: str


@dataclass(frozen=True)
class Tariff:
    tariff_id: str
    name: str
    price_kopecks: int
    duration_days: int
    traffic_gb: int
    ip_limit: int


@dataclass(frozen=True)
class SetupPreview:
    mode: str
    service_name: str
    admin_origin: str
    subscription_origin: str
    admin_id: int
    environment: str
    payment_provider: str
    shop_id: str | None
    tax_provider: str
    panels: tuple[Panel, ...]
    topology: Topology
    tariffs: tuple[Tariff, ...]
    backup_destination: str
    backup_interval_hours: int
    secret_slots: tuple[str, ...]
    pending_checks: tuple[str, ...]
    status: str = "DRAFT_VALID"
    activation_allowed: bool = False


def preview_new_setup(raw):
    """Validate all non-secret fields for a new instance.

    This is not the final startup gate. In particular panel IDs and inbound
    mappings are operator claims until discovered and verified over the API.
    The policy for assigning tariffs to logical routes is a later step.
    """
    object_fields(raw, ("mode", "service", "telegram", "payments", "tax",
                        "infrastructure", "tariffs", "backup"))
    choice(raw["mode"], ("new",))
    s = raw["service"]
    object_fields(s, ("name", "admin_origin", "subscription_origin", "environment"))
    name = label(s["name"])
    admin = https_url(s["admin_origin"], origin=True)
    sub = https_url(s["subscription_origin"], origin=True)
    env = choice(s["environment"], ("test", "live"))

    tg = raw["telegram"]
    object_fields(tg, ("admin_id",))
    admin_id = integer(tg["admin_id"], 1, 2**52 - 1)

    pay = raw["payments"]
    object_fields(pay, ("provider",), ("shop_id",))
    provider = choice(pay["provider"], ("disabled", "yookassa"))
    slots = ["telegram.bot_token", "backup.encryption_key"]
    checks = ["telegram_identity", "admin_authentication", "https_domains",
              "backup_encryption_and_restore", "route_assignment_policy"]
    shop = None
    if provider == "yookassa":
        shop = pay.get("shop_id")
        if not isinstance(shop, str) or not re.fullmatch(r"[1-9][0-9]{0,19}", shop):
            fail("INVALID_SHOP_ID")
        slots.append("payments.yookassa_secret_key")
        checks.extend(("payment_mode_and_account", "payment_webhook"))
    elif "shop_id" in pay:
        fail("DISABLED_PAYMENT_CONFIGURATION")

    tax = raw["tax"]
    object_fields(tax, ("provider",))
    tax_provider = choice(tax["provider"], ("disabled", "moy_nalog"))
    if tax_provider == "moy_nalog":
        if provider != "yookassa" or env != "live":
            fail("TAX_REQUIRES_LIVE_PAYMENTS")
        slots.extend(("tax.inn", "tax.password"))
        checks.append("tax_account_and_receipt_settings")

    infra = raw["infrastructure"]
    object_fields(infra, ("panels", "routes"))
    if not isinstance(infra["panels"], list) or not 1 <= len(infra["panels"]) <= 64:
        fail("INVALID_PANELS")
    panels = []
    for p in infra["panels"]:
        object_fields(p, ("instance_id", "api_url"))
        panel = Panel(identifier(p["instance_id"]), https_url(p["api_url"]))
        panels.append(panel)
    if (len({p.instance_id for p in panels}) != len(panels)
            or len({p.api_url.lower() for p in panels}) != len(panels)):
        fail("DUPLICATE_PANEL")
    known = {p.instance_id for p in panels}
    if not isinstance(infra["routes"], list) or not 1 <= len(infra["routes"]) <= 256:
        fail("INVALID_ROUTES")
    routes = []
    for r in infra["routes"]:
        object_fields(r, ("route_id", "panel_instance_id", "inbound_id"), ("node_instance_id",))
        if not isinstance(r["panel_instance_id"], str) or r["panel_instance_id"] not in known:
            fail("UNKNOWN_PANEL")
        try:
            routes.append(Placement(**r))
        except (TopologyError, TypeError):
            fail("INVALID_PLACEMENT")
    try:
        topology = Topology(tuple(routes))
    except TopologyError:
        fail("AMBIGUOUS_TOPOLOGY")
    if {r.panel_instance_id for r in routes} != known:
        fail("PANEL_WITHOUT_ROUTE")
    slots.extend("panel." + p.instance_id + ".api_token" for p in panels)
    checks.extend(("panel_identity_and_capabilities", "route_discovery"))

    if not isinstance(raw["tariffs"], list) or not 1 <= len(raw["tariffs"]) <= 128:
        fail("INVALID_TARIFFS")
    tariffs = []
    for t in raw["tariffs"]:
        object_fields(t, ("tariff_id", "name", "price_rub", "duration_days", "traffic_gb", "ip_limit"))
        tariff = Tariff(identifier(t["tariff_id"]), label(t["name"]), _amount(t["price_rub"]),
                        integer(t["duration_days"], 1, 3660),
                        integer(t["traffic_gb"], 0, 1000000), integer(t["ip_limit"], 0, 10000))
        if provider == "disabled" and tariff.price_kopecks > 0:
            fail("PAID_TARIFF_REQUIRES_PAYMENTS")
        tariffs.append(tariff)
    if len({t.tariff_id for t in tariffs}) != len(tariffs):
        fail("DUPLICATE_TARIFF")

    backup = raw["backup"]
    object_fields(backup, ("destination", "interval_hours"))
    destination = choice(backup["destination"], ("external_encrypted", "telegram_encrypted"))
    interval = integer(backup["interval_hours"], 1, 168)
    checks.append("independent_backup_delivery")
    return SetupPreview("new", name, admin, sub, admin_id, env, provider, shop,
                        tax_provider, tuple(panels), topology, tuple(tariffs), destination,
                        interval, tuple(sorted(slots)), tuple(checks))


@dataclass(frozen=True)
class RestorePreview:
    mode: str = "restore"
    status: str = "ARCHIVE_REQUIRED"
    secret_slots: tuple[str, ...] = ("backup.decryption_key",)
    pending_checks: tuple[str, ...] = (
        "archive_authenticity_and_integrity", "schema_compatibility",
        "identity_and_payment_reconciliation", "infrastructure_reconciliation",
        "backup_delivery", "admin_authentication",
    )
    activation_allowed: bool = False


def preview_setup(raw):
    """First wizard choice: new setup or restore without overwriting settings."""
    if not isinstance(raw, dict):
        fail("OBJECT_REQUIRED")
    mode = choice(raw.get("mode"), ("new", "restore"))
    if mode == "restore":
        object_fields(raw, ("mode",))
        return RestorePreview()
    return preview_new_setup(raw)
