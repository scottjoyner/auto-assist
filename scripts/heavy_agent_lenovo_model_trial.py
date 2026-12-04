#!/usr/bin/env python3
"""Explicit isolated CPU model load trial on Lenovo. Never restarts production.

Uses the existing model file read-only, a loopback-only temporary endpoint,
one slot, 2048 or 8192 context, bounded memory/CPU and a systemd lifetime limit.
No production grant, model configuration change, or fleet dispatch.
"""
import argparse
import json
import inspect
import math
import re
import subprocess
import sys

HOST="scott-Lenovo-ideapad-330S-15IKB"
def grade_long(r,expected,counted,*,mode="baseline",source=None):
    """Keep terminal/usage evidence even if content cannot be parsed."""
    result={"functional_pass":False,"reason":"native_terminal_unverified","usage":None}
    if not isinstance(r,dict):return result
    n,out=r.get("tokens_evaluated"),r.get("tokens_predicted")
    if type(n) is int and 0<=n<=8192 and type(out) is int and 0<=out<=128:
        result["usage"]={"prompt_tokens":n,"completion_tokens":out}
    stop=r.get("stop_type")
    result["terminal"]={"stop":r.get("stop") is True,
        "stop_type":stop if isinstance(stop,str) and stop in ("eos","word","limit") else "unknown",
        "truncated":r.get("truncated") is True}
    if (r.get("model")!="assistx-isolated-cpu" or type(r.get("id_slot")) is not int
        or r["id_slot"]!=0 or r.get("stop") is not True or r.get("truncated") is not False
        or type(n) is not int or n!=counted or type(out) is not int or not 0<out<=128):
        return result
    if stop!="eos":
        result["reason"]="output_budget_exhausted" if stop=="limit" else "unexpected_stop"
        return result
    def unique(pairs):
        d={}
        for k,v in pairs:
            if k in d:raise ValueError("duplicate key")
            d[k]=v
        return d
    try:
        content=r["content"]
        if not isinstance(content,str) or len(content.encode())>65536:raise ValueError()
        actual=json.loads(content,object_pairs_hook=unique,
            parse_constant=lambda _:(_ for _ in ()).throw(ValueError()))
        if mode=="ids":
            if (not isinstance(actual,dict) or set(actual)!={"ids"}
                or not isinstance(actual["ids"],list) or len(actual["ids"])>240
                or any(type(x) is not int or not 0<=x<240 for x in actual["ids"])
                or actual["ids"]!=sorted(set(actual["ids"]))):
                raise ValueError()
            # Resolve values from the supplied source, never from the model or
            # the expected answer. Independently check completeness as well.
            rows={}
            for line in source.splitlines()[1:]:
                i,batch,units=line.split()
                i=int(i);units=int(units)
                if i in rows or batch not in ("T","O") or not 0<=units<=999:
                    raise ValueError()
                rows[i]=(batch,units)
            if set(rows)!=set(range(240)):raise ValueError()
            wanted={i for i,(batch,_) in rows.items() if batch=="T"}
            selected=set(actual["ids"])
            result["selection"]={"selected":len(selected),"missing":len(wanted-selected),
                                 "unexpected":len(selected-wanted)}
            actual={"records":[{"id":i,"units":rows[i][1]} for i in actual["ids"]]}
            if selected!=wanted:
                result["reason"]="incorrect_selection"
                return result
        if (not isinstance(actual,dict) or set(actual)!={"records"}
            or not isinstance(actual["records"],list)
            or any(not isinstance(x,dict) or set(x)!={"id","units"}
                or type(x["id"]) is not int or type(x["units"]) is not int for x in actual["records"])):
            raise ValueError()
    except (KeyError,ValueError,TypeError,UnicodeError):
        result["reason"]="invalid_structured_output";return result
    result["functional_pass"]=actual==expected
    result["reason"]="correct" if result["functional_pass"] else "incorrect_evidence"
    return result

