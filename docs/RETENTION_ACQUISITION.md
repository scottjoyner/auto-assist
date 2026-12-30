# SDK-016D.4D.1 bounded append acquisition

Read-only candidate helper retention_acquisition.py for the existing AssistX
collector. Caller supplies expected local device/inode and previously audited
accepted prefix. Capture complete lines, retain trailing partial data for a
later read, refuse changed prefix or file identity, check file metadata before
and after reading and at the pathname. Source cap 128 KiB and 64 complete lines.
No source mutations, claim publication, native execution, new storage or cursor.
Local Linux fixture qualification only. Metadata drift control is simulated.
Identity checks do not authenticate a producer or prove there was no transient
rewrite; rotation is refused, not automatically recovered. Caller must retain
trusted prefix and head, publish immutable snapshot and delegate to the existing
native planner/collector, then audit accepted history. This integration, rolling
windows beyond the cap, authenticated intents and fleet execution remain pending.
Run python3 -B tests/qualify_retention_acquisition.py in a private workspace.
