# Offline fictional fixture worker

This command prepares explicit fictional intake episodes and payment evidence
for the separately provisioned acceptance database. It imports the ordinary
closed runtime settings and mounts no URL, WSGI, or ASGI application. It does
not admit the financial profile, read financial encryption keys, contact a
payment provider, or automatically settle an attempt.

## Configuration

Use a separate process environment containing the ordinary closed runtime
configuration: `JIREH_ENABLE_RUNTIME=1`, `JIREH_SECRET_KEY`,
`JIREH_ALLOWED_HOSTS`, `JIREH_DB_NAME`, `JIREH_DB_USER`, `JIREH_DB_PASSWORD`,
`JIREH_DB_HOST`, optional `JIREH_DB_PORT`, and `JIREH_DB_SSLROOTCERT`.
The ordinary Django secret is still required; it is not a financial encryption
key. The existing runtime configuration still validates the supplied hosts,
but the worker exposes no HTTP surface and sets `ALLOWED_HOSTS=[]`.

Supply these additional values explicitly:

| Variable | Required value |
| --- | --- |
| `DJANGO_SETTINGS_MODULE` | `jireh.runtime.fixture_worker_settings` |
| `JIREH_FIXTURE_WORKER` | `FICTIONAL-DATA-ONLY` |
| `JIREH_FIXTURE_WORKER_ROLE` | Dedicated existing LOGIN role, equal to `JIREH_DB_USER` |
| `JIREH_CUSTOMER_ROLE` | Existing customer HTTP role name |
| `JIREH_OPERATOR_ROLE` | Existing operator HTTP role name |
| `JIREH_MIGRATION_ROLE` | Existing migration role name; no migration credentials |
| `JIREH_JOURNAL_ROLE` | Existing NOLOGIN guard/function owner name; no owner credentials |
| `JIREH_FIXTURE_WORKER_SCOPES_FILE` | Absolute external process-owned file, mode `0400` or `0600` |

All five role names must differ. CI/demo activation, restricted HTTP activation,
financial key files, and document storage configuration are rejected. No role,
host, credential, scope, window time, or action identity is invented by the
command.

The scope file has exactly this shape, using actual approved fixture UUIDs in
school, household, academic-year order:

```json
{
  "schema": "jireh-offline-fixture-worker-v1",
  "scopes": [
    ["<school UUID>", "<household UUID>", "<academic-year UUID>"]
  ]
}
```

The placeholders above must be replaced with canonical nonzero UUID strings.
The file permits 1–100 unique triples, has a 16 KiB size limit, and is frozen
at process startup. Duplicate JSON keys, symlinks, broad file permissions,
source-tree paths, wildcards, and extra fields are refused.

## Separate worker ACL installation

The pure builder below returns SQL without connecting or executing anything:

```python
from jireh.runtime.restricted_sql.fixture_worker_grants import acl_statements

statements = acl_statements(
    fixture_role=fixture_role,
    customer_role=customer_role,
    operator_role=operator_role,
    journal_role=journal_role,
    migration_role=migration_role,
)
```

The database owner runs the reviewed statements in its installation transaction
after the existing restricted guard installer. The worker never receives those
credentials. This builder clears only the worker's direct table/column/function
ACLs and grants its exact policy; it does not change HTTP maps, PUBLIC grants,
memberships, ownership, databases, sequences, or roles.

| Relation | Worker access |
| --- | --- |
| School | Current ORM metadata SELECT; `UPDATE(updated_at)` for row locking |
| AcademicYear | `SELECT(id, school_id)` |
| Household | `SELECT(id, school_id)` |
| AidApplication | Current ORM metadata SELECT; `UPDATE(updated_at)` for row locking |
| SyntheticPendingPayment | Current ORM metadata SELECT |
| SyntheticConsentReceipt | Current ORM metadata SELECT |
| SyntheticPrepaymentHandoff | Current ORM metadata SELECT |
| SyntheticPaymentEvent | Exact current columns SELECT and INSERT |
| SyntheticIntakeWindow | Exact current columns SELECT and INSERT |