def evidence_case(mode):
    """Same 240 source records and answer, with no target prefiltering."""
    if mode not in ("baseline","compact","ids"):
        raise ValueError("unknown evidence format")
    positions=(0,119,239)
    chosen=dict(zip(positions,(113,229,347)))
    expected={"records":[{"id":j,"units":chosen[j]} for j in positions]}
    if mode=="ids":
        prompt=("Columns: id batch units. T=target, O=other. Select every T row. "
                'Return only JSON {"ids":[integer,...]} with IDs in ascending order. '
                "Do not include units or explanations.\n"
                +"\n".join(f"{j} {'T' if j in chosen else 'O'} {chosen.get(j,(j*17+31)%997)}" for j in range(240)))
    elif mode=="compact":
        prompt=("Columns: id batch units. T=target, O=other. Extract all T rows as "
                '{"records":[{"id":integer,"units":integer},...]}, ascending id. Only JSON.\n'
                +"\n".join(f"{j} {'T' if j in chosen else 'O'} {chosen.get(j,(j*17+31)%997)}" for j in range(240)))
    else:
        prompt=("Extract only records where batch=TARGET. Return JSON object with records, each having integer id and units, ascending id order. Do not sum.\n"
                +"\n".join(f"record_id={j}; batch={'TARGET' if j in chosen else 'OTHER'}; units={chosen.get(j,(j*17+31)%997)}" for j in range(240)))
    return prompt,expected

# Grammar constrains syntax, never the target IDs or values.
EXTRACT_GRAMMAR = 'root ::= "{" ws "\\"records\\"" ws ":" ws "[" ws record (ws "," ws record)* ws "]" ws "}"\nrecord ::= "{" ws "\\"id\\"" ws ":" ws integer ws "," ws "\\"units\\"" ws ":" ws integer ws "}"\ninteger ::= "0" | [1-9] [0-9]? [0-9]?\nws ::= [ \\t\\n]*\n'

# Canonical compact syntax: no unbounded whitespace or expected IDs encoded.
IDS_GRAMMAR = 'root ::= "{" "\\"ids\\"" ":" "[" (integer ("," integer)*)? "]" "}"\ninteger ::= "0" | [1-9] [0-9]? [0-9]?\n'

