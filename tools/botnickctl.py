#!/usr/bin/env python3
"""Botnick supervisor for tgdl-server and linkbot (Python 3.9+, stdlib only)."""
import argparse, json, os, signal, subprocess, sys, time, urllib.request, urllib.error, shlex
from pathlib import Path

NAME='botnick'; CHILD_NAMES=('tgdl-server','linkbot')
DEFAULT_ROOT=Path.home()/'Library'/'Application Support'/'BotnickTGDL'

def root(): return Path(os.environ.get('BOTNICK_DATA_DIR', str(DEFAULT_ROOT))).expanduser()
def paths():
 r=root(); return {'root':r,'logs':r/'logs','state':r/'state.json','supervisor_pid':r/'supervisor.pid','pids':{n:r/(n+'.pid') for n in CHILD_NAMES},'supervisor_log':r/'logs'/'supervisor.log','logs_by':{n:r/'logs'/(n+'.log') for n in CHILD_NAMES}}
def now(): return time.time()
def atomic_json(path, obj):
 path.parent.mkdir(parents=True, exist_ok=True); tmp=path.with_suffix(path.suffix+'.tmp'); tmp.write_text(json.dumps(obj,indent=2,sort_keys=True)); tmp.replace(path)
def read_state(p):
 try: return json.loads(p['state'].read_text())
 except Exception: return {'started_at':None,'supervisor':{},'children':{n:{'name':n,'restarts':0,'recent_exits':[]} for n in CHILD_NAMES}}
def log(path,msg):
 path.parent.mkdir(parents=True,exist_ok=True)
 with path.open('a') as f: f.write(time.strftime('%Y-%m-%dT%H:%M:%S%z')+' '+msg+'\n')
 try:
  if path.stat().st_size>5*1024*1024:
   old=path.with_suffix(path.suffix+'.1');
   if old.exists(): old.unlink()
   path.rename(old)
 except OSError: pass

def pid_alive(pid):
 if not pid:return False
 try: os.kill(int(pid),0); return True
 except (OSError,ValueError): return False

def commands():
 tg=os.environ.get('BOTNICK_TGDL_CMD')
 if tg: tc=shlex.split(tg)
 else:
  exe=Path.home()/'Library'/'Application Support'/'BotnickTGDL'/'tgdl-server'
  tc=[str(exe if exe.exists() else Path(__file__).resolve().parents[1]/'core-service'/'tgdl-server')]
 lb=os.environ.get('BOTNICK_LINKBOT_CMD')
 if lb: lc=shlex.split(lb)
 else:
  script=Path(__file__).resolve().parent/'link_bot.py'; env=Path(__file__).resolve().parent/'.linkbot.env'
  if env.exists(): lc=['/bin/zsh','-lc',f"set -a; source {shlex.quote(str(env))}; set +a; exec {shlex.quote(sys.executable)} {shlex.quote(str(script))}"]
  else: lc=[sys.executable,str(script)]
 return {'tgdl-server':tc,'linkbot':lc}

def child_env():
 e=os.environ.copy(); e.setdefault('TGDL_DATA_DIR',str(root()/'data')); e.setdefault('TGDL_BIND_HOST','127.0.0.1'); e.setdefault('PORT',os.environ.get('BOTNICK_TGDL_PORT','37591')); return e

class Supervisor:
 def __init__(self, foreground=False):
  self.p=paths(); self.foreground=foreground; self.stop_requested=False; self.procs={}; self.expected=set(); self.backoffs={n:0 for n in CHILD_NAMES}; self.restart_at={}
 def handle(self, sig, frame): self.stop_requested=True
 def write(self,s): atomic_json(self.p['state'],s)
 def spawn(self,n,s):
  cmd=commands()[n]; lf=self.p['logs_by'][n]; lf.parent.mkdir(parents=True,exist_ok=True)
  f=lf.open('a'); proc=subprocess.Popen(cmd,cwd=str(root() if n=='tgdl-server' else Path(__file__).resolve().parents[1]),env=child_env(),stdout=f,stderr=subprocess.STDOUT,start_new_session=True)
  self.procs[n]=(proc,f); self.backoffs[n]=0; s['children'].setdefault(n,{}).update({'name':n,'pid':proc.pid,'started_at':now(),'restarts':s['children'].get(n,{}).get('restarts',0),'log_path':str(lf),'running':True}); atomic_json(self.p['pids'][n],{'pid':proc.pid,'started_at':now()}); log(self.p['supervisor_log'],f'started {n} pid={proc.pid}')
 def run(self):
  p=self.p; p['root'].mkdir(parents=True,exist_ok=True); p['logs'].mkdir(exist_ok=True)
  s=read_state(p); s.update({'started_at':now(),'supervisor':{'pid':os.getpid(),'running':True,'started_at':now()},'children':s.get('children',{})}); atomic_json(p['supervisor_pid'],{'pid':os.getpid(),'started_at':now()}); atomic_json(p['state'],s)
  signal.signal(signal.SIGTERM,self.handle); signal.signal(signal.SIGINT,self.handle); signal.signal(signal.SIGHUP,self.handle)
  for n in CHILD_NAMES:self.spawn(n,s)
  while not self.stop_requested:
   for n in CHILD_NAMES:
    if n not in self.procs: continue
    proc,f=self.procs[n]; rc=proc.poll()
    if rc is None: continue
    f.close(); c=s['children'][n]; runtime=max(0,now()-c.get('started_at',now())); c.update({'running':False,'pid':None,'last_exit':{'time':now(),'returncode':rc,'signal':(-rc if rc<0 else None),'runtime':runtime,'expected':False}}); c.setdefault('recent_exits',[]).append(c['last_exit']); c['recent_exits']=c['recent_exits'][-10:]; c['restarts']=c.get('restarts',0)+1; self.procs.pop(n); p['pids'][n].unlink(missing_ok=True); atomic_json(p['state'],s); log(p['supervisor_log'],f'{n} exited rc={rc}, restarting'); delay=[1,2,5,10,20,40,60][min(c['restarts']-1,6)]; self.restart_at[n]=now()+delay
    if n not in self.procs and not self.stop_requested and now() >= self.restart_at.get(n,0): self.spawn(n,s); atomic_json(p['state'],s)
   for n in CHILD_NAMES:
    if n not in self.procs and not self.stop_requested and n in self.restart_at and now() >= self.restart_at[n]:
     self.spawn(n,s); self.restart_at.pop(n,None); atomic_json(p['state'],s)
   time.sleep(.2)
  for n,(proc,f) in list(self.procs.items()):
   self.expected.add(n)
   if proc.poll() is None:
    try: proc.terminate()
    except OSError: pass
  deadline=now()+10
  while any(x[0].poll() is None for x in self.procs.values()) and now()<deadline: time.sleep(.1)
  for n,(proc,f) in self.procs.items():
   if proc.poll() is None:
    try: proc.kill()
    except OSError: pass
   f.close(); p['pids'][n].unlink(missing_ok=True); c=s['children'][n]; c.update({'running':False,'pid':None});
   if c.get('recent_exits'): c['recent_exits'][-1]['expected']=True
  s['supervisor']['running']=False; s['supervisor']['stopped_at']=now(); atomic_json(p['state'],s); p['supervisor_pid'].unlink(missing_ok=True); log(p['supervisor_log'],'stopped'); return 0

