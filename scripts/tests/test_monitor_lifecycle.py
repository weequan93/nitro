"""Exercise delayed shutdown and stale sockets without touching real sessions."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


MONITOR = Path(__file__).resolve().parents[1] / "nitro-node-monitor.sh"
FAKE_SCREEN = '''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
p=Path(os.environ['TEST_SCREEN_STATE'])
state=json.loads(p.read_text())
args=sys.argv[1:]
state.setdefault('commands',[]).append(args)
if args[0]=='-wipe' and state.get('dead'):
    state['exists']=False
if args[0]=='-S':
    assert args==['-S','nitro-monitor','-X','quit']
    state['quit']=True
if args[0]=='-ls':
    if state.get('quit') and state['mode']=='delayed':
        state['polls']=state.get('polls',0)+1
        if state['polls']>=3:
            state['exists']=False
    if state['exists']:
        print('123.nitro-monitor (Detached)')
    print('456.monitor (Detached)')
    print('789.nitro-monitor-other (Detached)')
p.write_text(json.dumps(state))
'''


class LifecycleTests(unittest.TestCase):
    def stop(self, mode, exists=True, dead=False):
        with tempfile.TemporaryDirectory(prefix="nitro-lifecycle-") as temp:
            root=Path(temp)
            state=root/"state.json"
            state.write_text(json.dumps({"mode":mode,"exists":exists,"dead":dead}))
            (root/"screen").write_text(FAKE_SCREEN)
            (root/"sleep").write_text("#!/bin/sh\nexit 0\n")
            (root/"screen").chmod(0o755)
            (root/"sleep").chmod(0o755)
            env=dict(os.environ, PATH=str(root)+os.pathsep+os.environ["PATH"],
                     TEST_SCREEN_STATE=str(state), NITRO_MONITOR_SESSION="nitro-monitor")
            result=subprocess.run(["bash",str(MONITOR),"stop"],env=env,
                                  capture_output=True,text=True,timeout=15)
            return result,json.loads(state.read_text())

    def test_waits_for_delayed_shutdown(self):
        result,state=self.stop("delayed")
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertFalse(state["exists"])
        self.assertEqual(state["polls"],3)
        self.assertIn("Stopped screen session",result.stdout)

    def test_already_stopped_ignores_other_sessions(self):
        result,state=self.stop("delayed",exists=False)
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertNotIn(["-S","nitro-monitor","-X","quit"],state["commands"])
        self.assertIn("already stopped",result.stdout)

    def test_removes_stale_socket(self):
        result,state=self.stop("delayed",dead=True)
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertFalse(state["exists"])
        self.assertNotIn(["-S","nitro-monitor","-X","quit"],state["commands"])

    def test_reports_timeout_instead_of_success(self):
        result,state=self.stop("stubborn")
        self.assertEqual(result.returncode,1)
        self.assertTrue(state["exists"])
        self.assertIn("still exists",result.stderr)


if __name__=="__main__":
    unittest.main(verbosity=2)