PROBE=r"""python3 - <<'REMOTE'
import json,os,pathlib,subprocess,time,uuid,urllib.request,socket,hashlib
unit='assistx-model-trial-'+uuid.uuid4().hex+'.service'
produnit='fleet-cpu.service'
context=__TRIAL_CONTEXT__
mode=__TRIAL_MODE__
__GRADE_LONG__
__EVIDENCE_CASE__
grammar=__EXTRACT_GRAMMAR__
def ctl(*args):
 return subprocess.check_output(['systemctl','--user',*args],timeout=5,text=True,stderr=subprocess.DEVNULL)
def props(name):
 return dict(x.split('=',1) for x in ctl('show',name,'-p','MainPID','-p','InvocationID','-p','ControlGroup','-p','ActiveState').splitlines() if '=' in x)
def available():
 return int(next(l.split()[1] for l in open('/proc/meminfo') if l.startswith('MemAvailable:')))*1024
def paging():
 d=dict(l.split() for l in open('/proc/vmstat'))
 return int(d['pswpin']),int(d['pswpout'])
class NR(urllib.request.HTTPRedirectHandler):
 def redirect_request(self,*a,**k):return None
op=urllib.request.build_opener(urllib.request.ProxyHandler({}),NR())
def unique(pairs):
 d={}
 for k,v in pairs:
  if k in d:raise ValueError('duplicate JSON key')
  d[k]=v
 return d
def decode(raw):
 return json.loads(raw,object_pairs_hook=unique,parse_constant=lambda _:(_ for _ in ()).throw(ValueError('nonfinite JSON')))
def listener(pid,port):
 proc=pathlib.Path('/proc')/str(pid)
 rows=[]
 for family in ('tcp','tcp6'):
  for line in (proc/'net'/family).read_text().splitlines()[1:]:
   f=line.split()
   addr,num=f[1].split(':')
   if int(num,16)==port and f[3]=='0A':
    rows.append((family,addr,f[9]))
 if len(rows)!=1 or rows[0][:2]!=('tcp','0100007F'):raise ValueError('listener not exclusive loopback')
 target='socket:['+rows[0][2]+']'
 owned=False
 for fd in (proc/'fd').iterdir():
  try:
   if os.readlink(fd)==target:owned=True
  except FileNotFoundError:pass
 if not owned:raise ValueError('listener owner mismatch')
 return int(rows[0][2])
def get(port,path,body=None,timeout=2):
 url=f'http://127.0.0.1:{port}'+path
 req=urllib.request.Request(url,data=None if body is None else json.dumps(body).encode(),headers={'Content-Type':'application/json'})
 with op.open(req,timeout=timeout) as r:
  if r.geturl()!=url or r.getcode()!=200:raise ValueError()
  raw=r.read(262145)
 if len(raw)>262144:raise ValueError()
 return decode(raw)
prod=props(produnit)
report={'status':'hold','reason':'preflight','production_identity_unchanged':False,'fixture_stopped':False,'admission_granted':False,'inference_attempts':0}
started=False
try:
 if prod['ActiveState']!='active' or available()<5*2**30:raise ValueError()
 if not all(s['is_processing'] is False for s in get(1234,'/slots')):raise ValueError()
 p=pathlib.Path('/proc')/prod['MainPID']
 argv=(p/'cmdline').read_bytes().split(b'\0')
 binary=pathlib.Path(os.fsdecode(argv[0]))
 model=pathlib.Path(os.fsdecode(argv[argv.index(b'--model')+1]))
 if not binary.is_absolute() or binary.name!='llama-server' or not model.is_absolute() or model.name!='LFM2.5-1.2B-Instruct-Q8_0.gguf' or not 0<model.stat().st_size<=2*2**30:raise ValueError()
 env=dict(x.split(b'=',1) for x in (p/'environ').read_bytes().split(b'\0') if b'=' in x)
 ld=os.fsdecode(env.get(b'LD_LIBRARY_PATH',b''))
 if not ld or any(not pathlib.Path(x).is_absolute() for x in ld.split(':')):raise ValueError()
 first=paging();time.sleep(1.1)
 if paging()!=first:raise ValueError()
 with socket.socket() as s:
  s.bind(('127.0.0.1',0));port=s.getsockname()[1]
 # Only a random local port, no production service args or credentials copied.
 report['reason']='startup_unresolved'
 started=True
 began=time.monotonic()
 subprocess.run(['systemd-run','--user','--quiet','--collect','--unit='+unit,
   '--property=MemoryAccounting=yes','--property=MemorySwapMax=0',
   '--property=MemoryMax=3G','--property=CPUQuota=200%',
   '--property=RuntimeMaxSec=180','--property=TimeoutStopSec=5','--property=Restart=no',
   '--setenv=LD_LIBRARY_PATH='+ld,str(binary),'--model',str(model),
   '--host','127.0.0.1','--port',str(port),'-ngl','0','-t','2',
   '--ctx-size',str(context),'--parallel','1','--alias','assistx-isolated-cpu'],
   check=True,timeout=8,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
 def witness():
  a=props(unit)
  if a['ActiveState']!='active' or int(a['MainPID'])<1:raise ValueError()
  proc=pathlib.Path('/proc')/a['MainPID']
  group=pathlib.Path('/sys/fs/cgroup')/a['ControlGroup'].lstrip('/')
  mem=dict(l.split(':',1) for l in (proc/'status').read_text().splitlines() if ':' in l)
  row=dict(pid=int(a['MainPID']),invocation=a['InvocationID'],
   members=sorted(map(int,(group/'cgroup.procs').read_text().split())),
   swap_max=(group/'memory.swap.max').read_text().strip(),
   swap_bytes=int((group/'memory.swap.current').read_text()),
   process_swap_kib=int(mem['VmSwap'].split()[0]),
   memory_current=int((group/'memory.current').read_text()),
   memory_peak=int((group/'memory.peak').read_text()),
   memory_max=int((group/'memory.max').read_text()),
   available_bytes=available())
  if (row['members']!=[row['pid']] or row['swap_max']!='0' or row['swap_bytes'] or row['process_swap_kib']
      or row['memory_max']!=3*2**30 or row['available_bytes']<2*2**30 or paging()!=first):
   raise ValueError('resource hold')
  if props(unit)!=a or props(produnit)!=prod:raise ValueError('identity hold')
  return row
 deadline=began+45
 while time.monotonic()<deadline:
  row=witness()
  try:
   models=get(port,'/v1/models')['data']
   slots=get(port,'/slots')
   if [x['id'] for x in models]==['assistx-isolated-cpu'] and len(slots)==1 and slots[0]['n_ctx']==context and slots[0]['is_processing'] is False:
    break
  except Exception:pass
  time.sleep(.5)
 else:raise TimeoutError()
 report['load_seconds']=round(time.monotonic()-began,3)
 report['loaded']=witness()
 report['loaded']['listener_inode']=listener(report['loaded']['pid'],port)
 report['reason']='inference_unresolved'
 report['context_per_slot']=context
 if context==8192:
  prompt,expected=evidence_case(mode)
  report['evidence_mode']=mode
  report['grammar_sha256']=hashlib.sha256(grammar.encode()).hexdigest() if mode in ('compact','ids') else None
  rendered=get(port,'/apply-template',{'messages':[{'role':'user','content':prompt}],
   'chat_template_kwargs':{'enable_thinking':False},'add_generation_prompt':True})['prompt']
  tokens=get(port,'/tokenize',{'content':rendered,'add_special':True,'parse_special':True})['tokens']
  if not isinstance(tokens,list) or not (1024 if mode in ("compact","ids") else 2048)<=len(tokens)<=8192-1024-128 or any(type(t) is not int or t<0 for t in tokens):raise ValueError()
  report['counted_prompt_tokens']=len(tokens)
  report['prompt_sha256']=hashlib.sha256(prompt.encode()).hexdigest()
  pre=witness()
  if pre['pid']!=report['loaded']['pid'] or listener(pre['pid'],port)!=report['loaded']['listener_inode']:raise ValueError()
  report['inference_attempts']=1
  start=time.monotonic()
  body={'prompt':tokens,'id_slot':0,'n_predict':128,'temperature':0,'stream':False,'cache_prompt':False}
  if mode in ('compact','ids'):body['grammar']=grammar
  r=get(port,'/completion',body,timeout=100)
  grade=grade_long(r,expected,len(tokens),mode=mode,source=prompt)
  report.update(grade)
  correct=grade['functional_pass']
  usage=grade['usage']
 else:
  report['inference_attempts']=1
  start=time.monotonic()
  r=get(port,'/v1/chat/completions',{'model':'assistx-isolated-cpu','messages':[{'role':'user','content':'Return only the JSON object {"answer":42}.'}],'temperature':0,'max_tokens':64,'stream':False,'chat_template_kwargs':{'enable_thinking':False}},timeout=25)
  c=r['choices'][0];msg=c['message'];usage=r['usage']
  correct=(r['model']=='assistx-isolated-cpu' and len(r['choices'])==1 and c['finish_reason']=='stop' and not msg.get('reasoning_content') and decode(msg['content'])=={'answer':42} and type(decode(msg['content'])['answer']) is int and type(usage['prompt_tokens']) is int and 0<usage['prompt_tokens']<=1984 and type(usage['completion_tokens']) is int and 0<usage['completion_tokens']<=64)
 report['inference_seconds']=round(time.monotonic()-start,3)
 report['functional_pass']=correct
 report['usage']={k:usage[k] for k in ('prompt_tokens','completion_tokens')} if usage is not None else None
 report['after']=witness()
 report['after']['listener_inode']=listener(report['after']['pid'],port)
 if report['loaded']['listener_inode']!=report['after']['listener_inode']:raise ValueError()
 if report['loaded']['pid']!=report['after']['pid'] or report['loaded']['invocation']!=report['after']['invocation']:raise ValueError()
 if not all(s['is_processing'] is False for s in get(port,'/slots')):
  report['reason']='terminal_idle_unverified';raise ValueError()
 if not correct:raise ValueError()
 report.update(status='pass',reason='isolated_model_trial_pass')
except Exception:
 pass
finally:
 if started:
  try:ctl('stop',unit)
  except Exception:pass
  try:
   q=props(unit);report['fixture_stopped']=q.get('ActiveState') in ('inactive','failed') and q.get('MainPID')=='0'
  except Exception:pass
 else:report['fixture_stopped']=True
 try:report['production_identity_unchanged']=props(produnit)==prod
 except Exception:pass
 if not report['fixture_stopped'] or not report['production_identity_unchanged']:report['status']='hold'
 print(json.dumps(report))
REMOTE"""