def snapshot():
 p=paths(); s=read_state(p); sp=s.get('supervisor',{}); spid=sp.get('pid'); s['supervisor']['running']=bool(spid and pid_alive(spid)); out={'supervisor':sp,'children':{}}
 for n in CHILD_NAMES:
  c=s['children'].get(n,{'name':n}); pid=c.get('pid'); running=bool(pid and pid_alive(pid)); c['running']=running; c['uptime']=now()-c['started_at'] if running and c.get('started_at') else None; out['children'][n]=c
 return out
def main(argv=None):
 ap=argparse.ArgumentParser(); sub=ap.add_subparsers(dest='cmd',required=True)
 st=sub.add_parser('start'); st.add_argument('--foreground',action='store_true'); sub.add_parser('stop'); sub.add_parser('restart'); q=sub.add_parser('status'); q.add_argument('--json',action='store_true'); sub.add_parser('health'); sub.add_parser('logs'); mg=sub.add_parser('migrate'); mg.add_argument('--dry-run',action='store_true');
 a=ap.parse_args(argv); p=paths()
 if a.cmd=='start':
  old=read_state(p).get('supervisor',{}).get('pid');
  if old and pid_alive(old): print(f'already running (pid {old})',file=sys.stderr); return 1
  if a.foreground:return Supervisor(True).run()
  p['root'].mkdir(parents=True,exist_ok=True); subprocess.Popen([sys.executable,str(Path(__file__).resolve()),'start','--foreground'],start_new_session=True,stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL); print('started'); return 0
 if a.cmd=='stop':
  d=snapshot(); pid=d['supervisor'].get('pid');
  if not pid or not pid_alive(pid): p['supervisor_pid'].unlink(missing_ok=True); print('not running'); return 0
  os.kill(pid,signal.SIGTERM); deadline=now()+15
  while pid_alive(pid) and now()<deadline: time.sleep(.1)
  if pid_alive(pid): os.kill(pid,signal.SIGKILL); return 1
  print('stopped'); return 0
 if a.cmd=='restart':
  main(['stop']); return main(['start'])
 if a.cmd=='status':
  d=snapshot();
  if a.json: print(json.dumps(d,indent=2,sort_keys=True))
  else:
   print('supervisor: '+('running' if d['supervisor'].get('running') else 'stopped'))
   for n,c in d['children'].items(): print(f"{n}: {'running' if c.get('running') else 'stopped'} pid={c.get('pid')} restarts={c.get('restarts',0)}")
  return 0
 if a.cmd=='logs':
  for n,fp in p['logs_by'].items():
   print(f'== {n} {fp} ==')
   if fp.exists():
    try: print(''.join(fp.read_text(errors='replace').splitlines(True)[-50:]),end='')
    except OSError: pass
  return 0
 if a.cmd=='health':
  d=snapshot(); ok=True; url=os.environ.get('BOTNICK_TGDL_HEALTH_URL','http://127.0.0.1:'+os.environ.get('BOTNICK_TGDL_PORT','37591')+'/health')
  try:
   with urllib.request.urlopen(url,timeout=.8) as r: ok=200<=r.status<300
  except Exception as e: print('tgdl-server health failed:',e); ok=False
  if not d['children']['linkbot'].get('running'): print('linkbot is not running'); ok=False
  print('healthy' if ok else 'unhealthy'); return 0 if ok else 1
 if a.cmd=='migrate': print('Dry run: launchctl bootout gui/$(id -u) ~/Library/LaunchAgents/com.arms.botnick.tgdl-server.plist'); print('Dry run: launchctl bootout gui/$(id -u) ~/Library/LaunchAgents/com.arms.botnick.linkbot.plist'); print('Then run tools/botnickctl.py start. Keep the plist files for rollback.'); return 0
 return 2
if __name__=='__main__': sys.exit(main())
