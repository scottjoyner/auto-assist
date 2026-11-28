# Credential Rotation Runbook

## Overview
This runbook describes the credentials that require rotation, the rotation trigger conditions, and the procedure for rotating each credential type. Rotation must be performed under explicit authorization and with verification against dependent services.

### CI Secret Detection Enforcement Status
The CI secret-detection step in `.github/workflows/ci.yml` currently runs with `continue-on-error: true`, meaning it reports findings but does not block pushes or PRs. This is intentional: the detection currently produces many false positives from repo-specific version placeholder conventions (e.g. `assistx-executor-v1`, `assistx-runtime-projection-v1`) in example config files, documentation, and test fixtures. These are not actual credentials, and making the gate blocking would cause CI to fail on every push/PR.

To enable blocking enforcement in the future, the `continue-on-error: true` would need to be removed or set to `false`, and the `SAFE_PATTERNS` in `scripts/secret_detection.py` would need to be expanded to cover all repo-specific placeholder patterns. Until then, credential rotation is handled exclusively through the procedures in this runbook, with manual verification against the secret management backend.

## Credentials Requiring Rotation

### 1. Neo4j Database Credentials
- **Trigger**: Password change events, compliance cycles, or suspected exposure
- **Variables**: `NEO4J_PASSWORD`, `NEO4J_USER`, `NEO4J_URI`, `NEO4J_DATABASE`
- **Procedure**:
  1. Generate a new password via the Neo4j-admin tool or change password in the database
  2. Update the secret management backend (Vaultwarden/Infisical/SOPS) with the new value
  3. Update any runtime configurations that reference the old password
  4. Restart services to pick up the new credential
  5. Verify connectivity and update rotation state in SecretBinding metadata
  6. Retire the old credential after a verification window

### 2. API and Service Tokens
- **Trigger**: Compliance cycles, suspected exposure, or service migration
- **Variables**: `API_TOKEN`, `WS_AUTH_TOKEN`, `FLEET_ROUTER_BEARER_TOKEN`, `PAPERCLIP_API_TOKEN`, `PAPERCLIP_WEBHOOK_SECRET`
- **Procedure**:
  1. Generate a new token through the respective service's token management endpoint
  2. Store the new token in the secret management backend
  3. Update configuration files or environment references to point to the new token
  4. Update dependent service configurations to use the new token
  5. Test that services authenticate successfully with the new token
  6. Retire the old token after a verification window

### 3. WebSocket and Authentication Credentials
- **Trigger**: Compliance cycles or suspected exposure
- **Variables**: `WS_AUTH_TOKEN`, `BASIC_AUTH_PASS`, `AUTO_ROUTER_ADMIN_TOKEN`
- **Procedure**:
  1. Generate new authentication credentials through the appropriate authority
  2. Update configuration with the new values (never commit raw values to Git)
  3. Restart affected services
  4. Verify authentication flows work with the new credentials
  5. Retire old credentials after verification

### 4. Runtime Projection and Executor Keys
- **Trigger**: Key rotation cycles or compromise detection
- **Variables**: `ASSISTX_RUNTIME_PROJECTION_SIGNING_KEY_FILE`, `ASSISTX_EXECUTOR_SIGNING_KEY_FILE`, `ASSISTX_EXECUTOR_BOOTSTRAP_TOKEN`, `ASSISTX_RUNBOOK_SIGNING_KEYS`
- **Procedure**:
  1. Generate a new Ed25519 key pair using the established key generation procedure
  2. Store the new private key in the approved secret management path (`/run/secrets/`)
  3. Update the key ID reference (`ASSISTX_RUNTIME_PROJECTION_KEY_ID` or `ASSISTX_EXECUTOR_KEY_ID`)
  4. Update any configuration that references the old key ID
  5. Gradually migrate workloads to the new key while keeping the old key available for reprocessing
  6. Retire the old key after a verification window

### 5. HMAC and Cryptographic Secrets
- **Trigger**: Rotation cycles or compromise detection
- **Variables**: `ASSISTX_KV_PREFIX_HMAC_SECRET`, `ASSISTX_IMPROVEMENT_ATTESTATION_SECRET`
- **Procedure**:
  1. Generate a new random secret (32+ bytes of entropy)
  2. Store the new secret in the approved secret management backend
  3. Update all configurations that reference the HMAC secret
  4. Test that verification still works with the new secret
  5. Rotate existing records that were signed with the old secret
  6. Retire the old secret after a verification window

## Rotation Process

### General Rotation Steps
1. **Authorize**: Obtain explicit approval for the rotation (documented in the rotation log)
2. **Prepare**: Generate new credentials in the secret management backend before updating configurations
3. **Update**: Update all configuration files and references (use placeholder patterns, never commit raw values)
4. **Restart**: Restart affected services to pick up new credentials
5. **Verify**: Confirm that all dependent services operate correctly with the new credentials
6. **Retire**: After a verification window, retire old credentials and update rotation state
7. **Audit**: Record the rotation in the audit log with timestamps, operator, and before/after references (no raw values)

### Prohibited Practices
- Never commit raw secret values to Git, even temporarily
- Never hardcode secret values in shell scripts, environment files checked into Git, or markdown documentation
- Never use a secret value as a node identifier, deduplication key, or checksum
- Always use the secret management backend (`/run/secrets/`, Vaultwarden, Infisical, SOPS/age) for credential storage
- Always verify against dependent services before retiring old credentials

### Documentation Requirements
- Update this runbook after each rotation
- Update SecretBinding metadata with the new rotation state
- Do not embed credential values in runbooks, design documents, or markdown files