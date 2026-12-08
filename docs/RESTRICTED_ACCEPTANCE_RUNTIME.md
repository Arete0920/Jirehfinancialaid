# Restricted fictional acceptance runtime

This explicit profile runs the existing fictional workflows on a separate,
persistent PostgreSQL 16 database. It is separate from the ordinary closed
runtime, disposable demo and CI settings. It does not authorize real-family
intake, real-school activation, commercial awards, provider transactions,
Azure deployment or spending.

Every request checks the actual database login and reviewed SQL/ACL/trigger
boundary. Configuration alone cannot admit a surface. `/healthz/` reports
process liveness; `/readyz/` returns a sanitized 503 if admission or required
dependencies fail. Customer readiness checks the real scanner, object root
and available scoped encrypted records. Authorized historical reads survive
scanner outages; document writes fail closed. A passing probe does not
establish antivirus signature currency, institutional identity enrollment,
achievement of approved recovery objectives or release GO.

## Separate processes and origins

| Surface | Settings | WSGI application | Existing routes reused |
| --- | --- | --- | --- |
| Customer | `jireh.runtime.restricted_settings` | `jireh.runtime.restricted_wsgi:application` | Customer portal and fixture-scoped financial handlers |
| Operator | `jireh.runtime.restricted_operator_settings` | `jireh.runtime.restricted_operator_wsgi:application` | Operations readback and explicitly configured fictional preparation |

Each process requires one exact, distinct HTTPS origin with a DNS hostname.
The hostname is also its WebAuthn RP ID and its sole allowed host. Ports, path
suffixes, wildcard hosts, IP origins, case aliases, and co-mounted origins are
rejected. No hostnames are supplied by the application. The customer router has
no operations endpoints; the operator router has no customer endpoints.

Sessions use separate PostgreSQL customer/operator tables and signing salts,
distinct `__Host-` cookies, Secure and HttpOnly,
SameSite=Lax, a 900-second cookie lifetime, and browser-close expiration. Cookies
have no Domain attribute and use Path=/; the profiles trust no forwarded scheme
or host headers and add no cross-origin CSRF trust. Existing signed director and
operator assertions, active grants, two-person checks, and inactive-only school
preparation remain required. The operator profile loads no financial keys.

Each login can use only its own session table. Neither HTTP login may read or
write the other table or the legacy `django_session` table. Migration 0031
creates the separate stores; existing legacy sessions are not copied into
either one. Changing to this profile therefore requires fresh sign-in.
The models/backends reuse Django 5.2's documented database session extension
points. Session data is excluded from encrypted recovery backups; restored
users sign in afresh. Separate cookie names alone do not provide database
isolation for session bearer identifiers.

## External configuration contract

Use an independently provisioned database and runtime login. All ordinary
runtime variables are required: `JIREH_ENABLE_RUNTIME=1`, `JIREH_SECRET_KEY`,
`JIREH_ALLOWED_HOSTS`, `JIREH_DB_NAME`, `JIREH_DB_USER`, `JIREH_DB_PASSWORD`,
`JIREH_DB_HOST`, and `JIREH_DB_SSLROOTCERT`; `JIREH_DB_PORT` defaults to 5432.
The PostgreSQL connection requires `sslmode=verify-full`. CA-file existence is
configuration evidence only; the target connection must verify its certificate.

