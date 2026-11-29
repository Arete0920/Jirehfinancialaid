# Standalone Jireh production readiness — NO-GO

## November 29 release reconciliation — integrated questionnaire and approved operations

The latest protected application change is
[PR #197](https://github.com/Arete0920/Jirehfinancialaid/pull/197), merged as
`3a6a79640b4778a64b1f0e1d521ac4495be7df0d`, tree
`ca14d594535b6e720586713df81ee41263a72ce9`.
[PR #196](https://github.com/Arete0920/Jirehfinancialaid/pull/196) previously
pinned customer questionnaire saves and financial-answer corrections to the
published school policy. PR #197 adds encrypted, versioned declarations for
the existing server-issued household members and preserves their policy,
financial attribution and historical student-link identities. Declaration
flags confer no access rights. Existing raw/v1/v2 snapshots remain readable;
declaration-bearing snapshots use the authenticated v3 envelope. Neither
change adds a migration, dependency or activation setting.

All six checks on application commit `3a6a796` passed. The
[foundation run](https://github.com/Arete0920/Jirehfinancialaid/actions/runs/46318602915)
completed 924 PostgreSQL tests with no skips, 924 SQLite tests with 113
PostgreSQL-only skips, and 399 contract tests. All 15 new declaration
regressions passed on both databases. The
[extracted-source Chromium run](https://github.com/Arete0920/Jirehfinancialaid/actions/runs/46318602985)
passed both financial and both operator journeys, including the 320-pixel
questionnaire layout assertion. The
[presentation run](https://github.com/Arete0920/Jirehfinancialaid/actions/runs/46318602917)
and SonarCloud quality gate also passed. These are exact-commit CI results;
they do not certify the retained acceptance environment.

The existing
[43-obligation P1–P6 ledger](https://github.com/Arete0920/Jirehfinancialaid/issues/45#issuecomment-7255667257)
remains the sprint checklist. P1–P3 are integrated within their recorded
fictional scope. Financial-answer corrections preserve the submitted child
and document references; broader amendment types and dynamic household-member
creation/removal are separate product scope. Earlier retained runtime,
recovery and package observations retain their original source identities.
The path-filtered bundle and dependency workflows did not run for `3a6a796`.
P6 closure therefore requires package, dependency and extracted-installation
evidence for the final protected-main SHA, plus explicit disposition of the
current-source retained readback. A successful source archive or disposable
browser journey cannot substitute for that retained readback.

The
[November 29 owner decision](https://github.com/Arete0920/Jirehfinancialaid/issues/48#issuecomment-7259034010)
approves RPO at most 24 hours, RTO at most four hours, daily encrypted database
backups with 30-day backup retention, and recovery testing monthly and before
significant releases. It also approves immediate critical security
notifications, database availability monitoring every five minutes, Arete
Advisory Group incident authority, and least-privilege/default-deny production
access. **P5.4 objective approval is resolved; measurement against those
objectives on the target remains NOT TESTED.** Preserve historical recovery
receipts, including their original `rpo_rto_approved=false` values. They
record the policy state and measurements at the time of those rehearsals.

Use the existing
[November 30 execution addendum](https://github.com/Arete0920/Jirehfinancialaid/issues/48#issuecomment-7259184446)
to verify target backup settings, recoverable-point age, incident-to-restored
service time, alert dispatch and actual receipt. Named primary/backup
responders, notification destinations, target/offsite backup and key custody,
and financial-document retention/privacy approval remain unresolved. Backup
retention approval does not approve financial-document deletion. No numeric
critical-notification delivery SLA is inferred from "immediate."

**Independent-candidate acceptance remains BLOCKED; commercial release remains
NO-GO.** Full official scanner-signature availability and the result of the
existing scanner continuation remain unreconciled. All eleven target gates
remain NOT TESTED. Azure and CompuWerx retain their separate authorization
sequence; scheduling does not complete acceptance. The annual $55 obligation,
authoritative settlement before final submission, fictional-only intake and
inactive-school boundaries remain unchanged. This section reconciles source
and owner decisions; the dated sections below retain their historical context.

## November 29 continuation — private first-household redemption

The previous exact-main candidate is `5fab908aca7e33b7b3aaffde6a4210d3a11a4314`
from protected PR #194. Its eight passing checks, exact offline package and
retained upgrade/readback are recorded in
[issue #45](https://github.com/Arete0920/Jirehfinancialaid/issues/45#issuecomment-7257075800).
Full official scanner readiness remains blocked under the recorded publisher
cooldown; the scheduled continuation is separate from this source change.

An actual customer-login regression reproduced the documented initial-grant
permission gap: direct household-access INSERT succeeded without either opaque
proof. The disposable test rolled it back. This change removes direct customer
grant creation, proof consumption and invitation-event insertion. One private,
source-pinned operation verifies both raw proofs inside PostgreSQL and performs
the scoped first grant, both consumptions and audit in the caller's transaction.
Account locking and a separate fresh eligibility query serialize first grants
across schools; unsupported isolation levels are refused. Stored proof digests
are readable metadata, not credentials accepted by the operation.

All 13 focused PostgreSQL cases pass using a separate actual customer login:
raw-write denial, dual-proof commit/replay, account and scope restrictions,
expired/revoked proofs, unsupported isolation, retained attempt charging, audit
rollback, concurrent first grants and expiry after a lock wait. A test-connection
preparation mismatch was diagnosed and corrected to match the pinned Django
backend; the privilege assertions were preserved. Independent source review
found no unresolved implementation blocker. Required CI, actual restricted-runtime
onboarding and protected delivery remain pending at this preparation point;
issue #45 must record their observed outcomes before this continuation is called
delivered. No schema migration or new dependency is introduced; reinstall the
exact SQL/ACL boundary before worker admission. Existing generic internal
services and the accepted presentation are preserved.

Commercial status remains **NO-GO**. This closes one authority-write path; it
does not establish complete database row isolation, real mailbox delivery,
institutional authority, target OS/secret isolation or any hosted gate. Scanner,
policy/retention, recovery/responders and separate Azure/CompuWerx acceptance
conditions remain visible and unchanged.

## November 29 continuation — explicit costs for larger households

The preceding retained candidate is protected main
`82e1301cd486b668b8eacbd9afbff313c34188f5` from PR #193. Its exact-main checks,
offline package, encrypted recovery and remaining conditions are recorded in
[issue #45](https://github.com/Arete0920/Jirehfinancialaid/issues/45#issuecomment-7255667257).
The subsequent [withdrawal/release rehearsal](https://github.com/Arete0920/Jirehfinancialaid/issues/45#issuecomment-7256528361)
used an isolated restored database and preserved the original candidate records.
These remain evidence for that source; they do not certify this change.

The remaining two-student assessment limit is addressed through an explicit V2
school policy. Every selected student needs verified discount and need amounts;
the application does not extend the old sibling percentage to larger households.
V1 history retains its saved arithmetic. Unsupported current policies now show a
specific requirement in family/director readback and suppress the unusable
assessment action. The original submitted evidence, payment obligation, scoped
authority and budget transaction remain intact.

Migration 0024 updates the policy/result guards; the restricted installer pins
those exact bodies. Reverse migration locks both history tables and refuses V2
records before replacing validation. An independent reviewer identified and
verified fixes for valid zero tuition and concurrent insertion during downgrade.
The three-student acceptance journey reuses the existing HTTPS/Chromium harness;
the established presentation is retained.

At preparation, 26 service, reader and integrity cases passed on PostgreSQL 16,
including raw-write denials and competing-writer downgrade protection; 15 SQL
source/installer checks passed, and model/migration agreement passed. The focused
pure calculations and HTTP/configuration checks also passed. Required integrated
CI, the changed Chromium journey, protected merge, retained-runtime migration
verification and a replacement exact-main package remain pending. Issue #45 must
record their observed outcomes before this continuation is called delivered.

**Commercial status remains NO-GO.** Full official scanner-catalogue availability
remains blocked by the publisher cooldown. Live methodology, policy/retention,
institutional authority, responders/recovery objectives, target acceptance and
human release authorization remain separate. Azure and CompuWerx remain held.

## November 29 sprint — persistent restricted runtime integration

**Commercial status remains NO-GO.** Priorities 1–3 are integrated through
protected PRs #189–#191. The subsequent browser synchronization fix,
[PR #192](https://github.com/Arete0920/Jirehfinancialaid/pull/192), merged as
`6ced577043f8bf15b6c09b73c70de607eb884730`. All six checks on that exact main
commit passed: [Python, Django and PostgreSQL](https://github.com/Arete0920/Jirehfinancialaid/actions/runs/46253997506),
[the changed Chromium journey](https://github.com/Arete0920/Jirehfinancialaid/actions/runs/46253997509),
SonarCloud and [presentation](https://github.com/Arete0920/Jirehfinancialaid/actions/runs/46253997585).
The preceding main browser run failed on a logout/navigation race; the fix waits
for the observed signed-out screen. It does not remove a required assertion.
Issue #45 records both the failure and the replacement exact-main evidence.

Priority 4 adds explicit customer and operator acceptance profiles on retained
PostgreSQL 16 with verified TLS, external encryption keys and objects, real
ClamAV wiring, separate database logins and hash-locked Gunicorn. Every request
checks its configured profile and actual catalog boundary. Fixed, reviewed SQL
transitions preserve the Python authorization/validation and the same outer
transaction while denying raw protected-history writes to the customer login.
The separate offline fixture worker supplies explicit intake/payment fixtures;
it exposes no HTTP application or commercial payment capability.

Independent review found that shared `django_session` access exposed bearer
identifiers across the two HTTP roles. Migration 0031 and separate Django
session backends now use distinct tables and signing contexts. Each runtime
role can access only its own store; neither can access the default store.
Existing sessions are not copied. Restored users must sign in afresh.

| Evidence / requirement | Observed status |
| --- | --- |
| Retained database and application server | Local PostgreSQL 16.16 with SCRAM, TLS 1.3 verify-full, checksums/fsync, distinct migration/customer/operator/journal roles, and actual Gunicorn TLS processes. This is isolated fictional acceptance, not Azure. |
| Actual role and transition boundary | Customer protected-history/authority writes and operator financial reads denied. The exact 71-table inventory, reviewed functions and grants were installed and reinstalled. Snapshot/state/audit forced rollback left no partial submission. |
| Session isolation | Both actual runtime logins completed their own Django session lifecycle. All 16 counterpart/default read, insert, update and delete probes were denied; synthetic sentinels were unchanged and removed. Fresh family, signed director and signed operator authentication passed. |
| Retained changed user journey | Over HTTPS: encrypted questionnaire/document save and restart; review/consent/pending attempt; dedicated offline settlement; final submission and exact/conflicting retry; separately reviewed version-2 correction; all-five-bucket assessment; separate fictional $100 NEED decision. Original/effective evidence and family/director/school totals agree after reload. |
| Catalog drift | Extra or disabled payment guards, database CREATE privileges and reverse HTTP-to-fixture-role membership caused the required refusals. Every bounded fault was removed and the actual-role baseline passed again. |
| Access and invitation lifecycle | Wrong host, origin, school and suspended-account requests were denied without changing financial/grant history. A separately created fictional invitee redeemed independent invitation/mailbox proofs over HTTPS, read the retained case, and lost existing/new-session access after offline revocation of only the new grant. The primary family's grant, consent, case and last-login evidence remained unchanged. This does not establish real mailbox delivery or institutional identity. |
| Offline inactive provisioning | The separate sixth login passed its catalog and ten raw-access refusals. Actual two-connection probes denied bound-challenge mutation in both READ COMMITTED orderings and older REPEATABLE READ/SERIALIZABLE snapshots. Two real signed fictional assertions then completed; a forced post-write failure rolled back the school, receipt and both consumptions together. The successful command created one inactive school/receipt; exact retry agreed and conflicting proofs were refused. Both freshly signed operators then read the same receipt-linked registry row over HTTPS; owner-only preparation detail and closed activation routes were verified, with authority/grants/financial history unchanged. |
| Dependency failures | Real scanner outage refused document writes and readiness while preserving authorized historical reads. Missing/wrong encryption keys failed closed; correct-key restart restored reads without failed-write residue. |
| Scanner completeness | **BLOCKED:** real ClamAV 1.5.5 clean-PDF/EICAR/outage checks passed using official daily/bytecode databases. Official main.cvd download returned HTTP 429 with a cooldown. These results do not establish full signature availability or currency. |
| Operational recovery and exact final package | Remain open until backup/restore/restart and extracted installation identify the final clean merged source. Local working-tree observations are integration evidence, not final-main certification. |
| Protected delivery of this runtime change | Independent source review is closed. The focused Django run completed 64 cases: 62 passed and two PostgreSQL-only cases skipped. Model/migration agreement passed. Profile/provisioner/server contracts passed; the dependency inventory expectation was updated for the verified Gunicorn lock and the 11 affected dependency/bundle tests passed. Required PR checks, protected merge and exact-main results must be recorded in issue #45 before Priority 4 is called delivered. |
| Azure, CompuWerx and commercial release | Remain held. No cloud mutation, provider integration, live settlement, real-school activation or commercial award authorization. |

See [RESTRICTED_ACCEPTANCE_RUNTIME.md](RESTRICTED_ACCEPTANCE_RUNTIME.md) for
configuration, installation, role boundaries and the limits of local results.
The customer database login retains the existing initial household-grant
INSERT needed by invitation redemption; this is not complete row isolation
or proof against arbitrary grant insertion by a database-credential holder.
Institutional identity enrollment, named responders, approved recovery
objectives, full scanner readiness, live policy/retention acceptance and human
release approval remain separate requirements. All eleven target gates retain
their local-versus-Azure distinction. Older sprint sections below preserve the
evidence and pending conditions as they stood when each change was prepared;
the current section and newer issue evidence govern present status.

## November 29 sprint — submitted assessment and school decisions

**Commercial status remains NO-GO.** Priority 2 was delivered through protected
[PR #190](https://github.com/Arete0920/Jirehfinancialaid/pull/190), merged as
`77ca085f9781fc3fa3ef468ef18466d681679b88`. All eight exact-main checks passed,
including [PostgreSQL and Django](https://github.com/Arete0920/Jirehfinancialaid/actions/runs/46249788129),
the [submission/correction Chromium journey](https://github.com/Arete0920/Jirehfinancialaid/actions/runs/46249788100),
SonarCloud and the [checkpoint bundle](https://github.com/Arete0920/Jirehfinancialaid/actions/runs/46249788148).
Issue #45 records the exact-main result. This is not the final sprint package.

Priority 3 binds each assessment to an immutable submitted version, an explicit
school/year policy revision and its pinned school plan. Need uses the existing
regional calculation against frozen financial answers. The other four buckets
use explicitly registered fictional evidence. Every bucket requires its stated
rule, provenance, freshness and cap; missing, ineligible, unverified, stale and
valid zero remain distinct. An unresolved bucket withholds recommendations.
Displayed fixture identity, revision and content digest must still match when
a new assessment is recorded. Accepted retries and historical replay use the
authenticated captured evidence, including the verifier authority accepted at
that time. Revoking authority blocks new actions without erasing valid history.

Separate named permissions govern policy configuration, assessment and student
decisions. An active school director grant alone is insufficient, and a member
of the applicant household cannot assess or decide their own case. Persisted
student/bucket decisions and adjustments are separate from recommendations and
the existing fixed $250 presentation offer. Their required audit and allocation
are atomic. School/year serialization protects shared budget, tuition, stacking
and student/household limits; family, officer and totals readers use the same
latest-slot projection. Amendments and withdrawal retain prior commitments
until an explicitly permitted reviewed zero adjustment releases them.

Migration 0023 protects scope, source/policy linkage, chronological revisions,
immutable evidence, budget limits and required decision audit in PostgreSQL.
The application authenticates and replays encrypted assessment evidence;
database-owner insertion is not evidence of verified financial input. The
restricted runtime must deny direct journal writes and use reviewed transition
functions before writable deployment is admitted.

| Evidence / requirement | Observed status |
| --- | --- |
| Focused service checks | 33 SQLite tests: 26 passed and 7 PostgreSQL-only cases skipped. Includes all five bucket states, stale fixture content/revision, verifier authority, accepted retry/history after revocation, encrypted evidence replay and recoverable calculation failures. |
| PostgreSQL integrity and concurrency | 43 distinct focused cases passed across scoped PostgreSQL 16.16 runs: 41 integrated service/reader cases, a real cross-school verifier deadlock followed by a new-transaction retry, and signed-route rollback/retry exhaustion. Required protected CI remains pending. |
| Independent review | Fixture content/version binding, verifier authority, historical retry, year scoping, calculation errors and cross-school deadlock handling reviewed and corrected. Signed assessment retries enclose both session checks and the complete atomic action; three aborted attempts return a recoverable 409 without a retained assessment. |
| Readers and changed Chromium journey | Eight focused HTTP cases passed, plus the signed retry/rollback case on PostgreSQL and SQLite. The existing browser journey now continues from approved correction through submitted assessment, a separately recorded student/bucket decision and matching family/case/school totals. The browser fixture helper passed; required integrated Chromium execution remains pending. |
| Explicit policy limits | Fictional coefficients and evidence are isolated acceptance inputs. Commercial eligibility, freshness, caps and decision authority remain unapproved. The reused household-cost contract supports one or two selected students; larger-household assessment requires an approved allocation/discount contract. Application and submission retain their existing multi-child scope. |
| Persistent runtime, recovery and exact final package | Priorities 4–6 remain open. A passing disposable test database does not establish these results. |
| Azure, CompuWerx and commercial release | Held under the existing authorization sequence. No provider contact, live settlement, cloud mutation or real-school activation. |

Reverse migration refuses to delete retained policy, assessment or decision
history on every supported backend. Protected merge, independent review and
exact-main check evidence must be recorded before this priority is delivered.

## November 29 sprint — reviewed corrections and withdrawal

**Commercial status remains NO-GO.** Priority 1 was delivered through protected
[PR #189](https://github.com/Arete0920/Jirehfinancialaid/pull/189), merged as
`8062b58ff66956f5ef0a0131d809a395b8e03f8f`. All eight exact-main check contexts
succeeded: [foundation](https://github.com/Arete0920/Jirehfinancialaid/actions/runs/46247577005),
[changed Chromium journey](https://github.com/Arete0920/Jirehfinancialaid/actions/runs/46247577026),
SonarCloud, presentation, dependency evidence and
[the exact-commit bundle](https://github.com/Arete0920/Jirehfinancialaid/actions/runs/46247577009).
That bundle is a P1 checkpoint, not the final integrated sprint package.

Priority 2 adds an isolated fictional correction and withdrawal workflow.
New financial answers require collection consent, an encrypted immutable
proposal, review of that exact proposal, fresh use/accuracy affirmations and an
encrypted request reason. A separate named amendment-review permission and
active school director grant are required for approval or rejection; a
requester cannot approve their own request. Approval creates the next effective
version. Original submission, settlement, fee obligation and earlier decisions
remain unchanged. Reviewed withdrawal is terminal and does not refund or erase
records. Financial answers can be corrected; submitted children and document
versions remain fixed in this workflow.

Current family, director and assessment readers use the effective version and
expose it separately from the original questionnaire revision. Original and
historical versions remain readable under current scope authorization, even
when new amendment actions are disabled. Historical need decisions keep their
original version linkage. New submitted award decisions remain Priority 3.

Migration 0022 guards amendment scope, authority, immutable history, consent,
chronology and consecutive approved versions in PostgreSQL. Collection-consent
withdrawal stops pending and future corrections under that receipt while
preserving earlier approved versions. The UI accepts only explicit affirmative
values, shows contributor attribution, and requires CSRF-protected review.

| Evidence / requirement | Observed status |
| --- | --- |
| Focused service and reader checks | SQLite service, consent, authorization, historical/effective readback and UI regressions passed; 30 focused reader/session tests passed. Exact-candidate CI results remain required in issue #45. |
| PostgreSQL integrity and concurrency | Final focused review/service/session run: 24 tests passed on PostgreSQL 16.16, including exact/conflicting concurrent approval, raw mutation refusal, scoped authority and backdated evidence/consent refusal. The preceding service/readback cases also ran without product failures; two incorrect module labels in that command were corrected in this successful run. Final integrated CI remains required. |
| Independent review | Consent coercion, prospective withdrawal, evidence chronology, direct-model authorization and contributor visibility findings corrected; execution results remain separate evidence. |
| Changed Chromium journey | Existing journey extended through family correction, separately authorized approval and original/effective reload. CI execution required before delivery. |
| Submitted five-bucket assessment and authorized decisions | Priority 3 remains open; no commercial policy values or award authority are inferred. |
| Persistent restricted runtime and operational rehearsal | Priorities 4–5 remain open. Local disposable database checks do not establish deployed persistence. |
| Azure, CompuWerx and commercial approval | Remain held under the existing owner sequence. |

Reverse migration refuses to discard amendment history. Recovery must use a
retained encrypted backup in an isolated environment, not destructive schema
rollback. Protected merge and exact-main results for this change must be
recorded in issue #45 before Priority 2 is called delivered.

## November 29 sprint — immutable submission integration

**Commercial status remains NO-GO.** The current change implements Priority 1
of the owner-authorized standalone fictional-data sprint. It is based on main
`e0a6139185ca65b69077b140c67a660d494d20e8` (PR #188). Protected merge and exact-main
checks must be recorded in issue #45 before this work is called delivered.

The isolated financial acceptance profile now has an explicit final submission
action. It requires the existing exact-review consent, the one USD 5,500-cent
annual school/household obligation, a uniquely reconciled server-recorded
fictional settlement, and the current immutable intake episode. It atomically
stores encrypted answers and the frozen child/document/question manifest, the
review and consent references, settlement, action identity, actor, school-plan
reference, timestamp, and required audit before changing the application to
SUBMITTED. There is no browser settlement writer or live processor adapter.

Migration 0021 adds PostgreSQL relationship, lifecycle, immutable-evidence and
commit guards. Evidence mutations serialize against submission. Reopening
intake cannot revive an expired attempt. Household grant status changes advance
a database-managed consent epoch; the upgrade also repairs old epochs whose
transition history invalidated an open receipt, preserving the receipt itself.
Reversal, duplicate settlement or revoked consent blocks submission/retry.
Authorized historical reads remain independent of intake and creation flags.

Family, director and document readers preserve the original submitted record.
Draft mutations remain unavailable after submission; draft workload counts
exclude submitted cases. Existing historical fictional need decisions remain
linked to their original handoff and evidence. New decisions on submitted
versions, amendments and withdrawal review are the subsequent sprint priorities.
The fixed $250 presentation offer remains a separate rehearsal.

| Evidence / requirement | Observed status |
| --- | --- |
| Existing baseline | Six exact-main checks were successful at the source baseline; unchanged presentation approval is preserved. |
| Financial contract suite | 258 tests passed locally on Python 3.12.14. |
| Focused PostgreSQL 16.16 submission, readers, settlement and authenticated portal checks | 64 tests passed, including concurrent exact/conflicting submits, edit versus submit, raw SQL refusal, snapshot/audit rollback and receipt readback. |
| Final upgrade-repair regression and integrated mandatory suites | Pending final candidate runs; record results and exact commit in issue #45. |
| Independent review | Transaction races, grant lifecycle, current-user authorization, document lock order and evidence-error responses reviewed and corrected. Required execution evidence remains separate. |
| Changed Chromium journey | Extended existing family/director journey through trusted fixture settlement and submitted readback; required CI execution pending. Local pinned browser download was denied, and no executable was available. |
| Persistent restricted runtime, real scanner, deployment roles and recovery | Separate Priority 4–5 work; disposable PostgreSQL results do not satisfy these requirements. |
| Amendment and submitted award workflow | Priorities 2–3 remain open. |
| Azure, CompuWerx, live policy and commercial release | Held under the existing owner sequence; no new authorization or activation. |

The application validates encrypted evidence with an external key. PostgreSQL
protects its references and immutability; it cannot authenticate AES-GCM without
that key. Restricted runtime-role proof must prevent arbitrary snapshot and
journal insertion before writable deployment can be accepted. Reverse migration
refuses to discard intake or submitted history; recovery from retained encrypted
backups must be rehearsed separately.


**Status:** NO-GO. **Scope:** `Arete0920/Jirehfinancialaid`, not CROWN.
**Verified protected-main application checkpoint (2026-11-26 Eastern):**
[`f94d41d120be3efb0880086d0263f66684a26c78`](https://github.com/Arete0920/Jirehfinancialaid/commit/f94d41d120be3efb0880086d0263f66684a26c78), merged
[#169](https://github.com/Arete0920/Jirehfinancialaid/pull/169) — six completed successful check contexts:
Python contracts (240/240), Django (684 executed, 622 passed, 62 skipped),
disposable PostgreSQL 16 (684/684), extracted-source Chromium, SonarCloud and
repository presentation. See [foundation 45861933158](https://github.com/Arete0920/Jirehfinancialaid/actions/runs/45861933158),
[browser 45861933019](https://github.com/Arete0920/Jirehfinancialaid/actions/runs/45861933019)
and [presentation 45861933110](https://github.com/Arete0920/Jirehfinancialaid/actions/runs/45861933110).

The local presenter now navigates to the existing family and director financial
workspace using the existing fictional persona session. The expanded script
is an alternative to the fixed $250 rehearsal. The local operator registry
remains read-only; the signed HTTPS acceptance profiles remain separate.
No production route, database migration, authentication bypass or financial
engine was introduced. The exact-main [browser evidence 15137304870](https://github.com/Arete0920/Jirehfinancialaid/actions/runs/45861933019/artifacts/15137304870)
has ZIP SHA-256 `d42aff1ea40b356dffa47442a6ab0063bb31e76d86ca0963cde123aa5dcfd49f`,
28 entries, source tree `e95c29e9d10e32a81503f0d8add852ed9761fa75`,
260 tracked source hashes, and source tar SHA-256
`3534c43185f4197b87a8e5bf8cdff4bbf191a6eca77b4c1e964324336bcee610`.
The archive digest and manifest were checked independently. Screenshot previews
and sampled video frames were reviewed; full presentation and owner sign-off
remain outstanding.

[#168](https://github.com/Arete0920/Jirehfinancialaid/pull/168) integrated coordinated release
triggers. At the preceding protected-main commit
`093edf69c785f8eacf5eced5ae9f7d3b7b6ecb70`, all eight checks succeeded,
including [offline package 15138061109](https://github.com/Arete0920/Jirehfinancialaid/actions/runs/45859792201/artifacts/15138061109)
and [dependency evidence 15138106071](https://github.com/Arete0920/Jirehfinancialaid/actions/runs/45859792219/artifacts/15138106071).
The latter reported 12 inspected pins, zero public OSV matches and no missing
or yanked pinned hashes. The six files changed by #169 do not include
requirements, dependency audit code or workflows. A locally reconstructed
#169 demonstration archive matches the exact CI source tar digest and all
260 source hashes; its ten wheels are unchanged from the preceding official
bundle. Reconstructed ZIP SHA-256:
`3fc02edbeb269f5789965717a4fbeb28a93d4cc48fead96bac8c2d6fbf8ee198`.
It is not an official #169 release-bundle workflow artifact. A supplemental
disposable SQLite HTTP rehearsal used Python 3.13 rather than the locked
3.12 runtime; it is not packaged-workstation acceptance. The updated ledger
triggers the existing synchronized evidence workflows on protected main.
Record resulting exact-commit workflow/artifact links and acceptance
outcomes in existing issues #48, #47 and #109 without a further source
change merely to restate a new SHA. Preserve the application candidate
unless acceptance exposes a material defect.

**Earlier verified protected-main source checkpoint (2026-11-26 Eastern):**
[`33fdeaccc05621d479be9962c87a304b2844c878`](https://github.com/Arete0920/Jirehfinancialaid/commit/33fdeaccc05621d479be9962c87a304b2844c878), merged [#167](https://github.com/Arete0920/Jirehfinancialaid/pull/167) —
**six completed SUCCESS check contexts**: Python 3.12 contracts (240/240),
Django 5.2 (684 tests, 622 passed, 62 skipped, no failures), disposable PostgreSQL 16
(684/684, no skips), extracted-source Chromium acceptance, SonarCloud and
repository presentation. Exact-main [foundation 45853892130](https://github.com/Arete0920/Jirehfinancialaid/actions/runs/45853892130),
[browser 45853892038](https://github.com/Arete0920/Jirehfinancialaid/actions/runs/45853892038)
and [presentation 45853891871](https://github.com/Arete0920/Jirehfinancialaid/actions/runs/45853891871)
runs passed. The PostgreSQL logs include application, reversal and reapplication
of migration 0014 in disposable CI. SonarCloud passed on the same SHA.
The exact-main [browser artifact 15136215040](https://github.com/Arete0920/Jirehfinancialaid/actions/runs/45853892038/artifacts/15136215040)
was downloaded; ZIP SHA-256
`6f0d55461d6358a0f26d21a7c21dd54698c4f6114aa32af89254d730d278b71f`
matched the reported digest and all 28 ZIP entries passed integrity checks.
Its source manifest identifies this commit, tree
`2d673dbe471ef0997b85a9ef6038ba330595ca82`, 260 selected source files
and `authorizes_deployment: false`. The 26 screenshot previews were inspected;
final full-resolution, video, presenter equipment and owner acceptance remain
outstanding. The signed financial and operator journeys are evidenced by
the exact-main browser logs, not by a new recorded sales presentation.

**Previous verified checkpoint (2026-11-25 Eastern):**
[`efc7931db734017d2549301d5005c8ab3e7c483f`](https://github.com/Arete0920/Jirehfinancialaid/commit/efc7931db734017d2549301d5005c8ab3e7c483f),
[#158](https://github.com/Arete0920/Jirehfinancialaid/pull/158), seven successful contexts including
[dependency audit 45738204107](https://github.com/Arete0920/Jirehfinancialaid/actions/runs/45738204107).
This is historical dependency evidence; compared source changes through the
November 26 checkpoint did not modify the pinned requirements or dependency
audit workflow. Obtain final exact-candidate dependency evidence separately.

**Historical checkpoint:** [#114](https://github.com/Arete0920/Jirehfinancialaid/pull/114) at
[`30d859dd2522e85cc993609a336696e8148cf074`](https://github.com/Arete0920/Jirehfinancialaid/commit/30d859dd2522e85cc993609a336696e8148cf074)
remains historical source evidence; it is not the current implementation baseline.
Current evidence includes [#117](https://github.com/Arete0920/Jirehfinancialaid/pull/117)–[#145](https://github.com/Arete0920/Jirehfinancialaid/pull/145) (workspace, encrypted questionnaire,
documents, review, provisioning, school planning, saved need and decision journal),
[#146](https://github.com/Arete0920/Jirehfinancialaid/pull/146)–[#148](https://github.com/Arete0920/Jirehfinancialaid/pull/148) (changed-income evidence and direct journal privilege audit),
and [#150](https://github.com/Arete0920/Jirehfinancialaid/pull/150), [#152](https://github.com/Arete0920/Jirehfinancialaid/pull/152)–[#158](https://github.com/Arete0920/Jirehfinancialaid/pull/158) (separately guarded customer routes,
authenticated family and director sessions, fixture financial workflow,
director case evidence and independent operator portal). Subsequent merged PRs
[#149](https://github.com/Arete0920/Jirehfinancialaid/pull/149), [#151](https://github.com/Arete0920/Jirehfinancialaid/pull/151), [#160](https://github.com/Arete0920/Jirehfinancialaid/pull/160)–[#167](https://github.com/Arete0920/Jirehfinancialaid/pull/167)
add assessment and enrollment evidence, the signed family financial journey,
repository governance, operator preparation readback and commands, current
family handoff, and signed nonbinding need decisions with family readback.
The actual application remains DRAFT. No live final submission or school
activation is authorized.
This is a dated immutable checkpoint. Refetch main and its exact checks before
any subsequent change; do not interpret the ledger as a live inventory.

**Delivery decision:** the December 1 first-client target is **NO-GO for live paid use** at this checkpoint;
a synthetic prepayment release candidate requires separate acceptance.
**Release status remains NO-GO.**
Keep `JIREH_OPERATOR_CREDENTIAL_RECOVERY_ENABLED` false,
the other privileged WebAuthn gates disabled, and customer routes unexposed.
This document does not authorize creating cloud resources, enabling runtime,
processing payments, collecting real family data, or initiating real recovery.

## Single source of truth and cross-chat coordination

**Authoritative record:** this file is the single Jireh product/release readiness ledger;
protected `main`, current GitHub [issues](https://github.com/Arete0920/Jirehfinancialaid/issues),
[PRs](https://github.com/Arete0920/Jirehfinancialaid/pulls), and exact-SHA
[CI](https://github.com/Arete0920/Jirehfinancialaid/actions) provide the underlying
engineering evidence, issue ownership, and approved decisions. This is **one
GitHub system**, not competing status plans maintained in separate sessions.
The owner has consolidated implementation into a single execution conversation.
Other coordination spaces are navigation/archive aids only; do not initiate
parallel changes or duplicate earlier implementation.

**Before any change:** refetch protected `main`, open issues/PRs, current head SHAs,
changed-file overlap, branch protections, and all required check conclusions.
Only the explicitly scoped implementer changes an active PR; parallel chats
may provide read-only analysis but cannot assume exclusive ownership.
Record an accepted decision or scope change in the relevant GitHub issue/PR
and reconcile this readiness ledger. Historical SHAs here are dated checkpoints,
not an alternative latest status. No chat can remotely pause other sessions:
stop duplicate writes through explicit coordination and current GitHub checks.

## Evidence classification

- **Source/CI evidence:** six successful check contexts on the pinned SHA;
  the three recorded push workflows and SonarCloud succeeded. The PostgreSQL job verified model
  and migration consistency, selected reversal/reapplication paths and closed
  runtime routing. This is not deployed-environment acceptance.
- **Tenant and identity acceptance:** current suites exercise distinct schools,
  separate households sharing a child, grants, revocation, CSRF and scoped
  mutations. Browser acceptance includes fictional invitation dual-proof
  redemption, family login/draft/selection/readback/logout, director password
  plus virtual WebAuthn signed assertion, and independent operator password
  plus WebAuthn, registry and opt-in fictional preparation. No live identity provider or real
  institutional onboarding is certified.
- **Runtime exposure:** `src/jireh/runtime/settings.py` still mounts
  `jireh.runtime.urls`, containing only GET/HEAD `/healthz/` and `/readyz/`.
  The latter is a database connectivity check, not schema or release proof.
  Customer core, customer portal, fixture financial portal and operator portal
  URLConfs are separate, guarded acceptance profiles. The authenticated
  financial and operator profiles require disposable identity/database contexts;
  the operator profile expressly excludes customer profile flags.
- **Browser evidence:** the pinned
  [Chromium run](https://github.com/Arete0920/Jirehfinancialaid/actions/runs/45861933019) verified the extracted
  acceptance source, including fictional document selection/version/readback/
  removal, contributor review, changed income, saved need, decision/budget
  readback, authenticated family questionnaire/document/review/handoff,
  signed director nonbinding decision, family readback and the separately
  authenticated operator preparation failure/retry journey. This is disposable
  fixture acceptance, not deployed customer acceptance. The existing guided
  presenter uses fictional data only. #169 connects the existing persona
  navigation to the saved-financial workspace; exact-workstation rehearsal,
  commercial claims review and owner approval remain separate.
- **PR inventory at the checkpoint:** ten open issues (#43–#51 and #109)
  and zero open PRs. #149 and #151 are merged; #161 exposes the fictional
  enrollment preview in the director case; #162 displays existing assessment
  evidence in the authenticated case. #165–#167 integrate the current
  prepayment handoff, operator preparation and signed fictional decisions.
  #168 synchronizes release evidence triggers and #169 connects the local
  presenter to the existing financial workspace. #65 is closed without merge; do not reopen or import its retired frontend
  dependency graph. Historical branch refs are not active work assignments.
- **Operations:** existing fictional setup validation, immutable receipts,
  preparation/retry, action-bound WebAuthn, inactive-school provisioning and
  scoped registry are implemented. #164 adds authenticated preparation readback;
  #166 connects the signed operator portal to the exact opt-in fictional
  setup and preparation services. No authenticated school creation, activation,
  grants, billing or integration mutations are exposed by that portal.
- **Database trust:** #148 adds direct PostgreSQL journal ACL audit coverage.
  It is not independent verification of calculated financial need, a full
  database role/RLS/indirect-access audit, or target-environment acceptance.
- **Governance and dependencies:** the
  [active main ruleset](https://github.com/Arete0920/Jirehfinancialaid/rules/27810515) requires PRs, strict current-head
  Python, Django, PostgreSQL and SonarCloud checks, with no bypass actors and
  zero required approving reviewers. Browser and presentation checks passed
  on the pinned SHA; the immediately preceding #168 dependency and packaging
  evidence passed and the locked dependencies are unchanged in #169.
  These are not separately required by that ruleset. Independent human review
  is unavailable in the solo-maintainer path; do not imply human approval
  from automated checks. The November 26 #168 dependency audit reported 12
  pinned packages, zero public OSV matches, and no missing or yanked hashes
  for the inspected pins; it is not a new exact-#169 dependency audit. This does not establish absence of other vulnerabilities,
  repository security alerts, or licensing issues.
- **Packaging:** exact-source offline acceptance bundle construction exists
  and the browser run exercised extracted tracked source. The locally
  reconstructed #169 package matches that source tar digest and the unchanged
  official #168 wheelhouse. Obtain official synchronized final-candidate
  bundle and dependency evidence via the existing checkpoint-triggered workflows.
- **Not established:** approved hosting, deployed authenticated customer
  routes, actual runtime role topology/TLS/key management, monitored alerts,
  incident exercises, encrypted production backups and restore, institutional
  identity proofing, approved live methodology, or final release authorization.

Passing source CI or a 200 from `/healthz/` or `/readyz/` is never a
production acceptance decision. The owner expressly defers CompuWerx activity;
$55 household submission must remain nonfinal until authoritative payment
reconciliation. No fake paid status, alternate processor or waived payment may
substitute for this mandatory future acceptance stage.

## Single product-delivery acceptance checklist (no double counting)

**Three separate decisions — not three different products:**

1. **Standalone feature completion:** Implement and test real application
   behavior using only fictional schools/people, with database readback,
   school/household authorization, negative cases, and complete browser flows.
   This can be accomplished without CompuWerx or real family data.
2. **Deployable synthetic release candidate:** Package and verify the *same*
   customer application behind a production-equivalent, security-reviewed
   acceptance environment, with synthetic test records only, live payment
   collection and final paid submission disabled. No production or Azure
   resource change is authorized by this checklist.
3. **Commercial paid application GO:** After owner authorization of the
   CompuWerx stage, separately certify actual provider identity, durable
   server-side $55 household fee reconciliation, state transition, and operational
   controls. A mock-paid browser status is **never** sufficient to mark a
   customer application finally `SUBMITTED`.

**Synthetic test data is the preferred evidence source throughout.** A
successful release does not require any pre-existing real family files or
financial records. The customer environment must still be capable of securing
them when future customers voluntarily submit applications.

| Priority | Complete customer-journey requirement | Current evidence on verified main | Remaining acceptance / dependency |
| --- | --- | --- | --- |
| P0 | Standalone school/household/year identity | Unique annual draft; explicit grants; child selection; authenticated customer core and browser readback | Target-environment identity and tenant acceptance |
| P0 | Saved financial questionnaire | 31 approved development field paths, encrypted revision-bound answers, published school-policy binding and declarations for existing server-issued household members (#196–#197) | Implement remaining intake scope under [approved Q01–Q10 direction](https://github.com/Arete0920/Jirehfinancialaid/issues/43#issuecomment-7259542749); live consent, verification, privacy and retention acceptance remain separate [#43](https://github.com/Arete0920/Jirehfinancialaid/issues/43) |
| P0 | Family-to-director journey | Authenticated fictional questionnaire/documents/review, settled final submission, reviewed correction, submitted assessment, separately authorized decisions and matching family/director totals (#189–#194, #196–#197) | Preserve workstation and presentation acceptance in the [owner cutline](https://github.com/Arete0920/Jirehfinancialaid/issues/48#issuecomment-7241604472); commercial workflow/authority and target-environment acceptance remain open [#47](https://github.com/Arete0920/Jirehfinancialaid/issues/47) |
| P0 | Application review and final submission | Immutable encrypted submitted snapshot, intake/payment gates, atomic state/audit, versioned financial-answer correction and reviewed terminal withdrawal (#189–#190) | Live consent and commercial acceptance; authoritative provider settlement remains required for commercial SUBMITTED, with submitted children/document references fixed during current corrections [#45](https://github.com/Arete0920/Jirehfinancialaid/issues/45) |
| P1 | Financial documents | Scoped encrypted fictional upload/version/read/removal, audit, local ClamAV adapter (#97, #120, #156) | Approved production storage, scanning, key operations, retention, access and restore; real document collection remains disabled [#44](https://github.com/Arete0920/Jirehfinancialaid/issues/44) |
| P1 | Need and five buckets | Assessments bind immutable submitted evidence to explicit fictional school/year policy, all-five-bucket evidence and verified per-student V2 costs for larger households (#191, #194) | Commercial methodology and school-specific eligibility, provenance, freshness and caps; absent policy remains unavailable [#46](https://github.com/Arete0920/Jirehfinancialaid/issues/46) |
| P1 | Director decisions and reporting | Separate authorized student/bucket decisions, atomic audit/allocation, serialized budget controls and consistent family/case/school totals (#191); reviewed restricted writer boundary (#193) | Commercial award authority and target-environment acceptance; fictional decisions do not establish binding awards [#47](https://github.com/Arete0920/Jirehfinancialaid/issues/47) |
| P1 | Onboarding and recovery | Scoped invitation/mailbox dual proof, WebAuthn, separate session stores and private PostgreSQL first-grant operation; retained invitation/revocation rehearsal (#193, #195) | Institutional identity, real mailbox delivery, authorized onboarding, helpdesk and recovery acceptance [#49](https://github.com/Arete0920/Jirehfinancialaid/issues/49) |
| P1 | Independent operations | Signed fictional preparation and two-person inactive provisioning, durable receipt/registry readback and actual-role rollback/retry evidence (#193) | Activation policy, institutional onboarding and target operational acceptance [#109](https://github.com/Arete0920/Jirehfinancialaid/issues/109) |
| P0 | Runtime and release packaging | Persistent restricted customer/operator profiles with separate DB logins/session stores, external keys/objects and real scanner wiring (#193); exact-source bundle builder and extracted-source Chromium | Reconcile full scanner and current-source retained readback; finish same-SHA package/dependency evidence, authorized target isolation and deployment acceptance |
| P0 | Security and release | Six source checks passed on application commit 3a6a796; prior local recovery/role/telemetry observations remain attached to their recorded SHAs; operational objectives approved November 29 | Complete same-candidate release evidence and the eleven target-environment D/T/S/M/I/A gates below [#48](https://github.com/Arete0920/Jirehfinancialaid/issues/48) |
| Deferred | Paid final submission / CompuWerx | $55 per school’s annual household application and mandatory reconciliation contract | No provider-specific activity before separate owner authorization; paid commercial release remains blocked [#50](https://github.com/Arete0920/Jirehfinancialaid/issues/50) |
| Deferred | Partnerships, branding and exceptional multi-school use | Independent architecture and school-scoped identity; historical CROWN code is test-only reference | Optional SIS, approved configurable identity/branding and multi-school policy; do not make a CROWN dependency [#51](https://github.com/Arete0920/Jirehfinancialaid/issues/51) |

**No synthetic-only feature counts as customer-ready solely because its CI is
green.** Conversely, the eleven target-environment checks below are acceptance
gates, **not eleven failing source tests**. Record product completion, source
checks, target-environment acceptance, and actual business activation separately.

### Execution order

1. Preserve the integrated sprint work and original P1–P6 checklist. Refetch
   main, open PRs, ownership, exact heads, changed-file overlap, rules and checks
   before further work. Historical branch refs do not assign active work.
2. Reconcile the existing scanner continuation with its retained environment,
   result and native publisher cooldown. Avoid a competing updater. Independently
   finish the final exact-candidate package, dependency, extracted-installation
   and changed-journey evidence using the existing workflows and passing unchanged
   results. Preserve the owner's November 28 presentation acceptance.
3. Record unresolved product/privacy and institutional decisions in their
   existing issues (#43–#47, #49, #109); distinguish approved direction from
   commercial policy values and observed acceptance. Preserve the implemented
   writer boundary while verifying its actual target installation under #48.
4. Complete current-source retained readback and synthetic target acceptance
   after the applicable hosting and operational authorization. Measure recovery
   and alert delivery against the approved objectives with named responders.
   Preserve fictional-only intake, inactive-school and live-payment holds.
5. Obtain separate prepayment candidate acceptance. Begin CompuWerx work
   only after the owner separately authorizes that stage; verify the actual
   provider contract, server-side reconciliation and state transition before
   reconsidering commercial paid release.

## Release-blocking acceptance matrix

All checks must have an owner, date, exact immutable SHA, environment,
artifact/log reference, observed outcome, reviewer, and sign-off. Record
**NOT TESTED**, **FAILED**, or **PASS** explicitly; missing evidence is
NOT TESTED and blocks release.

| Gate | Test and required PASS evidence | Current disposition |
| --- | --- | --- |
| D1: deployment architecture | Owner-approved hosting, network and database topology, exposure limits, data residency and cost budget; documented and reviewed | NOT TESTED |
| D2: runtime configuration | Secrets externally managed; `DEBUG=False`; exact allowed hosts; TLS termination/proxy trust, HTTPS redirect, HSTS policy, secure session/CSRF cookies, secure headers, DB cert verification and least-privilege database role confirmed on deployed environment | NOT TESTED |
| D3: release safety | Reproducible artifact provenance, authorized release, integrity verification, migration rehearsal, encrypted backup, restore and rollback drills with measured results and no real data in test reports | NOT TESTED |
| T1: tenant read isolation | Actual authenticated requests for two schools, distinct households, separated parents and distinct staff; cross-school/same-child/superuser/header forgery tests deny without leaking identifiers or financial data; PostgreSQL read-role boundary reviewed | NOT TESTED (synthetic coverage candidate only) |
| T2: tenant mutations | CSRF, idempotency, wrong school/year/household/student denial, before/after data and audit counts, revoked/inactive grants, concurrency, raw SQL integrity, and unauthorized writes tested on PostgreSQL | NOT TESTED end-to-end |
| S1: identity and privilege | Secure live login/onboarding, trusted operator identification, two-person first-director approval, tested MFA challenge/registration/recovery/counter policy, locked-down administrative routes and negative tests | NOT TESTED |
| S2: data protection | Encrypted financial document storage, authorization to each object, retention/deletion policy, data minimization, threat model and secret handling verified | NOT TESTED |
| M1: operational telemetry | Sanitized structured events and correlation IDs; alerts for authentication abuse, privileged grants, credential recovery/revocation, 5xx errors, DB failures and tenant-boundary denials; observed delivery to named responder | NOT TESTED |
| M2: resilience | Readiness distinct from liveness, alert routing and escalation, on-call coverage, backup verification, restore time objectives, recovery drills and safe rollback exercised | NOT TESTED |
| I1: incident exercise | Tabletop and technical drill for lost/compromised key, unauthorized cross-tenant access, credential or secret exposure and database outage; record timestamps, decisions, notifications and immutable evidence | NOT TESTED |
| A1: final approval | All gates PASS for the same release candidate and environment; documented product-owner/integration-manager authorization and security/operations review before activation | NOT TESTED |

## Monitoring and escalation contract (target acceptance pending)

Events must include **timestamp, environment, release SHA, event type,
result, correlation ID, and non-sensitive actor/school pseudonyms** where
necessary. Never log passwords, one-time recovery proofs, WebAuthn assertions,
bearer/session credentials, complete financial records or raw financial
documents. Control access and retention to the approved security policy.

Minimum alert cases and required drill:

1. **Suspected cross-tenant disclosure or unauthorized grant:** notify
   primary security responder immediately, preserve access/audit evidence,
   disable affected access safely, inspect scope, and escalate for breach
   assessment. An HTTP 404 alone is not a substitute for a tracked incident.
2. **Lost or compromised operator authenticator:** suspend sensitive action
   paths, verify operator identity and owner/integration-manager authority
   through an independent trusted channel, preserve reference, and use only a
   separately certified revocation procedure. Never enable the prototype
   credential-recovery flag to improvise an incident response.
3. **Repeated failed login/MFA/recovery or missing audit write:** alert on
   abuse and journal failure, preserve non-secret evidence, keep protected
   operations fail-closed, and investigate attempts without resetting the
   attempt budget to bypass controls.
4. **Availability/database/TLS failures:** stop readiness routing if checks
   fail, alert on-call, establish whether the database connection and
   certificate are trustworthy, and recover only through approved
   documented procedures.

The incident coordinator records severity, discovery time, containment
decision, incident owner, impact assessment, evidence references, escalation
time, communication approvals, corrective actions, and closure sign-off.
Any external legal/privacy notice requires case-specific assessment by the
authorized owner and qualified counsel; this document sets no invented
notification deadlines.

## Operational incident-response procedure (draft; not certified)

1. **Detect and triage:** collect alert and exact deployment SHA, affected
   tenant/actor pseudonyms, timestamps, trace IDs, and sanitized error facts.
   Classify confidentiality, integrity, and availability risk.
2. **Contain:** suspend relevant privileged paths and affected credentials
   using approved controls; preserve tenant data and forensic evidence. Do not
   delete audit rows or disable integrity triggers.
3. **Escalate:** contact the designated incident commander and security
   responder via an independently verified channel. Record each decision.
   Product owner/integration manager controls operational recovery approval.
4. **Investigate:** determine authentication, grant, tenant boundary, database
   writer permissions, origin/TLS or deployment exposure. Maintain an evidence
   chain of custody and do not attach secrets or family financial information
   to GitHub tickets or logs.
5. **Recover:** use reviewed, verified backup/restore or rollback plans;
   independently test recovered tenancy, sessions, revoked keys, migrations,
   audit continuity, and alert delivery before reopening service.
6. **Close:** approve communications and any legal notification, document
   root cause, time to detect/contain/recover, corrective tests, and owner
   acceptance. Restore normal monitoring only after acceptance is recorded.

The [November 29 owner decision](https://github.com/Arete0920/Jirehfinancialaid/issues/48#issuecomment-7259034010)
sets Arete Advisory Group as incident authority, RPO at most 24 hours, RTO at
most four hours, daily encrypted database backups with 30-day backup retention,
monthly and pre-significant-release recovery tests, immediate critical security
notifications, and five-minute database availability monitoring. Production
access must remain least privilege and default deny.

Named primary/backup responders, approved notification destinations, detailed
alert thresholds, actual target settings/cost, offsite backup/key custody and
financial-document retention remain open. Follow the
[existing execution addendum](https://github.com/Arete0920/Jirehfinancialaid/issues/48#issuecomment-7259184446)
for measured recovery and delivered-alert evidence. Policy approval alone does
not establish operational implementation or a passed target gate.

## Release decision

**NO-GO** until every gate has immutable PASS evidence and designated
human approval. The candidate test suite and this runbook are development
artifacts only. No automatic GO is implied by merging or passing CI.
