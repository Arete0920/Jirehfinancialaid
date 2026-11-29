# Offline fictional inactive-school provisioning

This command completes the existing two-person fictional school-setup workflow on the separately provisioned acceptance database. It requires the exact existing setup receipt and current PREPARED event, two eligible operators, and their independently enrolled WebAuthn credentials. It creates one inactive School and an immutable provisioning receipt.

The provisioner has no HTTP routes, WSGI/ASGI entry point, financial profile, encryption keys, enrollment workflow, or provider connection. School activation, staff/director grants, Azure deployment, and CompuWerx integration remain separate stages.

## 1. Install the complete six-role boundary

Use the current [restricted installer](../src/jireh/runtime/restricted_install.py) after all bundled migrations are applied. The database must already contain six distinct, nonadministrative roles:

| Role | Login and purpose |
| --- | --- |
| Customer | LOGIN for the customer HTTP profile |
| Operator | LOGIN for the operator HTTP profile |
| Fixture | LOGIN for explicit offline intake/payment fixtures |
| Provisioner | LOGIN for this offline command only |
| Journal | NOLOGIN owner of reviewed privileged functions |
| Migration | LOGIN owning the migrated schema and performing installation |

The provisioner must have no role memberships, object ownership, administrative attributes, schema CREATE, or database CREATE. HTTP and fixture roles must not reach the provisioner, migration, or journal role through membership. The installer requires migration membership in the journal role for ownership transfer; those credentials are never supplied to the provisioner process.

Run the installer under the ordinary closed settings, using the actual migration login and verified PostgreSQL TLS:

    export DJANGO_SETTINGS_MODULE=jireh.runtime.settings
    export JIREH_ENABLE_RUNTIME=1

The ordinary runtime database configuration must supply the actual migration credentials and an absolute trusted CA file. Do not enable a restricted HTTP, CI, or local-demo profile for installation.

    python -m jireh.runtime.restricted_install \
      --customer-role "$CUSTOMER_ROLE" \
      --operator-role "$OPERATOR_ROLE" \
      --journal-role "$JOURNAL_ROLE" \
      --migration-role "$MIGRATION_ROLE" \
      --fixture-role "$FIXTURE_ROLE" \
      --provisioner-role "$PROVISIONER_ROLE"

The matching Python API is:

    install_boundary(
        customer_role=...,
        operator_role=...,
        journal_role=...,
        migration_role=...,
        fixture_role=...,
        provisioner_role=...,
    )

All six names are required. The command creates no roles. In one transaction protected by an advisory lock, it checks the migrated schema, installs base and provisioning functions, applies HTTP then fixture then provisioner ACLs, and verifies removal of temporary journal-owner schema CREATE. A failed installation rolls back that transaction.

An installed result still reports runtime_roles_verified=false and authorizes_release=false. Actual-role and service verification follows installation.

### Source and ACL interface

The separate [provisioning SQL package](../src/jireh/runtime/restricted_sql/provisioning/__init__.py) exposes:

    installation_statements(
        provisioner_role=..., migration_role=..., journal_role=...,
        customer_role=..., operator_role=..., fixture_role=...,
    )

    grants.acl_statements(
        provisioner_role=..., migration_role=..., journal_role=...,
        customer_role=..., operator_role=..., fixture_role=...,
    )

    manifest(provisioner_role=...)

These APIs generate SQL and expected fingerprints without connecting to PostgreSQL. Use the packaged installer to execute them in its complete transaction. Expected bodies and properties come from reviewed source; never seed them from the database being inspected.

The package defines two operation-specific functions returning UUIDs:

- public.jireh_restricted_provision_proof_append_v1(uuid,integer,uuid,uuid,uuid,text,text,text,text,text)
- public.jireh_restricted_provision_inactive_v1(uuid,uuid,integer,integer,uuid,uuid,text,text,text,text,text,text)

Both use the caller's transaction, fixed public-qualified tables, a fixed pg_catalog/public/pg_temp search path, and the NOLOGIN journal owner. Explicit EXECUTE is limited to the provisioner and owner. The package also installs the private challenge-completion trigger described below.

The provisioner receives explicit column privileges on eight existing relations:

| Relation | Provisioner capabilities |
| --- | --- |
| auth_user | Read existing operator records; UPDATE(last_login) supplies the existing row-lock capability |
| School | Read only |
| SchoolSetupIntent | Read; UPDATE(id) for row locks, with the immutable guard retained |
| SchoolPreparationEvent | Read only |
| OperatorWebAuthnCredential | Read; UPDATE(sign_count, updated_at) for the existing signature verifier |
| OperatorWebAuthnChallenge | Read/insert; UPDATE(closed_at, verified_at, updated_at) for the existing challenge lifecycle |
| OperatorWebAuthnActionIntent | Read; UPDATE(updated_at) for row locks, with the immutable guard retained |
| SyntheticSchoolProvisioningReceipt | Read only |

The role cannot directly insert an action intent, School, or provisioning receipt or directly update consumed_at. It cannot write account authority, password, credential enrollment/revocation, permissions, grants, or activation. All default/customer/operator session tables and all financial tables remain inaccessible.

## 2. Configure the dedicated offline process

Select:

    export DJANGO_SETTINGS_MODULE=jireh.runtime.provisioner_settings
    export JIREH_OFFLINE_PROVISIONER=FICTIONAL-DATA-ONLY
    export JIREH_ENABLE_RUNTIME=1

Supply the existing ordinary runtime variables:

- JIREH_SECRET_KEY
- JIREH_ALLOWED_HOSTS
- JIREH_DB_NAME, JIREH_DB_USER, JIREH_DB_PASSWORD
- JIREH_DB_HOST, JIREH_DB_PORT, JIREH_DB_SSLROOTCERT

The database user must be the explicit provisioner LOGIN. Use the actual PostgreSQL 16 acceptance database and sslmode=verify-full with its trusted CA. JIREH_ALLOWED_HOSTS must be the exact existing operator RP hostname, matching the private configuration below. The offline settings expose no web application even though that identity is required for WebAuthn.

Supply all role metadata explicitly:

- JIREH_PROVISIONER_ROLE
- JIREH_MIGRATION_ROLE
- JIREH_JOURNAL_ROLE
- JIREH_CUSTOMER_ROLE
- JIREH_OPERATOR_ROLE
- JIREH_FIXTURE_WORKER_ROLE

Do not inherit restricted HTTP activation, fixture-worker activation, CI/demo markers, financial encryption keys, document storage, or customer fixture scope/manifest variables into this process. Configuration rejects those competing profiles and financial dependencies.

### Freeze one exact setup context

JIREH_PROVISIONER_CONFIG_FILE must name an external, process-owned, non-symlink JSON file with mode 0400 or 0600. It must contain exactly these fields:

| Field | Required value |
| --- | --- |
| schema | jireh-offline-provisioning-v1 |
| setup_id | Canonical nonzero UUID of the existing setup receipt |
| preparation_id | Canonical nonzero UUID of its current PREPARED event |
| candidate | Exactly code, name, timezone, idempotency_key from the original prepared payload |
| authorization_reference | Explicit fictional SYNTHETIC- reference |
| operator_origin | Exact existing HTTPS operator origin, with no port/path |
| proposer | Exactly user_id, credential_digest, proof_id |
| approver | Exactly user_id, credential_digest, proof_id |

The candidate code must begin with synthetic-. Its exact name, loadable IANA timezone, and canonical idempotency UUID must reproduce the immutable stored candidate digest. No normalization or replacement candidate is performed.

Each user_id is a positive JSON integer. The two users, credential digests, and proof UUIDs must be distinct. Credential digests are the existing lowercase SHA256 identifiers of the two enrolled public credentials. Allocate both proof UUIDs explicitly before freezing the file. The CLI does not substitute identities or generate replacement proofs.

Both users must remain current persisted active/staff/superuser operators. Their existing credentials must match the exact RP/origin and remain enrolled and unrevoked. No authenticator private key belongs in this configuration or in the application.

## 3. Complete both real setup-action ceremonies

The command reuses the existing begin, complete, and consume services. Begin returns actual WebAuthn request options and the configured proof UUID. Obtain the signed assertion from the corresponding existing operator authenticator:

    python -m jireh.runtime.provisioner begin \
      --actor-id "$PROPOSER_ID" --action SCHOOL_SETUP_PROPOSE

Store that assertion in an absolute external, process-owned JSON file with mode 0400 or 0600, then verify it:

    python -m jireh.runtime.provisioner complete \
      --actor-id "$PROPOSER_ID" \
      --intent-id "$PROPOSAL_PROOF_ID" \
      --response-file "$PROPOSAL_ASSERTION_FILE"

Repeat with the independent approver:

    python -m jireh.runtime.provisioner begin \
      --actor-id "$APPROVER_ID" --action SCHOOL_SETUP_APPROVE

    python -m jireh.runtime.provisioner complete \
      --actor-id "$APPROVER_ID" \
      --intent-id "$APPROVAL_PROOF_ID" \
      --response-file "$APPROVAL_ASSERTION_FILE"