All SELECT/INSERT/UPDATE grants name columns explicitly. There are no DELETE,
TRUNCATE, REFERENCES, TRIGGER, sequence, auth-table, encrypted evidence,
application-status UPDATE, or privileged operation EXECUTE grants.

Before each write, on the same default connection and transaction, the command
checks PostgreSQL 16, `sslmode=verify-full`, the configured CA/host/database,
actual TLS, exact current/session LOGIN role, absence of administrative flags,
role memberships, ownership, schema CREATE, and trigger-bypass privileges.
It checks every non-system relation for missing or extra grants and rejects
executable SECURITY DEFINER routines in any usable non-system schema. The two
existing write guards must match reviewed bundled bodies, owners, fixed search
paths, execution ACLs, and the exact enabled trigger inventory.

The private file scopes the trusted command. The dedicated offline login has
the two listed raw INSERT capabilities, constrained by existing relational
guards; this is not a claim of database-enforced per-household scope. Keep that
login separate from HTTP processes and from untrusted callers.

## Explicit commands

Set the environment above using the provisioned values. The following shell
variables represent reviewed fixture identifiers and values, not defaults.

Append one intake episode:

```sh
python -m jireh.runtime.fixture_worker intake \
  --school-id "$SCHOOL_ID" \
  --household-id "$HOUSEHOLD_ID" \
  --academic-year-id "$ACADEMIC_YEAR_ID" \
  --window-id "$WINDOW_ID" \
  --version "$WINDOW_VERSION" \
  --opens-at "$WINDOW_OPENS_AT" \
  --closes-at "$WINDOW_CLOSES_AT"
```

Times must be explicit UTC ISO-8601 values including seconds, ending in `Z` or
`+00:00`; closing must follow opening. Version must be the next immutable
episode. An existing identical window UUID/version/times is an exact retry;
conflicting content is refused. The existing model defines intake per school
year. The household UUID authorizes a declared fictional scope; it does not
make the intake window household-specific.

Record one settlement:

```sh
python -m jireh.runtime.fixture_worker payment \
  --school-id "$SCHOOL_ID" \
  --household-id "$HOUSEHOLD_ID" \
  --academic-year-id "$ACADEMIC_YEAR_ID" \
  --attempt-id "$ATTEMPT_ID" \
  --event-key "$EVENT_KEY" \
  --kind SETTLED \
  --amount-cents "$AMOUNT_CENTS" \
  --currency "$CURRENCY"
```

For a reversal, supply `--kind REVERSED` and
`--original-event-id "$ORIGINAL_EVENT_ID"`. `event_key` retains the existing
action/idempotency contract; the existing service generates the event row UUID.
Amount and currency are always explicit. The existing writer intentionally
retains late or incorrect evidence for reconciliation; this command does not
convert it into an eligible payment or open another attempt.

The write uses the existing `record_fictional_payment_event`, ordinary model
`full_clean`, and PostgreSQL guards. Only this writer and the payment model's
scope predicate accept the audited transaction-local permit. Financial reads,
reconciliation, and HTTP admission remain closed under worker settings.

Success prints the persisted operation and row UUID, plus `event_key` for a
payment. Errors print `fictional_fixture_worker_unavailable` and exit with code
2 without exposing driver SQL or credentials. Transaction failures roll back;
the permit is cleared before leaving the operation.

## Verification boundary

Offline configuration, ACL, mocked catalog, permit, and command tests prepare
the interface; they do not prove a persistent PostgreSQL worker run. The actual
dedicated role must still execute both operations, exact retries, conflict and
scope denials, outage/rollback cases, and guard/ACL rejection probes on the
provisioned acceptance database. That evidence belongs to the integration
owner. This worker makes no deployment or payment-provider readiness claim.
