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

 def test_health_supervisor_isolation_with_http_200(self):
  class H(http.server.BaseHTTPRequestHandler):
   def do_GET(self): self.send_response(200); self.end_headers(); self.wfile.write(b'ok')
   def log_message(self,*a): pass
  srv=http.server.ThreadingHTTPServer(('127.0.0.1',0),H); threading.Thread(target=srv.serve_forever,daemon=True).start()
  try:
   with tempfile.TemporaryDirectory() as td:
    e=self.env(td); e['BOTNICK_TGDL_HEALTH_URL']='http://127.0.0.1:%d/health'%srv.server_port; self.assertEqual(self.cli('start',env=e).returncode,0); sp=json.loads((Path(td)/'supervisor.pid').read_text())['pid']; os.kill(sp,signal.SIGKILL); time.sleep(.4); h=self.cli('health',env=e); self.assertNotEqual(h.returncode,0); self.assertIn('supervisor: not running',h.stdout); self.assertIn('tgdl-server: ok',h.stdout); self.assertIn('linkbot: ok',h.stdout); self.cli('stop',env=e)
  finally: srv.shutdown()


 def test_sigkill_records_signal_and_restarts(self):
  with tempfile.TemporaryDirectory() as td:
   e=self.env(td,tg=f'{sys.executable} -c "import os,signal;os.kill(os.getpid(),signal.SIGKILL)"'); self.assertEqual(self.cli('start',env=e).returncode,0); self.assertTrue(self.wait(lambda:json.loads((Path(td)/'state.json').read_text())['children']['tgdl-server'].get('last_exit',{}).get('returncode')==-9)); c=json.loads((Path(td)/'state.json').read_text())['children']['tgdl-server']; self.assertEqual(c['last_exit']['signal'],9); self.assertGreaterEqual(c['restarts'],1); self.cli('stop',env=e)

 def test_stable_runtime_resets_backoff(self):
  with tempfile.TemporaryDirectory() as td:
   e=self.env(td,tg=f'{sys.executable} -c "import time;time.sleep(.3);raise SystemExit(7)"'); e.update(BOTNICK_STABLE_SECONDS='.2',BOTNICK_BACKOFF='0.2,1'); self.assertEqual(self.cli('start',env=e).returncode,0); self.assertTrue(self.wait(lambda:json.loads((Path(td)/'state.json').read_text())['children']['tgdl-server'].get('backoff_seconds')==.2,3)); c=json.loads((Path(td)/'state.json').read_text())['children']['tgdl-server']; self.assertEqual(c['consecutive_failures'],0); self.cli('stop',env=e)

 def test_linkbot_missing_makes_health_fail(self):
  with tempfile.TemporaryDirectory() as td:
   e=self.env(td,lb=f'{sys.executable} -c "raise SystemExit(2)"'); e['BOTNICK_BACKOFF']='10'; e['BOTNICK_TGDL_HEALTH_URL']='http://127.0.0.1:1/health'; self.cli('start',env=e); time.sleep(.4); h=self.cli('health',env=e); self.assertNotEqual(h.returncode,0); self.assertIn('linkbot',h.stdout); self.cli('stop',env=e)

 def test_sigkill_supervisor_stop_fallback_updates_state(self):
  with tempfile.TemporaryDirectory() as td:
   e=self.env(td); self.cli('start',env=e); self.assertTrue(self.wait(lambda:(Path(td)/'supervisor.pid').exists())); sp=json.loads((Path(td)/'supervisor.pid').read_text())['pid']; os.kill(sp,signal.SIGKILL); time.sleep(.2); self.cli('stop',env=e); st=json.loads((Path(td)/'state.json').read_text()); self.assertTrue(all(not c['running'] and c['expected'] for c in st['children'].values())); self.assertFalse(any((Path(td)/x).exists() for x in ('supervisor.pid','tgdl-server.pid','linkbot.pid')))

 def test_restart_after_supervisor_sigkill_cleans_stale_children(self):
  with tempfile.TemporaryDirectory() as td:
   tg=f'{sys.executable} -c "import time; time.sleep(30)" tgdl-server'; lb=f'{sys.executable} -c "import time; time.sleep(30)" link_bot.py'; e=self.env(td,tg=tg,lb=lb); self.assertEqual(self.cli('start',env=e).returncode,0); self.assertTrue(self.wait(lambda:json.loads((Path(td)/'state.json').read_text())['children']['linkbot'].get('pid'))); old={n:json.loads((Path(td)/'state.json').read_text())['children'][n]['pid'] for n in ('tgdl-server','linkbot')}; sp=json.loads((Path(td)/'supervisor.pid').read_text())['pid']; os.kill(sp,signal.SIGKILL); self.assertTrue(self.wait(lambda:not (Path(td)/'supervisor.pid').exists() or json.loads((Path(td)/'supervisor.pid').read_text())['pid']==sp)); time.sleep(.2); p=subprocess.Popen([sys.executable,str(SCRIPT),'start','--foreground'],env=e); self.assertTrue(self.wait(lambda:json.loads((Path(td)/'supervisor.pid').read_text())['pid']==p.pid)); self.assertTrue(self.wait(lambda:all(not self.pid_alive(old[n]) for n in old))); new={n:json.loads((Path(td)/'state.json').read_text())['children'][n].get('pid') for n in old}; self.assertTrue(all(new[n] and new[n]!=old[n] for n in old)); os.kill(p.pid,signal.SIGTERM); self.assertEqual(p.wait(),0)
 def pid_alive(self,pid):
  try: os.kill(int(pid),0); return True
  except OSError: return False
 def test_concurrent_starts_one_wins(self):
  with tempfile.TemporaryDirectory() as td:
   e=self.env(td); ps=[subprocess.Popen([sys.executable,str(SCRIPT),'start'],env=e,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True) for _ in range(2)]; rs=[p.wait() for p in ps]; self.assertEqual(rs.count(0),1); self.assertEqual(rs.count(1),1); self.cli('stop',env=e)


 def test_all_logs_rotate_without_source_files(self):
  with tempfile.TemporaryDirectory() as td:
   before=set(x.name for x in Path(SCRIPT.parent).iterdir()); spam='import sys,time;sys.stdout.write("x"*200000);sys.stdout.flush();time.sleep(1)'; e=self.env(td,tg=f'{sys.executable} -c "{spam}"',lb=f'{sys.executable} -c "{spam}"'); e['BOTNICK_LOG_LIMIT']='1000'; self.cli('start',env=e); self.assertTrue(self.wait(lambda:all((Path(td)/'logs'/f'{n}.log.1').exists() for n in ('tgdl-server','linkbot')),3)); self.cli('stop',env=e); after=set(x.name for x in Path(SCRIPT.parent).iterdir()); self.assertEqual(before,after)


 def test_migrate_dry_run_is_zero_side_effect(self):
  import hashlib
  with tempfile.TemporaryDirectory() as td:
   ld=Path(td)/'launchagents'; ld.mkdir(); jobs=[ld/'com.arms.botnick.tgdl-server.plist',ld/'com.arms.botnick.linkbot.plist']
   for j in jobs: j.write_text(j.name)
   hashes={j:hashlib.sha256(j.read_bytes()).hexdigest() for j in jobs}; fake=Path(td)/'bin'; fake.mkdir(); marker=Path(td)/'launchctl.called'; (fake/'launchctl').write_text('#!/bin/sh\ntouch \"$MARKER\"\n'); (fake/'launchctl').chmod(0o755)
   e=self.env(td); e.update(BOTNICK_LAUNCHD_DIR=str(ld),PATH=str(fake)+os.pathsep+e['PATH'],MARKER=str(marker),BOTNICK_TGDL_HEALTH_URL='http://127.0.0.1:1/health'); self.assertEqual(self.cli('start',env=e).returncode,0); self.cli('status',env=e); self.cli('health',env=e); self.cli('stop',env=e); m=self.cli('migrate','--dry-run',env=e); self.assertEqual(m.returncode,0); self.assertFalse(marker.exists()); self.assertIn('bootout',m.stdout); [self.assertIn(j.name,m.stdout) for j in jobs]; self.assertEqual(hashes,{j:hashlib.sha256(j.read_bytes()).hexdigest() for j in jobs}); jobs[1].unlink(); missing=self.cli('migrate','--dry-run',env=e); self.assertNotEqual(missing.returncode,0); self.assertIn('missing',missing.stdout)

if __name__=='__main__': unittest.main()
