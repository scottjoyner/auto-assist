# Magnitude execution-observation publisher

AssistX exposes a narrowly scoped machine-to-machine ingestion endpoint for the Magnitude durable receipt outbox. This endpoint imports historical client-observed evidence only. It does not create tasks, agent runs, trace events, claims, admission records, hardware attestations, or engineering acceptance.

## AssistX configuration

Set `MAGNITUDE_ASSISTX_PUBLISHER_TOKEN` to a unique random secret containing at least 32 ASCII characters in the AssistX API environment. The Compose `api` service passes this setting through to the container. Do not reuse the router's `ASSISTX_INTERNAL_SERVICE_TOKEN`, a fleet-node token, or operator credentials.

The API deliberately returns HTTP 503 when this dedicated secret is absent or too short, and HTTP 401 when a configured secret is missing, incorrect, duplicated, or non-ASCII. No fallback authentication path exists.

Apply `migrations/20261210_magnitude_execution_observation_unique.cypher` to the target Neo4j database before enabling the publisher. Both the observation identity and provider-receipt identity must be unique.

## Ingestion contract

`POST /api/fleet/magnitude-execution-observations/{receipt_id}`

Header: `X-Magnitude-Publisher-Token: <dedicated-secret>`

Body: one exact Magnitude v2 client-observed receipt.

A successful response is exactly:

```json
{"receipt_id":"<receipt-id>","payload_sha256":"<canonical-payload-sha256>"}
```

The acknowledgement is returned only after the Neo4j transaction commits and the immutable observation is read back and verified. Replaying the same receipt returns the same acknowledgement. A conflicting payload for an existing provider receipt returns HTTP 409 and is never acknowledged. Missing schema constraints or an unavailable graph return HTTP 503 so the outbox can retry.

Requests are limited to 32 KiB, require `application/json`, and reject duplicate JSON keys, non-finite values, path/body identity mismatches, invalid receipt digests, inconsistent token accounting, and any client receipt that asserts production authority.

## Magnitude publisher configuration

Set these variables on the host that owns the SQLite outbox:

- `MAGNITUDE_ASSISTX_BASE_URL=https://<AssistX-host>`
- `MAGNITUDE_ASSISTX_PUBLISHER_TOKEN=<same-dedicated-secret>`

Plain HTTP is accepted only for loopback development. The publisher disables redirects and environment proxies, verifies TLS, uses bounded connect/read timeouts, validates the exact acknowledgement, and leaves the outbox row pending on any HTTP error, timeout, redirect, malformed acknowledgement, or identity mismatch.

Drain one bounded pass:

```bash
python3 -m realtask.publish_assistx --ledger /var/lib/magnitude/receipts.sqlite --limit 100
```

Run continuously under systemd:

```bash
install -d -m 0750 /etc/magnitude
install -d -o magnitude -g magnitude -m 0750 /var/lib/magnitude
install -m 0600 /opt/magnitude/deploy/systemd/assistx-publisher.env.example /etc/magnitude/assistx-publisher.env
# Edit the installed file with the real URL and dedicated secret.
install -m 0644 /opt/magnitude/deploy/systemd/magnitude-assistx-publisher.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now magnitude-assistx-publisher.service
```

The systemd unit assumes the Magnitude checkout is at `/opt/magnitude`, the ledger is at `/var/lib/magnitude/receipts.sqlite`, and the service account is `magnitude`. Adjust those paths and account to the actual publisher host before enabling it. The worker drains full batches immediately, polls when idle, retries failures with bounded exponential backoff, and stops cleanly on SIGTERM/SIGINT.

## Release boundary

Observation ingestion and production acceptance are separate gates. The publisher cannot authorize execution, admit a model, claim a task, or mark an engineering result accepted. Production admission must continue to use the independent, current runtime evidence and approval path.