The response file is bounded non-executable data. The application accepts no private signing key. The [existing verifier and credential registry](../src/jireh/schools/operator_webauthn_registry.py) retain the authenticator signature, RP/origin, user-verification, five-minute expiry, current credential, and increasing signature-counter checks. A failed assertion retains the existing challenge-closing behavior. Do not forge completion timestamps or bypass those checks.

Once both proofs are verified and still fresh:

    python -m jireh.runtime.provisioner provision \
      --proposal-proof-id "$PROPOSAL_PROOF_ID" \
      --approval-proof-id "$APPROVAL_PROOF_ID"

The exact configured IDs must be supplied. The existing service rechecks both operators and the current preparation stream, validates both proof consumptions, and calls one reviewed SQL transition. That transition consumes exactly two proofs, creates a literal inactive School, and appends the immutable receipt in the same durable transaction. No second database credential or connection participates.

The School and receipt UUIDs and all write timestamps come from PostgreSQL. The function derives hashes and relational bindings from locked evidence. The existing 0026 receipt guard remains unchanged.

Successful final stdout contains only the following fictional evidence fields:

    operation, receipt_id, school_id, is_active,
    setup_id, preparation_id,
    proposal_proof_id, approval_proof_id, proposer_id, approver_id

Capture that result outside the repository for independent receipt and operator-registry readback. An exact committed replay by currently eligible operators returns the original receipt. It does not reconsume proofs or require historical proof expiry to remain current. Changed payloads, reference, actors, or proof bindings are denied.

## 4. Verify the shared challenge boundary

The operator HTTP role already updates generic login challenge completion. The new [challenge guard](../src/jireh/runtime/restricted_sql/provisioning/challenge_guard.py) prevents it from asserting completion of a bound school-setup proof:

- A challenge bound to SCHOOL_SETUP_PROPOSE or SCHOOL_SETUP_APPROVE can be updated only when SESSION_USER is the explicitly configured provisioner.
- Non-provisioner challenge UPDATE requires READ COMMITTED. REPEATABLE READ and SERIALIZABLE updates are denied, including when their snapshots predate the action binding.
- The guard is VOLATILE, journal-owned, source-pinned, and fixed-path. The original 0015 challenge immutability guard is unchanged.

Proof append locks the challenge before checking that it is open/unverified and inserting the binding. The READ COMMITTED guard lookup observes the binding after the updater obtains that row lock. The explicit isolation restriction closes the stale-snapshot case without weakening the original guard to allow artificial open-row updates.

Python remains the trusted authenticator-signature verifier. PostgreSQL verifies the recorded proof bindings and current relational gates; it does not independently authenticate WebAuthn signatures. The unrelated HTTP login role cannot supply the verification assertion for an already bound offline setup proof.

Both HTTP profiles must set JIREH_PROVISIONER_ROLE. Their readiness checks now require the separate source-derived provisioning boundary, even before the provisioner has successfully created a school. Missing/tampered functions, extra EXECUTE recipients, wrong owners/properties, or missing/extra/disabled trigger bindings prevent admission. There is no missing-extension success mode.

Before claiming actual-role acceptance, exercise:

| Case | Required evidence |
| --- | --- |
| Fresh bound, unverified action challenge | Actual HTTP-role completion UPDATE denied; verification state unchanged |
| READ COMMITTED HTTP completion first | Binding waits, then refuses the already-closed challenge |
| READ COMMITTED binding first | HTTP completion waits, then is denied after binding commits |
| Older REPEATABLE READ snapshot | HTTP completion denied despite an older visible binding state |
| Ordinary HTTP login | Unbound login challenge still completes through its real verifier |
| Dedicated provisioner | Both genuine signed assertions complete and advance their own credential counters |
| Failure after final writes but before commit | Both proof consumptions, School, and receipt roll back together |
| Successful replay and registry | One inactive School/receipt; original proof links; both participants' authorized registry readback |

Use separate real connections and the actual login roles for the ordering/isolation cases. Mock catalog tests or SQLite checks do not establish those results.

## Release holds

Successful installation alone does not certify the writable roles. Successful fictional provisioning does not activate a school, assign a director, establish real external authorization, deploy Azure resources, or enable CompuWerx payments. Preserve the current external-stage holds and require the independent actual-role, rollback, and HTTPS registry evidence for this bounded acceptance step.