| Variable | Required value or constraint |
| --- | --- |
| `JIREH_RESTRICTED_ACCEPTANCE` | Exact opt-in `FICTIONAL-DATA-ONLY` |
| `JIREH_RESTRICTED_CUSTOMER_ORIGIN` | Approved exact customer HTTPS origin |
| `JIREH_RESTRICTED_OPERATOR_ORIGIN` | Approved distinct operator HTTPS origin |
| `JIREH_ALLOWED_HOSTS` | This process's single origin hostname |
| `JIREH_MIGRATION_ROLE` | Explicit migration-role identifier |
| `JIREH_JOURNAL_ROLE` | Explicit protected-journal owner identifier |
| `JIREH_PROVISIONER_ROLE` | Explicit separate offline inactive-school provisioner login; its reviewed challenge boundary is required on both HTTP surfaces |
| `JIREH_RESTRICTED_FIXTURE_SCOPES` | Customer only: JSON list of 1–100 unique `[school UUID, household UUID, academic-year UUID]` triples; canonical, nonzero UUIDs |
| `JIREH_RESTRICTED_FIXTURES_FILE` | Customer only: external process-owned mode 0400/0600 JSON manifest, at most 4 MiB |
| `JIREH_QUESTIONNAIRE_KEY_FILE` | Customer only: external absolute path to a process-owned, mode 0400/0600, raw 32-byte key |
| `JIREH_DOCUMENT_KEY_FILE` | Customer only: separate external 32-byte key under the same ownership/mode rules |
| `JIREH_DOCUMENT_ROOT` | Customer only: existing external absolute process-owned directory, mode 0700; neither encryption key may be inside it |
| `JIREH_CLAMD_UNIX_SOCKET` | Customer only: existing local Unix socket; mutually exclusive with TCP variables |
| `JIREH_CLAMD_HOST`, `JIREH_CLAMD_PORT` | Customer only, if no Unix socket: explicit literal loopback IP and port |
| `JIREH_RESTRICTED_OPERATOR_IDS` | Operator only: JSON list of 2–20 distinct positive existing operator user IDs |
| `JIREH_RESTRICTED_PREPARATION` | Optional operator-only JSON object with exact `operator_id` and `candidate` keys; actor must be allowlisted |

The optional candidate uses the existing exact setup contract: `code`, `name`,
`timezone`, `idempotency_key`. The code must start with `synthetic-`; the time
zone must exist. No activation field is accepted. Without this variable, the
preparation action remains disabled. Supplying it does not bypass admission,
authenticated operator identity, signed proofs, or existing preparation rules.

The runtime, migration, and journal identifiers must be distinct explicit SQL
role names. CI/demo activation variables and the known `jireh_ci` test identity
are rejected. Do not use the disposable local PostgreSQL wrapper for this
profile. Required secrets, actual fixture scope IDs, certificate material,
operator IDs, and target locations must come from the authorized environment.
Keep separate secrets and runtime logins for the two processes.

The external fixture manifest requires these four keys:

```json
{
  "schema": "jireh-restricted-fixtures-v1",
  "submitted_aid": [],
  "saved_need": null,
  "legacy_income_review": false
}
```

Each submitted-assessment entry contains `fixture` from the existing
`fixture_json()` serializer and its exact `fixture_digest()` as `sha256`.
Use explicit fictional evidence, source versions and policy values. Missing,
expired or unverified input remains unresolved. The bounded manifest validates
scope, identifiers, structure and digests, then loads typed fixtures after
model initialization without database access. It freezes at startup; deliberate
external replacement requires a worker restart. Legacy income review requires
an explicit saved-need scenario and opt-in; it is not inferred from a new
assessment fixture. The fixed $250 demo offer remains separate.

The customer manifest accepts an optional `tax_wage` entry. Leave it absent or
`null` to keep the fictional tax workflow disabled. An enabled entry has a
`fixture` containing the typed fictional tax-income pack and `sha256` of its
canonical JSON. The pack must match the configured school, household, academic
year and exact application. After saving the applicable household declarations,
an authenticated family can download and upload the generated PDFs from its
existing documents page. The complete set is required for review of that draft.
Uploads use the configured ClamAV scanner and encrypted store. The director
review uses the scoped tax journal. Operator access stays unavailable.

Submitted fixtures may include more than two selected students when their saved
policy explicitly selects the version-2 per-student cost contract described in
[FIVE_BUCKET_ASSESSMENT_CONTRACT.md](FIVE_BUCKET_ASSESSMENT_CONTRACT.md).
Each selected child still needs explicit verified amounts and household allowance
coverage. Version 1 retains its original one-/two-student calculation. Apply
financial-aid migration 0024 and reinstall the reviewed SQL boundary before
admitting this source version: its two validator fingerprints differ. Downgrade
refuses retained V2 policy or assessment history; recover a matching encrypted
backup in an isolated target instead.

