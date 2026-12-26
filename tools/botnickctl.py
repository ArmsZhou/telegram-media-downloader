#!/usr/bin/env python3
"""Botnick supervisor for tgdl-server and linkbot (Python 3.9+, stdlib only)."""
import argparse,json,os,signal,subprocess,sys,time,urllib.request,shlex,threading,fcntl
from pathlib import Path
NAME='botnick'; CHILD_NAMES=('tgdl-server','linkbot'); DEFAULT_ROOT=Path.home()/'Library'/'Application Support'/'BotnickTGDL'; LOG_LIMIT=int(os.environ.get('BOTNICK_LOG_LIMIT','5242880'))
def root(): return Path(os.environ.get('BOTNICK_DATA_DIR',str(DEFAULT_ROOT))).expanduser()
def paths():
 r=root(); return {'root':r,'logs':r/'logs','state':r/'state.json','supervisor_pid':r/'supervisor.pid','lock':r/'supervisor.lock','start_lock':r/'start.lock','pids':{n:r/(n+'.pid') for n in CHILD_NAMES},'supervisor_log':r/'logs'/'supervisor.log','logs_by':{n:r/'logs'/(n+'.log') for n in CHILD_NAMES}}
def now(): return time.time()
def atomic_json(path,obj):
 path.parent.mkdir(parents=True,exist_ok=True); t=path.with_suffix(path.suffix+'.tmp'); t.write_text(json.dumps(obj,indent=2,sort_keys=True)); t.replace(path)
def read_state(p):
 try:return json.loads(p['state'].read_text())
 except Exception:return {'started_at':None,'supervisor':{},'children':{n:{'name':n,'restarts':0,'recent_exits':[]} for n in CHILD_NAMES}}
def rotate(path):
 try:
  if path.stat().st_size>LOG_LIMIT:
   old=path.with_suffix(path.suffix+'.1');
   if old.exists(): old.unlink()
   path.rename(old)
 except OSError: pass
def log(path,msg):
 path.parent.mkdir(parents=True,exist_ok=True)
 with path.open('a') as f:f.write(time.strftime('%Y-%m-%dT%H:%M:%S%z')+' '+msg+'\n')
 rotate(path)
def pid_alive(pid):
 try: os.kill(int(pid),0); return bool(pid)
 except (OSError,ValueError,TypeError): return False
def commands():
 tg=os.environ.get('BOTNICK_TGDL_CMD'); tc=shlex.split(tg) if tg else [str(Path.home()/'Library'/'Application Support'/'BotnickTGDL'/'tgdl-server')]
 lb=os.environ.get('BOTNICK_LINKBOT_CMD')
 if lb: lc=shlex.split(lb)
 else:
  script=Path(__file__).resolve().parent/'link_bot.py'; env=Path(__file__).resolve().parent/'.linkbot.env'; lc=['/bin/zsh','-lc',f'set -a; source {shlex.quote(str(env))}; set +a; exec {shlex.quote(sys.executable)} {shlex.quote(str(script))}'] if env.exists() else [sys.executable,str(script)]
 return {'tgdl-server':tc,'linkbot':lc}
def child_env():
 e=os.environ.copy(); e.setdefault('TGDL_DATA_DIR',str(root()/'data')); e.setdefault('TGDL_BIND_HOST','127.0.0.1'); e.setdefault('PORT',os.environ.get('BOTNICK_TGDL_PORT','37591')); return e
class ChildLog:
 def __init__(self,path,stream): self.path=path; self.stream=stream; self.stop=False; self.thread=threading.Thread(target=self.run,daemon=True)
 def start(self): self.thread.start()
 def run(self):
  self.path.parent.mkdir(parents=True,exist_ok=True)
  while not self.stop:
   line=self.stream.readline()
   if not line: break
   try:
    with self.path.open('a') as f:f.write(line.decode(errors='replace') if isinstance(line,bytes) else line)
    rotate(self.path)
   except OSError: pass
  try:self.stream.close()
  except OSError:pass
 def close(self): self.stop=True; self.thread.join(timeout=2)
