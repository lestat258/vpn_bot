from dataclasses import replace
import unittest
from unittest.mock import patch

from vpn4us_next.entitlements import (
    AddressBinding, Entitlement, EntitlementError, NewAddress,
    PlacementEvidence, Status, issue_address, preview_subscription,
)
from vpn4us_next.topology import Placement, Topology


NOW = 1797200000000
DE = Placement("de", "central-1", 100, "de-node-1")
NL = Placement("nl", "central-1", 102, "nl-node-1")


class EntitlementTests(unittest.TestCase):
    def setUp(self):
        self.rights = Entitlement(
            "subscription-1", 123456, 1, NOW + 100000, 0, 3,
            Status.ACTIVE, frozenset(("de", "nl"))
        )
        self.topology = Topology((DE, NL))
        self.evidence = tuple(
            PlacementEvidence(self.rights.subscription_id, 1, p, NOW + 10000)
            for p in (DE, NL)
        )

    def preview(self, rights=None, topology=None, evidence=None, now=NOW):
        return preview_subscription(
            self.rights if rights is None else rights,
            self.topology if topology is None else topology,
            self.evidence if evidence is None else evidence,
            now_ms=now,
        )

    def test_exact_verified_current_routes(self):
        result = self.preview()
        self.assertEqual(result.status, "LOCAL_VERIFIED")
        self.assertEqual(result.placements, (DE, NL))
        self.assertFalse(result.activation_allowed)
        self.assertEqual(result.pending_routes, ())
        self.assertEqual(result.mode, "PREVIEW")

    def test_expiry_boundary_and_unlimited_expiry(self):
        self.assertEqual(self.preview(now=self.rights.expires_ms).status, "NO_ACTIVE_RIGHTS")
        self.assertTrue(replace(self.rights, expires_ms=0).effective(NOW))

    def test_inactive_states_never_publish_routes(self):
        for state in (Status.SUSPENDED, Status.ARCHIVED, Status.REVOKED, Status.REVIEW):
            with self.subTest(state=state):
                result = self.preview(rights=replace(self.rights, state=state))
                self.assertEqual(result.status, "NO_ACTIVE_RIGHTS")
                self.assertEqual(result.placements, ())

    def test_old_revision_evidence_ignored(self):
        result = self.preview(rights=replace(self.rights, revision=2))
        self.assertEqual(result.status, "VERIFICATION_REQUIRED")
        self.assertEqual(result.pending_routes, ("de", "nl"))

    def test_other_subscription_evidence_ignored(self):
        result = self.preview(evidence=tuple(replace(e, subscription_id="other") for e in self.evidence))
        self.assertEqual(result.placements, ())
        self.assertEqual(result.status, "VERIFICATION_REQUIRED")

    def test_stale_evidence_ignored(self):
        result = self.preview(evidence=tuple(replace(e, verified_until_ms=NOW) for e in self.evidence))
        self.assertEqual(result.placements, ())

    def test_partial_preview_after_node_replacement(self):
        new = replace(DE, node_instance_id="de-node-2")
        result = self.preview(topology=Topology((new, NL)))
        self.assertEqual(result.status, "PARTIAL")
        self.assertEqual(result.placements, (NL,))
        self.assertEqual(result.pending_routes, ("de",))

    def test_panel_replacement_requires_exact_new_evidence(self):
        new_de = replace(DE, panel_instance_id="central-2")
        new_nl = replace(NL, panel_instance_id="central-2")
        new_topology = Topology((new_de, new_nl))
        self.assertEqual(self.preview(topology=new_topology).placements, ())
        fresh = tuple(PlacementEvidence("subscription-1", 1, p, NOW + 1000)
                      for p in (new_de, new_nl))
        result = self.preview(topology=new_topology, evidence=fresh)
        self.assertEqual(result.status, "LOCAL_VERIFIED")
        self.assertEqual(result.placements, (new_de, new_nl))

    def test_inbound_replacement_requires_new_evidence(self):
        result = self.preview(topology=Topology((replace(DE, inbound_id=103), NL)))
        self.assertEqual(result.placements, (NL,))

    def test_duplicate_evidence_held(self):
        result = self.preview(evidence=self.evidence + (self.evidence[0],))
        self.assertEqual(result.status, "AMBIGUOUS_EVIDENCE")
        self.assertEqual(result.placements, ())

    def test_unknown_route_requires_mapping(self):
        rights = replace(self.rights, route_ids=frozenset(("de", "missing")))
        self.assertEqual(self.preview(rights=rights).status, "ROUTE_MAPPING_REQUIRED")

    def test_unassigned_route_not_returned(self):
        rights = replace(self.rights, route_ids=frozenset(("nl",)))
        self.assertEqual(self.preview(rights=rights).placements, (NL,))

    def test_limited_multi_panel_requires_enforcement(self):
        other = replace(NL, panel_instance_id="independent-nl", node_instance_id=None)
        topo = Topology((DE, other))
        fresh = (self.evidence[0], replace(self.evidence[1], placement=other))
        for rights in (self.rights, replace(self.rights, ip_limit=0, traffic_limit_bytes=5000)):
            with self.subTest(rights=rights):
                result = self.preview(rights=rights, topology=topo, evidence=fresh)
                self.assertEqual(result.status, "GLOBAL_LIMIT_ENFORCEMENT_REQUIRED")
                self.assertEqual(result.placements, ())

    def test_unlimited_multi_panel_explicit_routes(self):
        other = replace(NL, panel_instance_id="independent-nl", node_instance_id=None)
        rights = replace(self.rights, ip_limit=0)
        result = self.preview(rights=rights, topology=Topology((DE, other)),
                              evidence=(self.evidence[0], replace(self.evidence[1], placement=other)))
        self.assertEqual(result.placements, (DE, other))

    def test_single_independent_panel_with_limits(self):
        other = replace(NL, panel_instance_id="independent-nl", node_instance_id=None)
        rights = replace(self.rights, route_ids=frozenset(("nl",)))
        result = self.preview(rights=rights, topology=Topology((DE, other)),
                              evidence=(replace(self.evidence[1], placement=other),))
        self.assertEqual(result.placements, (other,))

    def test_invalid_entitlement_rejected(self):
        for changes in ({"owner_id": True}, {"revision": 0}, {"ip_limit": -1},
                        {"expires_ms": -1}, {"traffic_limit_bytes": 1.5},
                        {"state": "active"}, {"route_ids": frozenset()},
                        {"route_ids": {"de"}}, {"subscription_id": "../x"}):
            with self.subTest(changes=changes), self.assertRaises(EntitlementError):
                replace(self.rights, **changes)

    def test_invalid_evidence_rejected(self):
        with self.assertRaises(EntitlementError):
            replace(self.evidence[0], verified_until_ms=0)
        with self.assertRaises(EntitlementError):
            self.preview(evidence=(object(),))

    def test_deterministic_preview_order(self):
        self.assertEqual(self.preview(),
                         self.preview(topology=Topology((NL, DE)), evidence=self.evidence[::-1]))

    def test_address_token_does_not_depend_on_panel(self):
        address = issue_address(self.rights.subscription_id)
        url = address.url("https://sub.example.invalid")
        new = replace(DE, panel_instance_id="new-panel")
        self.preview(topology=Topology((new, NL)))
        self.preview(rights=replace(self.rights, revision=2, expires_ms=NOW + 200000))
        self.assertEqual(address.url("https://sub.example.invalid"), url)
        self.assertTrue(address.binding.matches(address.token))
        self.assertEqual(address.binding.subscription_id, self.rights.subscription_id)
        self.assertEqual(len(address.token), 43)
        self.assertNotIn(address.token, repr(address))
        self.assertNotIn(address.binding.token_digest, repr(address))

    def test_distinct_issuance_tokens(self):
        first = issue_address("subscription-1")
        second = issue_address("subscription-2")
        self.assertNotEqual(first.binding.token_digest, second.binding.token_digest)
        self.assertFalse(first.binding.matches(second.token))

    def test_malformed_token_cannot_match(self):
        binding = issue_address("subscription-1").binding
        for token in ("", "x", "../" + "x" * 40, None, "A" * 44):
            self.assertFalse(binding.matches(token))

    def test_invalid_binding_rejected(self):
        with self.assertRaises(EntitlementError):
            AddressBinding("subscription-1", "raw-token")
        one = issue_address("subscription-1")
        two = issue_address("subscription-2")
        with self.assertRaises(EntitlementError):
            NewAddress(one.binding, two.token)

    def test_token_generation_uses_32_random_bytes(self):
        with patch("vpn4us_next.entitlements.secrets.token_urlsafe", return_value="A" * 43) as generator:
            issue_address("subscription-1")
        generator.assert_called_once_with(32)


if __name__ == "__main__":
    unittest.main()
