import base64
import json
import unittest
from deploy.check_subscription_routing import inspect_incy,inspect_happ,source

class RoutingProbeTests(unittest.TestCase):
    def test_incy_body_and_geo_interval(self):
        body=("vless://synthetic\nincy://autorouting/onadd/"+source("INCY")).encode()
        self.assertEqual(inspect_incy({"profile-update-interval":"24","routing-geo-update-interval":"24"},base64.b64encode(body)),
                         {"default_autorouting":True,"subscription_hours":"24","geo_hours":"24"})
    def test_static_or_wrong_source_not_autorouting(self):
        for link in ("incy://routing/onadd/"+source("INCY"),"incy://autorouting/onadd/https://example.invalid/profile.json"):
            self.assertFalse(inspect_incy({},link.encode())["default_autorouting"])
    def test_happ_json_matches_upstream(self):
        profile={"Name":"RoscomVPN","DirectSites":["geosite:private"]}
        link="happ://routing/onadd/"+base64.b64encode(json.dumps(profile).encode()).decode()
        headers={"routing":link,"routing-enable":"true","profile-update-interval":"24"}
        self.assertEqual(inspect_happ(headers,b"vless://synthetic",profile),
            {"profile_received":True,"routing_enabled":True,"matches_current_default":True,"subscription_hours":"24"})
        self.assertFalse(inspect_happ(headers,b"",{"Name":"changed"})["matches_current_default"])
    def test_invalid_routing_no_profile(self):
        self.assertFalse(inspect_happ({"routing":"happ://routing/onadd/invalid"},b"",{})["profile_received"])