class Supervisor:
 def __init__(self,foreground=False): self.p=paths(); self.foreground=foreground; self.stop_requested=False; self.procs={}; self.backoffs={n:0 for n in CHILD_NAMES}; self.restart_at={}
 def handle(self,sig,frame): self.stop_requested=True
 def spawn(self,n,s):
  cmd=commands()[n]; lf=self.p['logs_by'][n]
  try: proc=subprocess.Popen(cmd,cwd=str(root() if n=='tgdl-server' else Path(__file__).resolve().parents[1]),env=child_env(),stdout=subprocess.PIPE,stderr=subprocess.STDOUT,start_new_session=True)
  except (OSError,ValueError) as e:
   c=s['children'].setdefault(n,{'name':n,'restarts':0,'recent_exits':[]}); c.update({'running':False,'last_failure':{'time':now(),'error':repr(e)},'expected':False}); atomic_json(self.p['state'],s); log(self.p['supervisor_log'],f'{n} spawn failed: {e}'); self.restart_at[n]=now()+self.delay(c.get('restarts',0)); return False
  self.procs[n]=(proc,ChildLog(lf,proc.stdout)); self.procs[n][1].start(); c=s['children'].setdefault(n,{'name':n,'restarts':0,'recent_exits':[]}); c.update({'name':n,'pid':proc.pid,'started_at':now(),'running':True,'log_path':str(lf),'last_failure':None}); atomic_json(self.p['pids'][n],{'pid':proc.pid,'started_at':now()}); log(self.p['supervisor_log'],f'started {n} pid={proc.pid}'); return True
 def delay(self,count):
  vals=[float(x) for x in os.environ.get('BOTNICK_BACKOFF','1,2,5,10,20,40,60').split(',')]; return vals[min(count,len(vals)-1)]
 def run(self):
  p=self.p; p['root'].mkdir(parents=True,exist_ok=True); p['logs'].mkdir(exist_ok=True); s=read_state(p); cleanup_stale_children(p,s); s.update({'started_at':now(),'supervisor':{'pid':os.getpid(),'running':True,'started_at':now()}}); atomic_json(p['supervisor_pid'],{'pid':os.getpid(),'started_at':now()}); atomic_json(p['state'],s)
  for sig in (signal.SIGTERM,signal.SIGINT,signal.SIGHUP): signal.signal(sig,self.handle)
  for n in CHILD_NAMES:self.spawn(n,s)
  atomic_json(p['state'],s)
  while not self.stop_requested:
   for n in CHILD_NAMES:
    if n in self.procs:
     proc,writer=self.procs[n]; rc=proc.poll()
     if rc is not None:
      writer.close(); c=s['children'][n]; runtime=max(0,now()-c.get('started_at',now())); ex={'time':now(),'returncode':rc,'signal':-rc if rc<0 else None,'runtime':runtime,'expected':False}; c.update({'running':False,'pid':None,'last_exit':ex}); c.setdefault('recent_exits',[]).append(ex); c['recent_exits']=c['recent_exits'][-10:]; c['restarts']=c.get('restarts',0)+1; stable=float(os.environ.get('BOTNICK_STABLE_SECONDS','60')); c['consecutive_failures']=0 if runtime>=stable else c.get('consecutive_failures',0)+1; self.procs.pop(n); p['pids'][n].unlink(missing_ok=True); delay=self.delay(max(0,c['consecutive_failures']-1)); c['backoff_seconds']=delay; self.restart_at[n]=now()+delay; atomic_json(p['state'],s); log(p['supervisor_log'],f'{n} exited rc={rc}, restarting in {delay}s')
    for n in CHILD_NAMES:
     if n not in self.procs and not self.stop_requested and now()>=self.restart_at.get(n,0): self.spawn(n,s); self.restart_at.pop(n,None); atomic_json(p['state'],s)
    time.sleep(.1)
  for n,(proc,w) in list(self.procs.items()):
   c=s['children'][n]; c['expected']=True; c['stopped_at']=now()
   if proc.poll() is None:
    try: proc.terminate()
    except OSError: pass
  deadline=now()+float(os.environ.get('BOTNICK_STOP_TIMEOUT','10'))
  while any(x[0].poll() is None for x in self.procs.values()) and now()<deadline: time.sleep(.1)
  for n,(proc,w) in self.procs.items():
   if proc.poll() is None:
    try: proc.kill()
    except OSError: pass
   rc=proc.poll(); sig=-rc if rc is not None and rc<0 else None
   w.close(); p['pids'][n].unlink(missing_ok=True); c=s['children'][n]; c.update({'running':False,'pid':None,'stopped_at':c.get('stopped_at',now()),'last_exit':{'time':now(),'returncode':rc,'signal':sig,'runtime':max(0,now()-c.get('started_at',now())),'expected':True}})
   atomic_json(p['state'],s)
  s['supervisor'].update({'running':False,'stopped_at':now()}); atomic_json(p['state'],s); p['supervisor_pid'].unlink(missing_ok=True); log(p['supervisor_log'],'stopped'); return 0