The restricted customer profile admits detailed V3 and geographic V4 policy
publication through the existing authorized journal operation, and encrypted
save/resume under the exact published school/year policy. Apply the current
migrations and reinstall the source-pinned SQL boundary before admitting this
profile: the policy validator, scope guard, and result validator have changed.
The mounted scope guard permits the protected journal operation but retains the
original geographic terms, school/year and effective-period checks. Detailed
current submission and scoped fictional residence-document collection use the
existing restricted customer profile and protected submission journal. The
fictional settlement must already be recorded by the trusted fixture worker;
HTTP roles receive no payment-event write authority. Unresolved independent
contributor evidence blocks submission through a scoped boolean journal
operation without disclosing private amounts or granting HTTP table reads.
Original-source fictional residence review uses a separately authorized, source-pinned
append operation and a separate fixed-schema receipt lookup. Both HTTP roles
remain denied raw receipt-table reads; the customer lookup checks current school
and reviewer authority, source revision, independence and contributor holds. The
operator role has no receipt access, and private contributor and tax tables
remain inaccessible.
The journal owner alone can append; the migration's immutable receipt guard
continues to enforce exact original document, actor, source and review digest.
The scoped tax journal accepts the configured fictional pack for the exact
original submission. A published geographic policy that explicitly selects the
reviewed reference-year tax treatment can use the live tax and residence
receipts for a preview or persisted assessment. The assessment journal checks
both receipts and holds cases with unresolved contributor evidence. Reinstall
the reviewed SQL boundary to admit the new assessment routine and result pin.
An optional `contributor_grants` array identifies private fictional evidence
an authorized director may review. Each entry binds a grant and user to the
school, household, academic year, application, declared member, questionnaire
revision and UTC expiration. The separate optional boolean
`contributor_collection` defaults to false and requires a nonempty validated
grant registry when true. Review-only manifests remain review-only.
Collection uses the existing independent contributor authentication and
encrypted profile service. The trusted application validates the manifest,
declared member and encrypted questionnaire/policy; fixed journal routines
serialize the relational case, require a current nonprivileged account,
unexpired grant context and current questionnaire revision, and bind every
stored row to its grant and policy. The journal does not independently
authenticate the filesystem manifest. Both HTTP roles retain raw private-table
denials. No private amount is added to the household record. The existing private
review permission admits the school-only case reconciliation decision after
every current configured disclosure has been verified. A positive decision
explicitly confirms already-included amounts; missing reports, unmatched
signed losses and private totals exceeding the household record remain held.
A correction decision never releases the hold. Reconciliation binds the
current questionnaire ciphertext and revision, policy digest, all current
private evidence and review receipt identities/digests, and the grant registry
and expiry. The journal independently verifies the relational basis; the
trusted application authenticates the manifest and encrypted amounts. The
family review digest includes only an opaque proof, requiring current review
and consent; neither HTTP role can read raw reconciliation records. Changes
in evidence, grant registry, review authority or an approved amendment keep
new assessment and award actions held; historical records remain immutable. The optional boolean `detailed_corrections` defaults to false.
When enabled, the scoped fictional customer profile may propose a detailed
correction, record renewed consent and request review, and apply an explicit
independent approval via the existing amendment journal. A correction is an
immutable successor of the original source, not a replacement for the original
submission, consent, or settlement. Historical reads, rejection and withdrawal
remain available when the flag is disabled. Corrected geographic sources do not
inherit the original residence, tax, assessment or award admission; the existing
holds remain until current-source evidence is established.
The optional boolean `geographic_awards` defaults to false and requires a
configured fictional tax pack and submitted-aid fixtures when true. Original
reference-tax assessments alone are admitted to the scoped geographic award
journal; the legacy journal continues denying V4. The trusted application
revalidates the sealed assessment and its exact receipt bindings; the database
independently verifies scope, current authority, receipt identities, unresolved
contributor holds, revision, award caps and shared school budget. No new
financial treatment or real award is authorized. Reinstall the source-pinned
SQL boundary before testing this feature on a target. Actual-login and target
acceptance are separate gates.

