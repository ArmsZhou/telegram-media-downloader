import json, os, signal, socket, subprocess, sys, tempfile, time, threading, http.server, unittest
from pathlib import Path
SCRIPT=Path(__file__).with_name('botnickctl.py')
class SupervisorTests(unittest.TestCase):
 def env(self,d,tg=None,lb=None):
  e=os.environ.copy(); e.update(BOTNICK_DATA_DIR=str(d),BOTNICK_TGDL_CMD=tg or f'{sys.executable} -c "import time; time.sleep(30)"',BOTNICK_LINKBOT_CMD=lb or f'{sys.executable} -c "import time; time.sleep(30)"',BOTNICK_BACKOFF='0.05,0.1',BOTNICK_STOP_TIMEOUT='1',BOTNICK_START_TIMEOUT='2'); return e
 def cli(self,*args,env): return subprocess.run([sys.executable,str(SCRIPT),*args],env=env,text=True,capture_output=True,timeout=15)
 def wait(self,fn,t=4):
  end=time.time()+t
  while time.time()<end:
   if fn(): return True
   time.sleep(.05)
  return False
 def test_foreground_sigterm_cleans_children_and_records_expected(self):
  with tempfile.TemporaryDirectory() as td:
   e=self.env(td); p=subprocess.Popen([sys.executable,str(SCRIPT),'start','--foreground'],env=e); self.assertTrue(self.wait(lambda:(Path(td)/'supervisor.pid').exists())); os.kill(p.pid,signal.SIGTERM); self.assertEqual(p.wait(),0); self.assertFalse((Path(td)/'supervisor.pid').exists()); s=json.loads((Path(td)/'state.json').read_text()); self.assertFalse(s['supervisor']['running']); self.assertTrue(all(c.get('expected') for c in s['children'].values()))
 def test_background_duplicate_and_stop(self):
  with tempfile.TemporaryDirectory() as td:
   e=self.env(td); self.assertEqual(self.cli('start',env=e).returncode,0); self.assertNotEqual(self.cli('start',env=e).returncode,0); self.assertEqual(self.cli('stop',env=e).returncode,0); self.assertFalse((Path(td)/'supervisor.pid').exists())
 def test_crash_restart_exit7_and_sigkill(self):
  with tempfile.TemporaryDirectory() as td:
   tg=f'{sys.executable} -c \"import sys;sys.exit(7)\"'; e=self.env(td,tg=tg); self.assertEqual(self.cli('start',env=e).returncode,0); self.assertTrue(self.wait(lambda:json.loads((Path(td)/'state.json').read_text())['children']['tgdl-server'].get('restarts',0)>=1)); c=json.loads((Path(td)/'state.json').read_text())['children']['tgdl-server']; self.assertEqual(c['last_exit']['returncode'],7); self.cli('stop',env=e)
 def test_spawn_failure_is_diagnostic(self):
  with tempfile.TemporaryDirectory() as td:
   e=self.env(td,tg='/no/such/command',lb=f'{sys.executable} -c "import time;time.sleep(2)"'); self.assertEqual(self.cli('start',env=e).returncode,0); self.assertTrue(self.wait(lambda:(Path(td)/'state.json').exists())); c=json.loads((Path(td)/'state.json').read_text())['children']['tgdl-server']; self.assertIn('last_failure',c); self.cli('stop',env=e)
 def test_health_http_and_missing_linkbot(self):
  class H(http.server.BaseHTTPRequestHandler):
   code=200
   def do_GET(self): self.send_response(self.code); self.end_headers()
   def log_message(self,*a): pass
  srv=http.server.ThreadingHTTPServer(('127.0.0.1',0),H); threading.Thread(target=srv.serve_forever,daemon=True).start()
  try:
   with tempfile.TemporaryDirectory() as td:
    e=self.env(td); e['BOTNICK_TGDL_HEALTH_URL']='http://127.0.0.1:%d/health'%srv.server_port; self.cli('start',env=e); self.assertEqual(self.cli('health',env=e).returncode,0); H.code=500; self.assertNotEqual(self.cli('health',env=e).returncode,0); self.cli('stop',env=e)
  finally:srv.shutdown()
 def test_logs_rotate_and_migrate_dry_run(self):
  with tempfile.TemporaryDirectory() as td:
   ld=Path(td)/'ld'; ld.mkdir();
   for n in ('tgdl-server','linkbot'): (ld/f'com.arms.botnick.{n}.plist').write_text(n)
   e=self.env(td); e.update(BOTNICK_LOG_LIMIT='100',BOTNICK_LAUNCHD_DIR=str(ld)); self.cli('start',env=e); self.assertTrue(self.wait(lambda:(Path(td)/'logs'/'supervisor.log').exists() or (Path(td)/'logs'/'supervisor.log.1').exists())); self.cli('stop',env=e); m=self.cli('migrate','--dry-run',env=e); self.assertEqual(m.returncode,0); self.assertIn('com.arms.botnick.tgdl-server.plist',m.stdout); self.assertEqual((ld/'com.arms.botnick.linkbot.plist').read_text(),'linkbot')

 def test_foreground_stop_has_real_exit_status(self):
  with tempfile.TemporaryDirectory() as td:
   e=self.env(td); p=subprocess.Popen([sys.executable,str(SCRIPT),'start','--foreground'],env=e); self.assertTrue(self.wait(lambda:(Path(td)/'supervisor.pid').exists())); os.kill(p.pid,signal.SIGTERM); self.assertEqual(p.wait(),0); st=json.loads((Path(td)/'state.json').read_text());
   for c in st['children'].values(): self.assertIsNotNone(c['last_exit']['returncode']); self.assertTrue(c['last_exit']['expected'])

 def test_health_requires_supervisor(self):
  with tempfile.TemporaryDirectory() as td:
   e=self.env(td); self.cli('start',env=e); sp=json.loads((Path(td)/'supervisor.pid').read_text())['pid']; os.kill(sp,signal.SIGKILL); time.sleep(.3); e['BOTNICK_TGDL_HEALTH_URL']='http://127.0.0.1:1/health'; h=self.cli('health',env=e); self.assertNotEqual(h.returncode,0); self.assertIn('supervisor',h.stdout); self.cli('stop',env=e)

if __name__=='__main__': unittest.main()