def verified(r):
    if (not isinstance(r,dict) or r.get("status")!="pass"
        or r.get("functional_pass") is not True or r.get("fixture_stopped") is not True
        or r.get("production_identity_unchanged") is not True or r.get("admission_granted") is not False
        or type(r.get("inference_attempts")) is not int or r["inference_attempts"]!=1):
        return False
    try:
        a,b=r["loaded"],r["after"]
        for x in (a,b):
            if (type(x["pid"]) is not int or x["pid"]<=0 or x["members"]!=[x["pid"]]
                or not re.fullmatch(r"[0-9a-f]{32}",x["invocation"])
                or type(x["listener_inode"]) is not int or x["listener_inode"]<=0
                or x["swap_max"]!="0"
                or any(type(x[k]) is not int or x[k]!=0 for k in ("swap_bytes","process_swap_kib"))
                or type(x["memory_max"]) is not int or x["memory_max"]!=3*2**30
                or any(type(x[k]) is not int for k in ("memory_current","memory_peak","available_bytes"))
                or not 0<x["memory_current"]<=x["memory_peak"]<=x["memory_max"]
                or x["available_bytes"]<2*2**30):
                return False
        if any(a[k]!=b[k] for k in ("pid","invocation","listener_inode")):return False
        if b["memory_peak"]<a["memory_peak"]:return False
        ctx=r["context_per_slot"]
        if type(ctx) is not int or ctx not in (2048,8192):return False
        if ctx==8192 and (type(r.get("counted_prompt_tokens")) is not int
            or r.get("evidence_mode") not in ("baseline","compact","ids")
            or not (1024 if r["evidence_mode"] in ("compact","ids") else 2048)<=r["counted_prompt_tokens"]<=7040
            or (r["evidence_mode"] in ("compact","ids") and r.get("grammar_sha256")!=__import__("hashlib").sha256((IDS_GRAMMAR if r["evidence_mode"]=="ids" else EXTRACT_GRAMMAR).encode()).hexdigest())
            or (r["evidence_mode"]=="ids" and (r.get("selection")!={"selected":3,"missing":0,"unexpected":0} or r.get("prompt_sha256")!=__import__("hashlib").sha256(evidence_case("ids")[0].encode()).hexdigest()))
            or r["counted_prompt_tokens"]!=r["usage"]["prompt_tokens"]
            or not re.fullmatch(r"[0-9a-f]{64}",r["prompt_sha256"])
            or r.get("terminal")!={"stop":True,"stop_type":"eos","truncated":False}):return False
        for k,limit in (("load_seconds",55),("inference_seconds",105 if ctx==8192 else 30)):
            if type(r[k]) not in (int,float) or not math.isfinite(r[k]) or not 0<r[k]<=limit:return False
        return all(type(r["usage"][k]) is int and 0<r["usage"][k]<=cap for k,cap in
                   (("prompt_tokens",7040 if ctx==8192 else 1984),("completion_tokens",128 if ctx==8192 else 64)))
    except (KeyError,TypeError,ValueError):return False