The customer storage factory reuses `LocalEncryptedClamdBackend` and
`ClamdInstreamScanner`, bounded at 10 MiB, their existing adapter default.
The fixed fictional upload limit remains 4096 bytes unless the private manifest
contains optional `supporting_documents` entries for the current annual
application. Each entry must contain exactly `school_id`, `household_id`,
`academic_year_id`, `application_id` (canonical UUIDs), `sha256` (lowercase
64 hexadecimal digits), and `byte_count` (positive integer up to 10 MiB).
Only operator-reviewed fictional PDFs matching these exact bytes are admitted;
there may be at most 100 entries across the manifest and no duplicate digest
for the same application. The existing 50-version lifetime cap remains.
These records use `FICTIONAL_SUPPORTING`; they do not satisfy required tax or
residence evidence. Repeated content with a different request key is rejected;
current review requires the original authorization. Historical submitted
readback remains bound to the stored immutable document metadata and bytes.
The larger backend bound preserves readback after manifest rotation. Confirm
actual scanner stream limits before hosted acceptance. This is not a live
upload policy, permission to upload real records, or production activation.
It does not generate encryption keys, create a temporary document root, or use
the fixed-fixture scanner. Exact fictional-PDF admission remains an input
restriction, not malware evidence. Scanner errors remain fail closed.

## Protected database transition boundary

`restricted_admission.protected_transition_readiness(config=...)` audits the
actual default connection against reviewed source pins, role privileges and
the complete relevant trigger inventory. Function bodies, signatures,
arguments, owners, security/search-path attributes and baseline guards must
match. Unexpected callable definer functions, raw protected writes, altered
or disabled triggers, owner/admin membership, schema creation and authority
writes block admission.

The intended role boundary is:

| Principal | Required boundary |
| --- | --- |
| Customer login | Non-owner; existing draft/document/session writes, protected-history SELECT and narrow transition EXECUTE; no raw protected snapshot, amendment, assessment, decision or audit writes |
| Operator login | Separate identity/session/preparation operations; no financial-table reads or customer transition EXECUTE |
| Journal owner | Separate non-login owner for protected objects and reviewed transition functions; no membership granted to the runtime; function execution must be explicitly scoped and PUBLIC execution revoked |
| Migration login | Separate controlled DDL session used for reviewed migrations and grants; never used by either application process |
| Fixture worker | Separate offline intake/payment writer; no HTTP application, financial keys or customer operation EXECUTE |
| Inactive-school provisioner | Separate offline login for two signed operator action proofs and an inactive fictional school; no raw school/receipt/action-intent writes or financial/session access |

The source package supplies fixed SQL functions and explicit column grants.
Python authorization, validation and encryption still run before each
operation. The function derives scope and writes the transition; the caller
checks readback. Snapshot, state and audit share the same connection and outer
transaction. No alternate credential or out-of-band commit is used.

Provision distinct customer/operator, fixture-worker, provisioner and migration
LOGIN roles, plus the journal NOLOGIN role, before installation. None may be superuser, create
roles/databases, replicate or bypass row security. Application tables belong
to the migration role. Revoke PUBLIC creation privileges and grant explicit
CONNECT/USAGE only. HTTP roles must not own objects or inherit owner roles.

PostgreSQL 16 requires migration membership in the journal role with
`INHERIT TRUE` and SET authority for ownership transfer. HTTP roles receive
no such membership. The installer temporarily grants journal schema CREATE
inside the installation transaction and revokes it before commit. It also
revokes migration-owner default PUBLIC function EXECUTE globally and within
the schema; schema-only defaults cannot remove global grants.

Using the migration credentials, verified TLS and
`DJANGO_SETTINGS_MODULE=jireh.runtime.settings`, run:

