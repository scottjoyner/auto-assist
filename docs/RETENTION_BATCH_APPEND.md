# SDK-016D.4E.2B.1 — explicit native batch capability in rolling AssistX
Existing history/advance interfaces accept optional keyword batch_binary_pin.
Default unchanged reference path. Explicit batch mode checks exact executable
SHA256, prepares bounded exact original byte inputs, invokes the qualified
native command once per history audit, verifies exact expected row receipt,
head, offset and counts. No fallback on refusal or mismatch. The existing
collector still publishes the same native cursor and audits before/after.
Private single-writer immutable binary/custody assumptions; hash is not
authorization, no protection against concurrent executable replacement.
No new persistent store. JSON byte arrays can consume substantial memory near
the configured caps; full byte capacity not tested. Test uses prior exact
native fixture and measures full append (including executable hashes), with
64/96/127 prior spans, 65/97/128 successors, paired journal byte comparison.
No production wiring, live inference or durable external anchor service.
