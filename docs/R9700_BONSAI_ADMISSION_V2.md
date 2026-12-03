# R9700 Bonsai admission v2

The v2 checker is a read-only evidence collector. It never starts or stops a
service, modifies a cgroup, acquires a startup lease, or authorizes inference.

Run it on X1-370 with:

```sh
python3 scripts/fleet-r9700-bonsai-admission-v2.py
```

## Independent evidence boundaries

The report separates four kinds of evidence:

1. **Bonsai unit configuration** — `MemoryAccounting=yes`, `MemoryHigh=14 GiB`,
   `MemoryMax=16 GiB`, and `MemorySwapMax=0`.
2. **Bonsai effective cgroup** — inspected only while the service is active and
   its MainPID and ControlGroup are present. When the unit is inactive, the
   report says `effective.status=NOT_ACTIVE`; configured limits are not
   misrepresented as effective runtime limits.
3. **Neo4j memory policy** — the existing host guard's independent container
   cgroup and swap evidence. It is labelled `neo4j_policy`, never as Bonsai's
   effective policy.
4. **Launch configuration** — the effective `ExecStart` fingerprint is
   compared with the pinned launch-lease allowlist. Configuration drift is a
   HOLD, not an invitation to silently update the allowlist.

5. **R9700 memory availability** — dedicated VRAM and shared GTT each report
   total, used, and available bytes from the identified R9700 PCI device.
   Missing, negative, zero-capacity, or over-capacity counters fail closed.

Host pressure and GPU memory are independent admission inputs. The GPU report
shows capacity and availability; it does not by itself authorize dispatch.
Any missing or inconsistent evidence fails closed. The resource budgets are
provisional until measured full-context qualification.

## Dispatch invariant

The JSON report always contains `dispatch_authorized=false`, including when
all preflight checks pass. A PASS is not a launch lease, user approval, or
permission to dispatch a model request.
