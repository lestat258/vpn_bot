"""Server-independent subscription model, isolated from V45.1.

This module is a pure planning contract, not an access-granting HTTP service.
It does not read/write the production DB, process payments, or call panels.
The caller must supply verified entitlement and infrastructure snapshots.
"""
from dataclasses import dataclass, field
from enum import Enum
import hashlib
import hmac
import re
import secrets

from vpn4us_next.setup_profile import https_url
from vpn4us_next.topology import Placement, Topology


class EntitlementError(ValueError):
    pass


def _id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,95}", value):
        raise EntitlementError("INVALID_IDENTIFIER")


def _int(value, minimum=0):
    if type(value) is not int or not minimum <= value <= 2**63 - 1:
        raise EntitlementError("INVALID_INTEGER")


class Status(str, Enum):
    ACTIVE = "active"
    SUSPENDED = "suspended"
    ARCHIVED = "archived"
    REVOKED = "revoked"
    REVIEW = "review"


@dataclass(frozen=True)
class Entitlement:
    """Desired rights, independent of any physical panel.

    expires_ms=0 and zero limits represent unlimited terms only when these
    terms have been explicitly established by the authoritative ledger.
    No date, identity, quota or financial proof is inferred here.
    """
    subscription_id: str
    owner_id: int = field(repr=False)
    revision: int
    expires_ms: int
    traffic_limit_bytes: int
    ip_limit: int
    state: Status
    route_ids: frozenset[str]

    def __post_init__(self):
        _id(self.subscription_id)
        _int(self.owner_id, 1)
        _int(self.revision, 1)
        _int(self.expires_ms)
        _int(self.traffic_limit_bytes)
        _int(self.ip_limit)
        if not isinstance(self.state, Status):
            raise EntitlementError("INVALID_STATE")
        if not isinstance(self.route_ids, frozenset) or not self.route_ids:
            raise EntitlementError("EXPLICIT_ROUTE_ASSIGNMENT_REQUIRED")
        for route in self.route_ids:
            _id(route)

    def effective(self, now_ms):
        _int(now_ms, 1)
        return self.state is Status.ACTIVE and (
            self.expires_ms == 0 or self.expires_ms > now_ms
        )


def _token_digest(token):
    # 32 random bytes, URL-safe representation without padding.
    if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_-]{43}", token):
        raise EntitlementError("INVALID_SUBSCRIPTION_TOKEN")
    return hashlib.sha256(token.encode("ascii")).hexdigest()


@dataclass(frozen=True)
class AddressBinding:
    """Persist only the digest of the opaque bearer token, never the URL."""
    subscription_id: str
    token_digest: str = field(repr=False)

    def __post_init__(self):
        _id(self.subscription_id)
        if not isinstance(self.token_digest, str) or not re.fullmatch(r"[0-9a-f]{64}", self.token_digest):
            raise EntitlementError("INVALID_TOKEN_DIGEST")

    def matches(self, presented):
        try:
            actual = _token_digest(presented)
        except EntitlementError:
            return False
        return hmac.compare_digest(self.token_digest, actual)


@dataclass(frozen=True)
class NewAddress:
    binding: AddressBinding
    token: str = field(repr=False)

    def __post_init__(self):
        if not isinstance(self.binding, AddressBinding) or not self.binding.matches(self.token):
            raise EntitlementError("ADDRESS_BINDING_MISMATCH")

    def url(self, subscription_origin):
        return https_url(subscription_origin, origin=True) + "/s/" + self.token


def issue_address(subscription_id):
    """Issue once in the eventual registry; caller must persist atomically.

    It is intentionally not called by renewal or replacement planning.
    Losing the delivery token cannot be repaired by recovering its digest:
    future persistence/delivery must handle the initial handoff securely.
    """
    _id(subscription_id)
    token = secrets.token_urlsafe(32)
    return NewAddress(AddressBinding(subscription_id, _token_digest(token)), token)


@dataclass(frozen=True)
class PlacementEvidence:
    """Abstract observation from a future verified adapter.

    Exact placement includes node instance and inbound, not just hostname.
    These values are not proof by themselves and must not be trusted from
    an untrusted request body. Freshness and provenance must be established
    by the adapter; this module additionally checks expiry and exact revision.
    """
    subscription_id: str
    entitlement_revision: int
    placement: Placement
    verified_until_ms: int

    def __post_init__(self):
        _id(self.subscription_id)
        _int(self.entitlement_revision, 1)
        _int(self.verified_until_ms, 1)
        if not isinstance(self.placement, Placement):
            raise EntitlementError("INVALID_PLACEMENT")


@dataclass(frozen=True)
class RoutePreview:
    subscription_id: str
    entitlement_revision: int
    status: str
    placements: tuple[Placement, ...]
    pending_routes: tuple[str, ...]
    mode: str = "PREVIEW"
    activation_allowed: bool = False


def preview_subscription(entitlement, topology, evidence, *, now_ms):
    """Return only exact current verified placements in a read-only preview.

    Until aggregate quota/IP enforcement is defined, a limited entitlement
    cannot span independent panels. On a shared panel the adapter still
    needs to verify enforcement. No bearer URL or protocol keys are returned.
    """
    if not isinstance(entitlement, Entitlement) or not isinstance(topology, Topology):
        raise EntitlementError("INVALID_SNAPSHOT")
    _int(now_ms, 1)
    if not isinstance(evidence, tuple) or any(not isinstance(e, PlacementEvidence) for e in evidence):
        raise EntitlementError("INVALID_EVIDENCE")
    sid, rev = entitlement.subscription_id, entitlement.revision

    def result(status, placements=(), pending=()):
        return RoutePreview(sid, rev, status, placements, pending)

    if not entitlement.effective(now_ms):
        return result("NO_ACTIVE_RIGHTS")
    known = topology.index()
    routes = tuple(sorted(entitlement.route_ids))
    if not entitlement.route_ids <= known.keys():
        return result("ROUTE_MAPPING_REQUIRED", pending=routes)
    assigned = tuple(known[r] for r in routes)
    if len({p.panel_instance_id for p in assigned}) > 1 and (
            entitlement.traffic_limit_bytes or entitlement.ip_limit):
        return result("GLOBAL_LIMIT_ENFORCEMENT_REQUIRED", pending=routes)
    # Ignore evidence for different subscriptions/revisions. Reject ambiguous
    # duplicate evidence for this revision and logical route, even if identical.
    matching = {}
    for e in evidence:
        if e.subscription_id != sid or e.entitlement_revision != rev:
            continue
        r = e.placement.route_id
        if r not in entitlement.route_ids:
            continue
        if r in matching:
            return result("AMBIGUOUS_EVIDENCE", pending=routes)
        matching[r] = e
    ready = tuple(p for p in assigned if p.route_id in matching
                  and matching[p.route_id].placement == p
                  and matching[p.route_id].verified_until_ms > now_ms)
    verified = {p.route_id for p in ready}
    pending = tuple(r for r in routes if r not in verified)
    return result("LOCAL_VERIFIED" if not pending else
                  "PARTIAL" if ready else "VERIFICATION_REQUIRED", ready, pending)
