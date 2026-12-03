#!/usr/bin/env python3
"""Collect service custody and produce read-only recovery candidates."""
from concurrent.futures import ThreadPoolExecutor
import json
import subprocess
from assistx.heavy_agent_service_recovery import Runtime,plan
from heavy_agent_node_guard import HOSTS

PROBE=r"""python3 - <<'REMOTE'
import json,os,pathlib,subprocess,urllib.request
class NoRedirect(urllib.request.HTTPRedirectHandler):
 def redirect_request(self,*args,**kwargs):return None
op=urllib.request.build_opener(urllib.request.ProxyHandler({}),NoRedirect())
available=int(next(l.split()[1] for l in open('/proc/meminfo') if l.startswith('MemAvailable:')))*1024
boot=pathlib.Path('/proc/sys/kernel/random/boot_id').read_text().strip()
pids=subprocess.check_output(['pgrep','-x','llama-server'],text=True).split()
rows=[]
for s in pids:
 p=pathlib.Path('/proc')/s
 def ticks():return int((p/'stat').read_text().rsplit(')',1)[1].split()[19])
 start=ticks()
 args=(p/'cmdline').read_bytes().split(b'\0')
 ports=[int(args[i+1]) for i,a in enumerate(args[:-1]) if a==b'--port']
 if len(ports)!=1:raise ValueError('port identity unavailable')
 port=ports[0]
 cg=(p/'cgroup').read_text().strip().split('::',1)[1]
 group=pathlib.Path('/sys/fs/cgroup')/cg.lstrip('/')
 status=dict(l.split(':',1) for l in (p/'status').read_text().splitlines() if ':' in l)
 swap=int(status['VmSwap'].split()[0])*1024
 leaf=group.name
 main=None
 if leaf.endswith('.service'):
  r=subprocess.run(['systemctl','--user','show',leaf,'--property=MainPID','--value'],capture_output=True,text=True,timeout=3)
  if r.returncode==0 and r.stdout.strip().isdigit():main=int(r.stdout.strip())
 members=sorted(map(int,(group/'cgroup.procs').read_text().split()))
 def get(path):
  url=f'http://127.0.0.1:{port}'+path
  with op.open(url,timeout=2) as response:
   if response.getcode()!=200 or response.geturl()!=url:raise ValueError()
   raw=response.read(262145)
  if len(raw)>262144:raise ValueError()
  return json.loads(raw)
 alias='unverified';idle=None
 try:
  models=get('/v1/models')['data']
  if len(models)!=1:raise ValueError()
  alias=models[0]['id']
  if not isinstance(alias,str) or not 1<=len(alias)<=2048 or any(ord(c)<32 for c in alias):raise ValueError()
  if alias.startswith('/'):alias=alias.rsplit('/',1)[-1]
  slots=get('/slots')
  if (not isinstance(slots,list) or not 1<=len(slots)<=64
      or any(type(v['id']) is not int or type(v['is_processing']) is not bool for v in slots)
      or sorted(v['id'] for v in slots)!=list(range(len(slots)))):raise ValueError()
  idle=all(v['is_processing'] is False for v in slots)
 except Exception:pass
 row=dict(pid=int(s),start_ticks=start,port=port,alias=alias,cgroup=cg,
          swap_bytes=swap,group_swap_bytes=int((group/'memory.swap.current').read_text()),
          group_memory_bytes=int((group/'memory.current').read_text()),
          group_swap_max=(group/'memory.swap.max').read_text().strip(),
          main_pid=main,group_members=members,idle=idle)
 if ticks()!=start or (p/'cgroup').read_text().strip().split('::',1)[1]!=cg:raise ValueError('identity drift')
 rows.append(row)
if pathlib.Path('/proc/sys/kernel/random/boot_id').read_text().strip()!=boot:raise ValueError('boot drift')
if sorted(subprocess.check_output(['pgrep','-x','llama-server'],text=True).split())!=sorted(pids):raise ValueError('process set drift')
print(json.dumps({'available_bytes':available,'runtimes':rows}))
REMOTE"""
def collect(item):
    node,host=item
    try:
        raw=subprocess.check_output(["ssh","-o","BatchMode=yes","-o","ConnectTimeout=3",
           "-o","StrictHostKeyChecking=yes",host,PROBE],timeout=25,stderr=subprocess.DEVNULL)
        if len(raw)>65536:raise ValueError()
        d=json.loads(raw)
        rows=[Runtime(**{**r,"group_members":tuple(r["group_members"])}) for r in d["runtimes"]]
        return plan(node,d["available_bytes"],rows)
    except Exception:
        return {"node":node,"status":"hold","reason":"service_telemetry_unavailable",
                "mutation_authorized":False,"admission_granted":False}
if __name__=="__main__":
    with ThreadPoolExecutor(max_workers=5) as pool:rows=list(pool.map(collect,HOSTS.items()))
    print(json.dumps({"schema":"heavy-service-recovery-plan.v1","nodes":rows,
                      "mutation_authorized":False,"admission_granted":False},indent=2))
