"""Exercise the actual issuance helper with installed runtime dependencies, no network."""
import unittest
from test_release_invariants import inbound,EMAIL,UID,SID

class IssuanceFlowTests(unittest.TestCase):
    def test_issue_posts_vision_and_checks_both_reads(self):
        from unittest.mock import Mock,patch
        from services.vpn_service import _create_verified_client
        row=inbound(92,present=False)
        row.update(disableFlow=False,streamSettings={"network":"tcp","security":"reality"})
        xui=Mock()
        xui.get_inbounds.return_value=[row]
        payload={"client":{"email":EMAIL,"expiryTime":1800000000000,"totalGB":0,"limitIp":10},"inboundIds":[92]}
        with patch("admin_key_edit.assert_supported"),patch("inbound_policy.select_for_server",return_value=[92]),patch("vpn_issue_journal.start_issue",return_value=1),patch("vpn_client_verify.confirm_vless_client",return_value={"uuid":UID,"subid":SID}) as confirm:
            self.assertEqual(_create_verified_client(xui,123,1,EMAIL,1,payload,False),(1,UID,SID))
        self.assertEqual(payload["client"]["flow"],"xtls-rprx-vision")
        xui._request.assert_called_once_with("POST","/panel/api/clients/add",payload,retries=1)
        self.assertEqual(confirm.call_count,2)
        for call in confirm.call_args_list:
            self.assertEqual(call.kwargs["expected_flows"],{92:"xtls-rprx-vision"})

