# SDK-016D.4D.2 — bounded append integration
Explicit one-step AssistX adapter uses read-only acquisition, prior accepted-prefix audit,
external expected new snapshot pin, existing custody, planner and native collector.
No new cursor. Withholds partial trailing line; no-op when no complete bytes are new.
Requires caller-held previous snapshot and head and local device/inode. Each step
audits prior accepted history and newly accepted head. Caller supplies expected
snapshot pin independently; not authentication. Bounds remain 64 lines/128 KiB;
rotation/replacement refused, not resumed. No automatic operational deployment,
mid-write durability, concurrent writers or model economics. Test compares actual
append with uninterrupted native fixture and exercises partial completion and
source integrity refusals. Unknown acknowledgement recovery uses prior qualified
adapter protocol, not newly tested here.
