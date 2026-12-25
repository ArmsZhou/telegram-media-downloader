import json, os, subprocess, sys, tempfile, time, unittest
from pathlib import Path
SCRIPT=Path(__file__).with_name('botnickctl.py')
class SupervisorTests(unittest.TestCase):
 def env(self,d):
  e=os.environ.copy(); e['BOTNICK_DATA_DIR']=str(d); e['BOTNICK_TGDL_CMD']=f'{sys.executable} -c "import time; time.sleep(30)"'; e['BOTNICK_LINKBOT_CMD']=f'{sys.executable} -c "import time; time.sleep(30)"'; e['BOTNICK_TGDL_HEALTH_URL']='http://127.0.0.1:1/health'; return e
 def cli(self,*args,env=None): return subprocess.run([sys.executable,str(SCRIPT),*args],env=env,text=True,capture_output=True,timeout=20)
 def test_lifecycle_and_dry_run(self):
  with tempfile.TemporaryDirectory() as td:
   e=self.env(td); self.assertEqual(self.cli('start',env=e).returncode,0); time.sleep(.5); s=self.cli('status','--json',env=e); self.assertEqual(s.returncode,0); self.assertTrue(json.loads(s.stdout)['supervisor']['running']); self.assertNotEqual(self.cli('start',env=e).returncode,0); self.assertEqual(self.cli('migrate','--dry-run',env=e).returncode,0); self.assertEqual(self.cli('stop',env=e).returncode,0); self.assertFalse((Path(td)/'supervisor.pid').exists())
if __name__=='__main__': unittest.main()
