import unittest
from unittest.mock import patch
import release_panel2 as p

class StableServicesTests(unittest.TestCase):
    def setUp(self):
        self.service=p.StableServices()
        self.events=[]
        self.states={u:"active" for u in (*p.UNITS,*p.TRIGGERS)}
        self.states.update({u:"inactive" for u in p.JOBS})
        self.identity={u:{"User":"vpn4us","WorkingDirectory":str(p.APP)} for u in (*p.UNITS,*p.JOBS)}
        for u,t in p.EXPECTED_TRIGGER.items():
            self.identity[u]["TriggeredBy"]=t
        for path,u in zip(p.PATHS,(p.UNITS[2],p.UNITS[1])):
            self.identity[path]={"Triggers":u,"Paths":str(p.DATA/"services.enabled")+" (PathExists)"}
        for t,j in zip(p.TIMERS,p.JOBS):
            self.identity[t]={"Triggers":j}
        def prop(u,k):
            return self.states[u] if k=="ActiveState" else self.identity[u][k]
        def ctl(*args):
            self.events.append(args)
            if args[0] in ("stop","start"):
                for u in args[1:]:
                    self.states[u]="inactive" if args[0]=="stop" else "active"
        for name,value in (("prop",prop),("systemctl",ctl),("http_ok",lambda port:True),("live_environment",lambda unit:None)):
            patcher=patch.object(p,name,value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher=patch.object(p.time,"sleep",lambda s:None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_paths_stopped_before_services_and_resumed_after_health(self):
        self.service.stop()
        self.assertEqual(self.events,[("stop",*p.TRIGGERS),("stop",p.UNITS[2],p.UNITS[1],p.UNITS[0])])
        self.service.start()
        self.assertTrue(all(self.states[u]=="inactive" for u in p.TRIGGERS))
        self.service.health()
        self.assertEqual(self.events[-5:], [("start",*p.TRIGGERS),*[("is-active","--quiet",u) for u in p.TRIGGERS]])
        self.assertFalse(self.service.paused)

    def test_wrong_service_identity_refused_before_any_stop(self):
        self.identity[p.UNITS[1]]["User"]="root"
        with self.assertRaises(ValueError):
            self.service.stop()
        self.assertEqual(self.events,[])

    def test_unknown_trigger_refused_before_any_stop(self):
        self.identity[p.UNITS[1]]["TriggeredBy"]="unrelated.path"
        with self.assertRaises(ValueError):
            self.service.stop()
        self.assertEqual(self.events,[])

    def test_failed_maintenance_never_stops_bot(self):
        self.states[p.JOBS[0]]="failed"
        with self.assertRaises(RuntimeError):
            self.service.stop()
        self.assertEqual(self.events,[("stop",*p.TRIGGERS)])

    def test_guard_rejects_test_host(self):
        with patch.object(p.os,"geteuid",return_value=0),patch.object(p.socket,"gethostname",return_value="node1"):
            with self.assertRaises(ValueError):
                p.require_host()

    def test_privileged_files_not_allowed_in_app_payload(self):
        from release_manifest import source_path
        for name in ("release_panel2.py","release_panel2_worker.py","release_control_worker.py"):
            with self.assertRaises(ValueError):
                source_path(name)
