"""Read-only, fixed-path filesystem evidence for the local agent host.

No tree walk, mount repair, write probe, deletion, or model-controlled path.
An absent NAS mount is not measured as free space on the local root disk.
"""
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import re
import subprocess

@dataclass(frozen=True)
class Volume:
    name: str
    path: str
    filesystems: tuple[str, ...]

VOLUMES = (
    Volume("System SSD", "/", ("ext4",)),
    Volume("4 TB SSD", "/media/scott/SSD_4TB", ("ext4",)),
    Volume("NAS share", "/nas", ("cifs", "smb3")),
)

def storage_intent(query):
    # Narrow, explicit read-only requests, not arbitrary filesystem commands.
    return bool(re.fullmatch(
        r"\s*(?:check|show|report|give me) (?:the )?(?:local )?"
        r"(?:storage(?: inventory| status| health| capacity)?|nas(?: health| status| capacity)?|disk(?: space| usage| status)?)[.?!]?\s*",
        query, re.I))

def _run(*args):
    return subprocess.check_output(args, timeout=3, stderr=subprocess.DEVNULL,
                                   env={"LC_ALL":"C","PATH":"/usr/bin:/bin"}).decode("utf-8")

def mount_record(text, volume):
    rows=json.loads(text)["filesystems"]
    if not isinstance(rows,list):
        raise ValueError("invalid mount rows")
    # Exactly one concrete mount at the configured target. autofs is not data.
    concrete=[r for r in rows if r.get("target")==volume.path and r.get("fstype")!="autofs"]
    if len(concrete)!=1 or concrete[0].get("fstype") not in volume.filesystems:
        return None
    row=concrete[0]
    if type(row.get("id")) is not int or not re.fullmatch(r"\d+:\d+",str(row.get("maj:min",""))):
        raise ValueError("invalid mount identity")
    return row["id"],row["maj:min"],row["fstype"]

def capacity(text, volume):
    lines=text.strip().splitlines()
    if len(lines)!=2:
        raise ValueError("invalid df rows")
    total,used,avail,percent,path=lines[1].split(maxsplit=4)
    if path!=volume.path or not re.fullmatch(r"\d+%",percent):
        raise ValueError("unexpected filesystem target")
    total,used,avail,pct=int(total),int(used),int(avail),int(percent[:-1])
    if not (0<total<=2**63-1 and 0<=used<=total and 0<=avail<=total and used+avail<=total and 0<=pct<=100):
        raise ValueError("invalid filesystem capacity")
    if used+avail<=0 or pct!=(100*used+used+avail-1)//(used+avail):
        raise ValueError("inconsistent usage")
    return {"total_bytes":total,"used_bytes":used,"available_bytes":avail,"used_percent":pct}

def collect_storage(_args, *, run=_run, volumes=VOLUMES, node="x1-370"):
    rows=[]
    for volume in volumes:
        row={"name":volume.name,"path":volume.path,"status":"unavailable"}
        def mount():
            # --mountpoint compares the exact mount-table path, not a parent.
            return mount_record(run("/usr/bin/findmnt","--json","--mountpoint",volume.path,
                                    "--output","TARGET,FSTYPE,ID,MAJ:MIN"),volume)
        try:
            before=mount()
            if before is None:
                row["reason"]="expected_mount_missing"
            else:
                stats=capacity(run("/usr/bin/df","-B1","--output=size,used,avail,pcent,target","--",volume.path),volume)
                after=mount()
                if after!=before:
                    row["reason"]="mount_changed"
                else:
                    row.update(stats,status="measured",filesystem=before[2])
        except subprocess.TimeoutExpired:
            row["reason"]="timeout"
        except subprocess.CalledProcessError:
            row["reason"]="mount_or_capacity_unavailable"
        except Exception:
            row["reason"]="invalid_or_unavailable"
        rows.append(row)
    return {"node":node,"observed_at":datetime.now(timezone.utc).isoformat(timespec="seconds"),"volumes":rows,
            "scope":"configured mountpoints on one host only"}

def render_storage(observations, required):
    data=next((x.get("data") for x in observations if x.get("action")=="storage_inventory" and x.get("status")=="ok"),None)
    if data is None:
        return "## Storage status\n\nConfigured storage evidence unavailable; capacity and NAS reachability are unknown.",True
    lines=["## Storage status — "+data["node"],"Observed at "+data["observed_at"]+" (UTC)."]
    missing=False
    for row in data["volumes"]:
        if row["status"]!="measured":
            lines.append(f"**{row['name']}:** unavailable ({row.get('reason','unknown').replace('_',' ')}).")
            missing=True
            continue
        unit,div=("TiB",2**40) if row["total_bytes"]>=2**40 else ("GiB",2**30)
        free_unit,free_div=("TiB",2**40) if row["available_bytes"]>=2**40 else ("GiB",2**30)
        pct=row["used_percent"]
        pressure=" — critical pressure" if pct>=95 else " — high pressure" if pct>=85 else ""
        lines.append(f"**{row['name']}:** {pct}% used{pressure}; {row['available_bytes']/free_div:.2f} {free_unit} available of {row['total_bytes']/div:.2f} {unit} ({row['filesystem']}).")
    lines.append("Scope: this host's configured mountpoints only. A measured NAS share means its mount and capacity query responded; it does not establish write access, data integrity, physical RAID health or sustained availability.")
    if "fleet_status" in required:
        lines.append("Other fleet nodes' storage was not measured.")
        missing=True
    return "\n\n".join(lines),missing
