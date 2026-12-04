#!/usr/bin/env python3
"""Read-only exact-config capsule for Lenovo's dedicated CPU service."""
import json
from dataclasses import asdict
import subprocess
import time
from assistx.heavy_agent_maintenance import Snapshot,prepare

HOST="scott-Lenovo-ideapad-330S-15IKB"
PROBE=r"""python3 - <<'REMOTE'
import hashlib,json,pathlib,subprocess,time,urllib.request,os,stat
unit='fleet-cpu.service'
def props():
 raw=subprocess.check_output(['systemctl','--user','show',unit,'-p','MainPID','-p','InvocationID','-p','FragmentPath','-p','DropInPaths','-p','NeedDaemonReload','-p','ControlGroup','-p','ActiveState'],text=True,timeout=4)
 return dict(line.split('=',1) for line in raw.splitlines() if '=' in line)
def digest_file(path):
 p=pathlib.Path(path)
 fd=os.open(p,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
 with os.fdopen(fd,'rb') as f:
  a=os.fstat(f.fileno())
  if not stat.S_ISREG(a.st_mode) or a.st_uid!=os.geteuid() or not 0<a.st_size<=65536:raise ValueError()
  b=f.read(65537);c=os.fstat(f.fileno())
  if len(b)!=a.st_size or (a.st_mtime_ns,a.st_ctime_ns,a.st_size)!=(c.st_mtime_ns,c.st_ctime_ns,c.st_size):raise ValueError()
 return hashlib.sha256(b).hexdigest(),bool(a.st_mode&0o022)
a=props()
if a['ActiveState']!='active' or a['NeedDaemonReload']!='no':raise ValueError()
pid=int(a['MainPID']);p=pathlib.Path('/proc')/str(pid)
def ticks():return int((p/'stat').read_text().rsplit(')',1)[1].split()[19])
start=ticks()
group=pathlib.Path('/sys/fs/cgroup')/a['ControlGroup'].lstrip('/')
if (p/'cgroup').read_text().strip()!='0::'+a['ControlGroup']:raise ValueError()
boot=pathlib.Path('/proc/sys/kernel/random/boot_id').read_text().strip()
fragment,writable=digest_file(a['FragmentPath'])
dropin_files=sorted((pathlib.Path(path).name,digest_file(path)) for path in a['DropInPaths'].split())
dropins=[(name,identity[0]) for name,identity in dropin_files]
writable=writable or any(identity[1] for _,identity in dropin_files)
class NR(urllib.request.HTTPRedirectHandler):
 def redirect_request(self,*a,**k):return None
op=urllib.request.build_opener(urllib.request.ProxyHandler({}),NR())
def get(path):
 url='http://127.0.0.1:1234'+path
 with op.open(url,timeout=3) as r:
  if r.getcode()!=200 or r.geturl()!=url:raise ValueError()
  raw=r.read(262145)
 if len(raw)>262144:raise ValueError()
 return json.loads(raw)
if [x['id'] for x in get('/v1/models')['data']]!=['lenovo-lfm-cpu']:raise ValueError()
slots=get('/slots')
if not isinstance(slots,list) or not slots or any(type(s['is_processing']) is not bool for s in slots):raise ValueError()
out=dict(node='lenovo',boot=boot,unit=unit,invocation=a['InvocationID'],pid=pid,start_ticks=start,
 fragment_sha256=fragment,dropins=dropins,swap_max=(group/'memory.swap.max').read_text().strip(),
 group_swap_bytes=int((group/'memory.swap.current').read_text()),
 process_swap_bytes=int(next(l.split()[1] for l in (p/'status').read_text().splitlines() if l.startswith('VmSwap:')))*1024,
 available_bytes=int(next(l.split()[1] for l in open('/proc/meminfo') if l.startswith('MemAvailable:')))*1024,
 group_members=sorted(map(int,(group/'cgroup.procs').read_text().split())),
 idle=all(s['is_processing'] is False for s in slots),need_reload=False,observed_at_ms=int(time.time()*1000),config_group_or_world_writable=writable)
if props()!=a or ticks()!=start or digest_file(a['FragmentPath'])[0]!=fragment or sorted((pathlib.Path(path).name,digest_file(path)) for path in a['DropInPaths'].split())!=dropin_files:raise ValueError()
print(json.dumps(out))
REMOTE"""
def main():
    began=time.monotonic()
    raw=subprocess.check_output(["ssh","-o","BatchMode=yes","-o","ConnectTimeout=3","-o","StrictHostKeyChecking=yes",HOST,PROBE],timeout=15,stderr=subprocess.DEVNULL)
    if time.monotonic()-began>15 or len(raw)>65536:raise ValueError("observation bound")
    d=json.loads(raw);d["dropins"]=tuple(tuple(p) for p in d["dropins"]);d["group_members"]=tuple(d["group_members"])
    snapshot=Snapshot(**d)
    print(json.dumps({"snapshot":asdict(snapshot),"capsule":prepare(snapshot)},indent=2))
if __name__=="__main__":
    try:main()
    except Exception:
        print(json.dumps({"status":"hold","reason":"service_snapshot_unavailable","mutation_authorized":False}))
        raise SystemExit(2)