```sh
PYTHONPATH=src python -m django migrate --noinput
PYTHONPATH=src python -m jireh.runtime.restricted_install \
  --customer-role "$JIREH_CUSTOMER_ROLE" \
  --operator-role "$JIREH_OPERATOR_ROLE" \
  --journal-role "$JIREH_JOURNAL_ROLE" \
  --migration-role "$JIREH_MIGRATION_ROLE" \
  --fixture-role "$JIREH_FIXTURE_WORKER_ROLE" \
  --provisioner-role "$JIREH_PROVISIONER_ROLE"
```

The identifiers are actual provisioned role names. Installation validates the
current migration login, complete bundled migrations, ownership, columns and
PostgreSQL/TLS identity. It creates no roles, resources, keys or settlements.
Reinstall after a reviewed schema/source change before admitting workers.
The same transaction installs the offline provisioner functions and challenge
guard, then applies both offline-role ACLs. It creates no operator proof or
school. A separate real-login audit and authorized fictional command are still
required to demonstrate each offline workflow.

An action-bound setup challenge can be completed only by the configured
provisioner login. The operator HTTP login retains ordinary sign-in challenge
updates at READ COMMITTED isolation; its updates at other isolation levels are
refused. This prevents a stale snapshot from hiding a newly bound offline
action. The source-pinned volatile guard preserves the original challenge
immutability rule. The provisioner verifies the real signed assertions before
the final function atomically consumes both separate proofs and creates an
inactive school plus immutable receipt. HTTP admission checks the function
bodies, guard bindings and private execution ACLs; it refuses a missing or
altered boundary. Use [offline-fictional-provisioning.md](offline-fictional-provisioning.md)
for the exact private configuration and two-signer command sequence.

First-household redemption uses `jireh_restricted_redeem_household_v1` on the
customer's existing transaction. The operation verifies possession of both raw
64-character invitation and mailbox proofs by hashing them inside PostgreSQL;
readable stored digests cannot substitute for those proofs. It locks school,
account, household and both proofs, rechecks first-household/nonprivileged
eligibility after the account lock, and records the grant, consumption and audit
atomically. It requires READ COMMITTED isolation and a fresh expiry check.

The customer login has no direct grant INSERT, invitation/proof consumption
UPDATE or invitation-event INSERT. Reinstall the exact candidate's SQL and role
allowlist before starting its workers; admission refuses a missing operation or
restored forbidden privilege. Existing ID-only grant row locks remain available.
The HTTP attempt budget, independent proof-delivery requirement and mandatory
fresh family sign-in after redemption remain unchanged. Generic internal
redemption and recovery services retain their separately authorized execution
roles; those recovery routes are not mounted on this restricted profile.

These are operation and journal boundaries, not complete database row isolation
among application users. The change does not certify mailbox delivery,
institutional identity, target service-account isolation or production admission.

Use [offline_fictional_fixture_worker.md](offline_fictional_fixture_worker.md)
for the separate writer. It binds explicit scopes and actions, verifies its
actual login and exposes no settlement HTTP endpoint. Its immutable events
are fictional acceptance evidence; CompuWerx remains on HOLD.

## Packaged application server

The integrated release lock is the verified official universal wheel:

```text
gunicorn==27.0.1 --hash=sha256:378b26b9a38adcf4592f28828233c1716acc55e833ea06bf48719782efaa0d10
```

