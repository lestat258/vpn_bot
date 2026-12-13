import unittest

from vpn4us_next.topology import (
    ChangeKind, Placement, Topology, TopologyError, preview_replacement,
)


def topology(*placements):
    return Topology(placements)


def preview(before, after, *scope):
    return preview_replacement(before, after, affected_routes=frozenset(scope))


class TopologyPreviewTests(unittest.TestCase):
    def setUp(self):
        self.de = Placement("de", "central-1", 100, "de-node-1")
        self.nl = Placement("nl", "central-1", 102, "nl-node-1")
        self.central = topology(self.de, self.nl)

    def test_node_replacement_preserves_panel_client(self):
        plan = preview(self.central, topology(
            Placement("de", "central-1", 100, "de-node-2"), self.nl), "de")
        self.assertEqual(plan.mode, "PREVIEW")
        self.assertEqual(plan.changes[0].kind, ChangeKind.NODE_REPLACEMENT)
        self.assertTrue(plan.changes[0].preserve_panel_client)
        self.assertTrue(plan.changes[0].requires_old_placement_isolation)
        self.assertEqual(plan.retired_panel_instances, ())

    def test_inbound_replacement_preserves_panel_client(self):
        plan = preview(self.central, topology(
            Placement("de", "central-1", 200, "de-node-1"), self.nl), "de")
        self.assertEqual(plan.changes[0].kind, ChangeKind.INBOUND_RECONCILIATION)
        self.assertTrue(plan.changes[0].preserve_panel_client)

    def test_central_panel_replacement(self):
        plan = preview(self.central, topology(
            Placement("de", "central-2", 100, "de-node-1"),
            Placement("nl", "central-2", 102, "nl-node-1")), "nl", "de")
        self.assertEqual(plan.retired_panel_instances, ("central-1",))
        self.assertEqual([c.before.route_id for c in plan.changes], ["de", "nl"])
        self.assertTrue(all(c.kind == ChangeKind.PANEL_REPLACEMENT for c in plan.changes))
        self.assertTrue(all(not c.preserve_panel_client for c in plan.changes))

    def test_independent_servers_may_share_inbound_number(self):
        old = topology(Placement("de", "de-1", 1), Placement("nl", "nl-1", 1))
        new = topology(Placement("de", "de-2", 1), Placement("nl", "nl-1", 1))
        plan = preview(old, new, "de")
        self.assertEqual(plan.retired_panel_instances, ("de-1",))
        self.assertEqual(len(plan.changes), 1)
        self.assertEqual(plan.changes[0].kind, ChangeKind.PANEL_REPLACEMENT)

    def test_mixed_topology_preserves_unaffected_route(self):
        before = topology(self.de, self.nl, Placement("direct", "direct-1", 1))
        after = topology(self.de, self.nl, Placement("direct", "direct-2", 1))
        self.assertEqual(len(preview(before, after, "direct").changes), 1)

    def test_partial_move_does_not_retire_shared_panel(self):
        plan = preview(self.central, topology(Placement("de", "direct-1", 1), self.nl), "de")
        self.assertEqual(plan.retired_panel_instances, ())

    def test_scope_must_match_exact_changes(self):
        candidate = topology(Placement("de", "central-2", 100), self.nl)
        for scope in ((), ("nl",), ("de", "nl")):
            with self.subTest(scope=scope), self.assertRaises(TopologyError):
                preview(self.central, candidate, *scope)

    def test_no_silent_route_removal(self):
        with self.assertRaises(TopologyError):
            preview(self.central, topology(self.de), "nl")

    def test_no_silent_route_addition(self):
        with self.assertRaises(TopologyError):
            preview(self.central, topology(self.de, self.nl, Placement("new", "p", 1)), "new")

    def test_duplicate_role_rejected(self):
        with self.assertRaises(TopologyError):
            topology(self.de, Placement("de", "other", 2))

    def test_duplicate_physical_placement_rejected(self):
        with self.assertRaises(TopologyError):
            topology(self.de, Placement("other", "central-1", 100))

    def test_physical_role_swap_rejected(self):
        with self.assertRaises(TopologyError):
            preview(self.central, topology(
                Placement("de", "central-1", 102),
                Placement("nl", "central-1", 100)), "de", "nl")

    def test_invalid_identifiers_and_inbounds_rejected(self):
        for value in (0, -1, True, "100"):
            with self.subTest(value=value), self.assertRaises(TopologyError):
                Placement("de", "p", value)
        with self.assertRaises(TopologyError):
            Placement("de", "https://panel.example", 1)

    def test_preview_has_no_side_effects_and_is_deterministic(self):
        candidate = topology(self.nl, Placement("de", "central-2", 100))
        plan = preview(self.central, candidate, "de")
        self.assertEqual(plan, preview(topology(self.nl, self.de), candidate, "de"))
        self.assertEqual(self.central.index()["de"], self.de)
        self.assertEqual(plan.mode, "PREVIEW")


if __name__ == "__main__":
    unittest.main()
