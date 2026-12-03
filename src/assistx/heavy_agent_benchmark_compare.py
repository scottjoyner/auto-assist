"""Compare matched, independently checked synthetic workloads without admission.

The same input suite and output budget must be used. Configuration changes
are reported, not assumed causal. No throughput ranking is issued for HOLD,
small samples, or unmatched resource policies.
"""
from math import isfinite

class ComparisonHold(ValueError):
    pass

def compare(a,b,*,minimum_jobs=8):
    if type(minimum_jobs) is not int or not 8<=minimum_jobs<=16:
        raise ComparisonHold("invalid sample floor")
    def extract(report):
        r=report["result"]
        jobs=r["jobs_requested"]
        if (type(jobs) is not int or not 1<=jobs<=16
            or not isinstance(r["case_sha256"],list) or len(r["case_sha256"])!=jobs
            or len(set(r["case_sha256"]))!=jobs):
            raise ComparisonHold("invalid suite")
        if (report.get("admission_granted") is not False or r.get("admission_granted") is not False):
            raise ComparisonHold("unexpected admission claim")
        return r
    x,y=extract(a),extract(b)
    if (x["suite_sha256"]!=y["suite_sha256"] or x["case_sha256"]!=y["case_sha256"]
        or x["jobs_requested"]!=y["jobs_requested"]
        or x["output_budget"]!=y["output_budget"]
        or x["model"]!=y["model"] or a["resource_policy"]!=b["resource_policy"]):
        raise ComparisonHold("unmatched benchmark conditions")
    def metrics(r):
        rows=r["results"]
        if (len(rows)!=r["jobs_attempted"] or len(rows)>r["jobs_requested"]
            or any(row["case"]!=i or row["case_sha256"]!=r["case_sha256"][i]
                   or type(row["isolated_pass"]) is not bool for i,row in enumerate(rows))
            or type(r["passes"]) is not int or r["passes"]!=sum(row["isolated_pass"] for row in rows)):
            raise ComparisonHold("invalid case evidence")
        elapsed=r["wall_seconds"]
        if type(elapsed) not in (int,float) or not isfinite(elapsed) or elapsed<=0:
            raise ComparisonHold("invalid timing")
        generated=reasoning=0
        for row in rows:
            if row["isolated_pass"]:
                out,think=row["completion_tokens"],row["reasoning_tokens"]
                if type(out) is not int or type(think) is not int or not 0<=think<out<=r["output_budget"]:
                    raise ComparisonHold("invalid token counts")
                generated+=out;reasoning+=think
        return {"attempted":len(rows),"verified":r["passes"],
                "verified_tasks_per_minute":r["passes"]*60/elapsed,
                "verified_reasoning_fraction":reasoning/generated if generated else None,
                "wall_seconds":elapsed}
    m,n=metrics(x),metrics(y)
    full=lambda report,r: (report.get("status")=="verified_canary"
        and report.get("functional_pass") is True and report.get("resource_pass") is True
        and r.get("status")=="verified_canary" and r.get("config_unchanged") is True
        and r["jobs_attempted"]==r["passes"]==r["jobs_requested"])
    comparable=full(a,x) and full(b,y) and x["jobs_requested"]>=minimum_jobs
    return {"status":"comparable_canary" if comparable else "hold",
        "same_runtime_config":x["config_sha256"]==y["config_sha256"],
        "baseline":m,"candidate":n,
        "throughput_ratio":n["verified_tasks_per_minute"]/m["verified_tasks_per_minute"] if comparable else None,
        "admission_granted":False}