def snapshot():
 p=paths(); s=read_state(p); sp=s.get('supervisor',{}); sp['running']=bool(sp.get('pid') and pid_alive(sp.get('pid'))); out={'supervisor':sp,'children':{}}
 for n in CHILD_NAMES:
  c=s['children'].get(n,{'name':n}); c['running']=bool(c.get('pid') and pid_alive(c.get('pid'))); c['uptime']=now()-c['started_at'] if c['running'] and c.get('started_at') else None; out['children'][n]=c
 return out
def acquire_lock(p):
 p['root'].mkdir(parents=True,exist_ok=True); f=p['lock'].open('a')
 try: fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB); return f
 except OSError: f.close(); return None
def cmdline(pid):
 try: return subprocess.check_output(['ps','-p',str(int(pid)),'-o','command='],text=True,stderr=subprocess.DEVNULL,timeout=2).strip()
 except Exception: return ''
def cleanup_stale_children(p,s):
 for n in CHILD_NAMES:
  c=s.get('children',{}).get(n,{}); pids=set()
  if c.get('pid'): pids.add(c['pid'])
  if p['pids'][n].exists():
   try:
    v=json.loads(p['pids'][n].read_text()).get('pid')
    if v: pids.add(v)
   except Exception: pass
  marker='link_bot.py' if n=='linkbot' else 'tgdl-server'
  for pid in pids:
   if not pid_alive(pid) or marker not in cmdline(pid): continue
   try: os.kill(int(pid),signal.SIGTERM)
   except OSError: pass
   deadline=now()+3
   while pid_alive(pid) and now()<deadline: time.sleep(.05)
   if pid_alive(pid):
    try: os.kill(int(pid),signal.SIGKILL)
    except OSError: pass
   log(p['supervisor_log'],f'cleaned stale {n} pid={pid}')
   c.update({'running':False,'pid':None,'expected':True,'stopped_at':now()})
   p['pids'][n].unlink(missing_ok=True)
