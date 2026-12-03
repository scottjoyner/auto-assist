#!/usr/bin/env python3
"""Bounded on-node systemd trial. Never starts or stops a production unit.

The fixture allocates 32 MiB, holds it resident and is restarted once in a
transient private unit. This proves policy plumbing, not model reload fit.
"""
import argparse
import json
import subprocess
import sys

HOST="scott-Lenovo-ideapad-330S-15IKB"
PROBE=r"""python3 - <<'REMOTE'
import json,os,pathlib,subprocess,time,uuid
unit='assistx-noswap-trial-'+uuid.uuid4().hex+'.service'
def ctl(*a):
 return subprocess.check_output(['systemctl','--user',*a],timeout=5,text=True,stderr=subprocess.DEVNULL)
def props(name):
 return dict(l.split('=',1) for l in ctl('show',name,'-p','MainPID','-p','InvocationID','-p','ControlGroup','-p','ActiveState').splitlines() if '=' in l)
def available():
 return int(next(l.split()[1] for l in open('/proc/meminfo') if l.startswith('MemAvailable:')))*1024
def observe():
 deadline=time.monotonic()+8
 while time.monotonic()<deadline:
  a=props(unit)
  if a['ActiveState']=='active' and int(a['MainPID'])>0:
   p=pathlib.Path('/proc')/a['MainPID']
   group=pathlib.Path('/sys/fs/cgroup')/a['ControlGroup'].lstrip('/')
   try:
    members=sorted(map(int,(group/'cgroup.procs').read_text().split()))
    s=dict(l.split(':',1) for l in (p/'status').read_text().splitlines() if ':' in l)
    current=int((group/'memory.current').read_text())
    if current<32*2**20:
     time.sleep(.2);continue
    row=dict(pid=int(a['MainPID']),invocation=a['InvocationID'],members=members,
      swap_max=(group/'memory.swap.max').read_text().strip(),
      swap_bytes=int((group/'memory.swap.current').read_text()),
      process_swap_kib=int(s['VmSwap'].split()[0]),memory_current=current,
      memory_max=(group/'memory.max').read_text().strip(),
      available_bytes=available())
    if props(unit)!=a:raise ValueError('identity drift')
    if (row['members']!=[row['pid']] or row['swap_max']!='0' or row['swap_bytes'] or row['process_swap_kib']
        or row['memory_max']!=str(128*2**20) or row['available_bytes']<2*2**30):
     raise ValueError('resource policy failure')
    return row
   except FileNotFoundError:pass
  time.sleep(.2)
 raise TimeoutError('trial readiness')
prod=props('fleet-cpu.service')
if available()<4*2**30 or prod['ActiveState']!='active':raise ValueError('trial preflight')
started=False
report={}
try:
 started=True
 subprocess.run(['systemd-run','--user','--quiet','--collect','--unit='+unit,
  '--property=MemoryAccounting=yes','--property=MemorySwapMax=0',
  '--property=MemoryMax=128M','--property=CPUQuota=50%',
  '--property=RuntimeMaxSec=30','--property=TimeoutStopSec=3',
  '--property=Restart=no','/usr/bin/python3','-c',
  'import time; a=bytearray(32*1024*1024); a[::4096]=bytes([1])*8192; time.sleep(25)'],
  timeout=8,check=True,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
 a=observe()
 ctl('restart',unit)
 b=observe()
 if a['invocation']==b['invocation'] or a['pid']==b['pid']:raise ValueError('restart identity')
 report={'status':'pass','before':a,'after':b}
except Exception:
 report={'status':'hold','reason':'isolated_trial_unresolved'}
finally:
 if started:
  try:ctl('stop',unit)
  except Exception:pass
 try:
  final=props(unit)
  report['fixture_stopped']=final.get('ActiveState') in ('inactive','failed') and final.get('MainPID')=='0'
 except Exception:report['fixture_stopped']=False
 report['production_identity_unchanged']=props('fleet-cpu.service')==prod
 report['model_reload_verified']=False
 report['admission_granted']=False
 if not report['fixture_stopped'] or not report['production_identity_unchanged']:report['status']='hold'
 print(json.dumps(report))
REMOTE"""
def verified(result):
    if (not isinstance(result,dict) or result.get("status")!="pass"
        or result.get("fixture_stopped") is not True
        or result.get("production_identity_unchanged") is not True
        or result.get("model_reload_verified") is not False
        or result.get("admission_granted") is not False):
        return False
    try:
        a,b=result["before"],result["after"]
        for row in (a,b):
            if (type(row["pid"]) is not int or row["pid"]<1
                or not isinstance(row["invocation"],str) or len(row["invocation"])!=32
                or row["members"]!=[row["pid"]] or row["swap_max"]!="0"
                or type(row["swap_bytes"]) is not int or row["swap_bytes"]!=0
                or type(row["process_swap_kib"]) is not int or row["process_swap_kib"]!=0
                or row["memory_max"]!=str(128*2**20)
                or type(row["memory_current"]) is not int
                or not 32*2**20<=row["memory_current"]<=128*2**20
                or type(row["available_bytes"]) is not int or row["available_bytes"]<2*2**30):
                return False
        return a["pid"]!=b["pid"] and a["invocation"]!=b["invocation"]
    except (TypeError,KeyError):return False

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--execute",action="store_true",help="start and restart the isolated bounded fixture")
    if not parser.parse_args().execute:
        print(json.dumps({"status":"hold","reason":"trial_not_requested","admission_granted":False}))
        return 2
    try:
        raw=subprocess.check_output(["ssh","-o","BatchMode=yes","-o","ConnectTimeout=3",
             "-o","StrictHostKeyChecking=yes",HOST,PROBE],timeout=45,stderr=subprocess.DEVNULL)
        if len(raw)>65536:raise ValueError()
        result=json.loads(raw)
        if not verified(result):
            result={"status":"hold","reason":"trial_acceptance_unverified","admission_granted":False}
    except Exception:
        result={"status":"hold","reason":"trial_transport_unresolved","admission_granted":False}
    print(json.dumps(result,indent=2))
    return 0 if result["status"]=="pass" else 2
if __name__=="__main__":sys.exit(main())