def remote_program(context,mode):
    if context not in (2048,8192) or mode not in ("baseline","compact","ids"):
        raise ValueError("invalid trial profile")
    return (PROBE.replace("__TRIAL_CONTEXT__",str(context))
            .replace("__TRIAL_MODE__",repr(mode))
            .replace("__GRADE_LONG__",inspect.getsource(grade_long))
            .replace("__EVIDENCE_CASE__",inspect.getsource(evidence_case))
            .replace("__EXTRACT_GRAMMAR__",repr(IDS_GRAMMAR if mode=="ids" else EXTRACT_GRAMMAR)))

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--execute",action="store_true")
    p.add_argument("--context",type=int,choices=(2048,8192),default=2048)
    p.add_argument("--mode",choices=("baseline","compact","ids"),default="baseline")
    args=p.parse_args()
    if args.mode in ("compact","ids") and args.context!=8192:p.error("extraction requires 8192 context")
    if not args.execute:
        print(json.dumps({"status":"hold","reason":"trial_not_requested"}))
        return 2
    try:
        raw=subprocess.check_output(["ssh","-T","-o","BatchMode=yes","-o","ConnectTimeout=3",
             "-o","StrictHostKeyChecking=yes",HOST,remote_program(args.context,args.mode)],timeout=200,stderr=subprocess.DEVNULL)
        if len(raw)>65536:raise ValueError()
        result=json.loads(raw)
        if not isinstance(result,dict):raise ValueError()
        if result.get("status")=="pass" and (result.get("context_per_slot")!=args.context or (args.context==8192 and result.get("evidence_mode")!=args.mode) or not verified(result)):
            result["status"]="hold";result["reason"]="trial_acceptance_unverified"
    except Exception:
        result={"status":"hold","reason":"trial_transport_unresolved","admission_granted":False}
    print(json.dumps(result,indent=2))
    return 0 if result["status"]=="pass" else 2
if __name__=="__main__":sys.exit(main())
