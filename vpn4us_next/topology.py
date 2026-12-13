"""Experimental topology contract. No network, database or live integration.

Panel IDs identify installation instances, not hostnames. A reinstall at the
same address must receive a new instance ID. This is a preview, NOT permission
to change panel state or restore clients.
"""
from dataclasses import dataclass
from enum import Enum
import re


class TopologyError(ValueError):
    pass


def _identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,95}", value):
        raise TopologyError("Invalid stable identifier")


@dataclass(frozen=True)
class Placement:
    route_id: str
    panel_instance_id: str
    inbound_id: int
    node_instance_id: str | None = None

    def __post_init__(self):
        _identifier(self.route_id)
        _identifier(self.panel_instance_id)
        if self.node_instance_id is not None:
            _identifier(self.node_instance_id)
        if type(self.inbound_id) is not int or self.inbound_id <= 0:
            raise TopologyError("Invalid inbound ID")

    @property
    def physical_key(self):
        return self.panel_instance_id, self.inbound_id


@dataclass(frozen=True)
class Topology:
    placements: tuple[Placement, ...]

    def __post_init__(self):
        if not isinstance(self.placements, tuple) or not self.placements:
            raise TopologyError("Expected nonempty immutable inventory")
        if any(not isinstance(p, Placement) for p in self.placements):
            raise TopologyError("Invalid placement")
        routes = [p.route_id for p in self.placements]
        physical = [p.physical_key for p in self.placements]
        if len(set(routes)) != len(routes):
            raise TopologyError("Duplicate logical route")
        if len(set(physical)) != len(physical):
            raise TopologyError("Ambiguous physical placement")

    def index(self):
        return {p.route_id: p for p in self.placements}


class ChangeKind(str, Enum):
    NODE_REPLACEMENT = "node_replacement"
    INBOUND_RECONCILIATION = "inbound_reconciliation"
    PANEL_REPLACEMENT = "panel_replacement"


@dataclass(frozen=True)
class RouteChange:
    before: Placement
    after: Placement
    kind: ChangeKind

    @property
    def requires_old_placement_isolation(self):
        return True

    @property
    def preserve_panel_client(self):
        return self.before.panel_instance_id == self.after.panel_instance_id


@dataclass(frozen=True)
class ReplacementPreview:
    changes: tuple[RouteChange, ...]
    retired_panel_instances: tuple[str, ...]
    # No execution or implicit approval is exposed.
    mode: str = "PREVIEW"


def preview_replacement(current: Topology, candidate: Topology, *,
                        affected_routes: frozenset[str]) -> ReplacementPreview:
    """Compare explicit inventories, retaining every logical route.

    Adding/removing service routes is a different workflow. This function
    cannot establish reachability, client identity, entitlement, isolation
    of old placements, or remaining quota. Those checks belong to a future
    independently gated executor. An offline panel is not proof of isolation.
    """
    if not isinstance(current, Topology) or not isinstance(candidate, Topology):
        raise TopologyError("Expected topology snapshots")
    if not isinstance(affected_routes, frozenset) or not affected_routes:
        raise TopologyError("Explicit nonempty replacement scope required")
    old, new = current.index(), candidate.index()
    if old.keys() != new.keys():
        raise TopologyError("Replacement must preserve logical routes")
    changed = frozenset(r for r in old if old[r] != new[r])
    if changed != affected_routes:
        raise TopologyError("Replacement differs from approved scope")
    # Moving an existing physical inbound to a different logical role is
    # ambiguous and is not supported by this initial replacement contract.
    old_physical = {p.physical_key: p.route_id for p in old.values()}
    for p in new.values():
        previous_role = old_physical.get(p.physical_key)
        if previous_role is not None and previous_role != p.route_id:
            raise TopologyError("Physical placement reassigned across logical routes")
    changes = []
    for route_id in sorted(changed):
        before, after = old[route_id], new[route_id]
        if before.panel_instance_id != after.panel_instance_id:
            kind = ChangeKind.PANEL_REPLACEMENT
        elif before.inbound_id != after.inbound_id:
            kind = ChangeKind.INBOUND_RECONCILIATION
        else:
            kind = ChangeKind.NODE_REPLACEMENT
        changes.append(RouteChange(before, after, kind))
    retired = tuple(sorted(
        {p.panel_instance_id for p in old.values()}
        - {p.panel_instance_id for p in new.values()}
    ))
    return ReplacementPreview(tuple(changes), retired)
