# MC-014L — offline native gate replay (synthetic only)

Base: 20acb6bafe05c1bcb3fb35e0dc64044658c221a0; isolated local Linux / Python 3.13.5; no Fleet Commander, NAS, hosted CI, media decode, deployment, or publication of media. Scope: reauthenticate MC-014K fixture assertions and reconstruct exact evidence bytes from independently retained current scope, evidence, and attestation pins. Not a physical media, rights inventory, privacy, review-history, or production verifier. Synthetic scope/evidence constructed to match the MC-014K record shape; actual native pipeline not run.

Command: python3 -B -m unittest -v test_native_gate_replay
Result: 9/9 PASS, 0.010s, exit 0.
Verified dependency blobs: narration_binding.py d902d3d72825a326ffe7016d5d4852cd37643177; review_gate_evidence.py 1fd173ebd7f00fa61bf70475d87e3e604e8eccba.
Tested blobs: native_gate_replay.py 62f521c6b3e092946b7e80ea6befcba0cc427290; test_native_gate_replay.py 140390cce29ea0f0a50e9153564b1447df149e16; MC-014L-local-results.log 7d711143977a5ef4fe6b09af39daf979e956bf6b; log SHA-256 9b872fd13217fb4bd23f713fd246c42e383734e0e6821bf444a59e20f01a98e1.

HOLD/PENDING/UNVERIFIED and human_approved=false. The current scope pin must come from trusted prior media audit; a self-generated pin cannot establish scope freshness or physical truth. HMAC keys are deterministic fixtures, not production credentials. No full regression or fleet qualification. Next: bind independently verified physical metadata and rights inventory to the native delivery scope, then durable journal handoff. MC-009 historical NAS reconciliation remains outstanding. Verified commercial delivery increments: 0 Shorts, 0 scenic long-form, 0 stock candidates; targets 10/1/20.