The release is non-yanked, supports Python 3.12, and requires no unconditional
additional dependency. The exact release lock was checked against
[PyPI release metadata](https://pypi.org/pypi/gunicorn/27.0.1/json) and the
[tagged project metadata](https://github.com/benoitc/gunicorn/blob/27.0.1/pyproject.toml).
The [official release notes](https://gunicorn.org/news/),
[settings reference](https://gunicorn.org/reference/settings/), and
[configuration precedence](https://gunicorn.org/configure/) document this server.

After offline installation with `--no-index --find-links`,
`--only-binary=:all:` and `--require-hashes` for both bundled requirements files,
run `pip check`. The explicit entry points are:

```sh
PYTHONPATH=src python -m jireh.runtime.restricted_server customer
PYTHONPATH=src python -m jireh.runtime.restricted_server operator
```

Run them as separate supervised processes with separate environments. Each
requires `JIREH_BIND` as one explicit literal IP address and port, plus external
absolute `JIREH_TLS_CERTFILE` and `JIREH_TLS_KEYFILE` paths. The private key must
be process-owned, mode 0400/0600, and load with the certificate without an
interactive password. No bind address, hostname, certificate, or key is invented.
The approved external origin must reach this direct-TLS listener on HTTPS port
443; any port mapping requires independent target verification.

The launcher enforces exactly Gunicorn 27.0.1, one sync worker, the Python HTTP
parser, direct TLS with minimum TLS 1.2, no forwarded-header trust, no control
socket, stderr error logs, and no access log. It explicitly selects its packaged
configuration module and rejects `GUNICORN_CMD_ARGS`. The TLS material-load
check does not establish certificate trust, hostname coverage, or endpoint
availability. Existing bounded application telemetry remains enabled. Capacity,
process supervision, certificate renewal, and restart recovery are target work.

The server and profiles are under `src/jireh`; the bundle includes this guide
and the worker guide. Gunicorn is included in the runtime dependency lock.
`runserver` and `wsgiref` are not deployment substitutes.

## Local integration and remaining target evidence

| Evidence | Current state |
| --- | --- |
| Separate retained PostgreSQL 16.16, TLS 1.3 verify-full, SCRAM, checksums/fsync and distinct roles | Observed locally; not Azure acceptance |
| Actual role audits, protected-write/operator-read denial, install/reinstall and default-function privilege denial | Observed on the retained database |
| Same-connection customer snapshot/state/audit rollback and HTTPS submission/retry/readback | Observed locally; final candidate source identity belongs in the release ledger |
| Encrypted document and draft persistence across process restart | Observed with external keys and retained objects; encrypted backup/isolated restore/restart passed for historical candidate 82e1301 in the [sprint ledger](https://github.com/Arete0920/Jirehfinancialaid/issues/45#issuecomment-7255667257); current-source retained readback remains separate |
| Real ClamAV clean-PDF, EICAR and outage behavior | Observed; complete signature readiness blocked by unavailable official main.cvd |
| Distinct customer/operator TLS and signed operator identity/preparation | Observed through canonical SNI/Host/Origin and explicit loopback mapping; public DNS/certificate issuance and institutional enrollment not established |
| Hash-locked Gunicorn startup | Actual server startup and --check-config passed |

The readiness probe authenticates one available scoped active document and
one scoped questionnaire; an empty database proves only configuration and
dependencies. It does not replace complete backup verification. Actual wrong
and missing content-key checks failed closed; correct-key restart restored
reads without failed-write residue. The original key files remain separate
from database and encrypted-object backups.

ClamAV 1.5.5 used real daily and bytecode signatures. The official main.cvd
download returned HTTP 429 with a November 29 cooldown; honor that limit.
Daily/bytecode operation and a clean test do not establish full signatures or
currency. No local probe may convert that external blocker into scanner GO.

Recovery must preserve submitted/payment/decision history using an encrypted
database/object backup, separate content and backup keys, matching source and
a fresh restore target. The
[approved operational policy](https://github.com/Arete0920/Jirehfinancialaid/issues/48#issuecomment-7259034010)
requires RPO at most 24 hours, RTO at most four hours, daily encrypted database
backups with 30-day backup retention, and monthly/pre-significant-release
recovery tests. Measure recoverable-point age and incident-to-restored service
time using the [existing execution addendum](https://github.com/Arete0920/Jirehfinancialaid/issues/48#issuecomment-7259184446).
Preserve earlier local measurements and historical policy-state receipts.
Actual target recovery, offsite custody and named responders remain separate
requirements; financial-document retention is not approved by the backup
retention decision. The ordinary
`verify_restricted_runtime.py` retains its closed zero-table-privilege meaning
and cannot certify this writable profile.

Record exact merged-source checks, operational and package evidence in
`PRODUCTION_READINESS.md`. Preserve all eleven local-versus-Azure gate
distinctions, unresolved commercial policy/authority/retention acceptance,
provider HOLD and human release approval. Local technical results do not
close those conditions.