def main(argv=None):
 ap=argparse.ArgumentParser(); sub=ap.add_subparsers(dest='cmd',required=True); st=sub.add_parser('start'); st.add_argument('--foreground',action='store_true'); sub.add_parser('stop'); sub.add_parser('restart'); q=sub.add_parser('status'); q.add_argument('--json',action='store_true'); sub.add_parser('health'); sub.add_parser('logs'); mg=sub.add_parser('migrate'); mg.add_argument('--dry-run',action='store_true'); a=ap.parse_args(argv); p=paths()
 if a.cmd=='start':
  lock=acquire_lock(p if os.environ.get('BOTNICK_DETACHED_CHILD') else {'root':p['root'],'lock':p['start_lock']})
  if not lock: print('already running or start in progress',file=sys.stderr); return 1
  old=read_state(p).get('supervisor',{}).get('pid')
  if old and pid_alive(old): print(f'already running (pid {old})',file=sys.stderr); lock.close(); return 1
  if a.foreground:
   lock.close(); lock=acquire_lock(p)
   if not lock: print('already running or start in progress',file=sys.stderr); return 1
   try:return Supervisor(True).run()
   finally: lock.close()
  ce=os.environ.copy(); ce['BOTNICK_DETACHED_CHILD']='1'; proc=subprocess.Popen([sys.executable,str(Path(__file__).resolve()),'start','--foreground'],env=ce,start_new_session=True,stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL); deadline=now()+float(os.environ.get('BOTNICK_START_TIMEOUT','3'))
  while now()<deadline:
   if proc.poll() is not None: print(f'start failed, see {p["supervisor_log"]}',file=sys.stderr); lock.close(); return 1
   if pid_alive(read_state(p).get('supervisor',{}).get('pid')): print('started'); lock.close(); return 0
   time.sleep(.05)
  print(f'start timed out, see {p["supervisor_log"]}',file=sys.stderr); lock.close(); return 1
 if a.cmd=='stop':
  d=snapshot(); pid=d['supervisor'].get('pid')
  if pid and pid_alive(pid):
   os.kill(pid,signal.SIGTERM); deadline=now()+15
   while pid_alive(pid) and now()<deadline:time.sleep(.1)
   if pid_alive(pid):
    try:os.kill(pid,signal.SIGKILL)
    except OSError:pass
  # supervisor may have been killed, use state and pid files as fallback
  for n in CHILD_NAMES:
   cp=read_state(p).get('children',{}).get(n,{}).get('pid')
   if not cp and p['pids'][n].exists():
    try:cp=json.loads(p['pids'][n].read_text()).get('pid')
    except Exception:cp=None
   exit_sig=None
   if cp and pid_alive(cp):
    try:os.kill(cp,signal.SIGTERM); exit_sig=signal.SIGTERM
    except OSError:pass
    end=now()+3
    while pid_alive(cp) and now()<end:time.sleep(.05)
    if pid_alive(cp):
     try:os.kill(cp,signal.SIGKILL); exit_sig=signal.SIGKILL
     except OSError:pass
   c=read_state(p).get('children',{}).get(n,{})
   c.update({'running':False,'pid':None,'expected':True,'stopped_at':now(),'last_exit':{'time':now(),'returncode':(-exit_sig if exit_sig else None),'signal':(exit_sig if exit_sig else None),'expected':True}})
   st=read_state(p); st.setdefault('children',{})[n]=c; st.setdefault('supervisor',{}).update({'running':False,'stopped_at':now()}); atomic_json(p['state'],st)
   p['pids'][n].unlink(missing_ok=True)
  p['supervisor_pid'].unlink(missing_ok=True); print('stopped' if pid else 'not running'); return 0
 if a.cmd=='restart': main(['stop']); return main(['start'])
 if a.cmd=='status':
  d=snapshot(); print(json.dumps(d,indent=2,sort_keys=True) if a.json else 'supervisor: '+('running' if d['supervisor'].get('running') else 'stopped')); return 0
 if a.cmd=='logs':
  for fp in [p['supervisor_log'],*p['logs_by'].values()]: print(f'== {fp} =='); print(''.join(fp.read_text(errors='replace').splitlines(True)[-50:]),end='') if fp.exists() else None
  return 0
 if a.cmd=='health':
  d=snapshot(); supervisor_ok=bool(d['supervisor'].get('running')); tgdl_ok=False; linkbot_ok=bool(d['children']['linkbot'].get('running')); url=os.environ.get('BOTNICK_TGDL_HEALTH_URL','http://127.0.0.1:'+os.environ.get('BOTNICK_TGDL_PORT','37591')+'/health')
  print('supervisor: '+('ok' if supervisor_ok else 'not running'))
  try:
   with urllib.request.urlopen(url,timeout=.8) as r: tgdl_ok=200<=r.status<300
   print('tgdl-server: '+('ok' if tgdl_ok else 'HTTP failure'))
  except Exception as e: print('tgdl-server: failed '+str(e))
  print('linkbot: '+('ok' if linkbot_ok else 'not running'))
  ok=supervisor_ok and tgdl_ok and linkbot_ok
  print('healthy' if ok else 'unhealthy'); return 0 if ok else 1
 if a.cmd=='migrate':
  base=Path(os.environ.get('BOTNICK_LAUNCHD_DIR',str(Path.home()/'Library/LaunchAgents'))).expanduser(); jobs=[base/'com.arms.botnick.tgdl-server.plist',base/'com.arms.botnick.linkbot.plist'];
  for j in jobs: print(f"launchctl bootout gui/$(id -u) {j} {'(missing)' if not j.exists() else ''}".rstrip())
  print('Dry run only. Roll back with launchctl bootstrap gui/$(id -u) <plist> for each existing file.'); return 0 if all(j.exists() for j in jobs) else 1
 return 2
if __name__=='__main__':sys.exit(main())
