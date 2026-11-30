# Jireh Financial Aid — acquisition review guide

**Purpose:** Public technical review index. This is neither a sale offer nor
a commercial release approval. Confidential transaction records, source-rights
agreements, customer records, secrets and detailed security findings belong in
an authorized private due-diligence channel.

**Source baseline:** [06b7cbb](https://github.com/Arete0920/Jirehfinancialaid/commit/06b7cbbb93b2ad3caf2d5bd1241df54412018322), inspected November 30, 2026.
The [production readiness ledger](PRODUCTION_READINESS.md) is authoritative
for dated results, open gates and release status. Review the exact candidate
rather than treating this historical checkpoint as its certification.

## 1. Engineering assurance

The existing protected checks and acceptance records are the evidence sources.
This table is a navigation index, not a second release ledger.

| Assurance area | Evidence location | Interpretation |
| --- | --- | --- |
| Foundation and database integrity | [November 29 foundation run](https://github.com/Arete0920/Jirehfinancialaid/actions/runs/46318602915) | Historical checkpoint: 924 PostgreSQL tests without skips; 399 contract tests |
| Browser workflows | [November 29 browser run](https://github.com/Arete0920/Jirehfinancialaid/actions/runs/46318602985) | Historical extracted-source fictional acceptance |
| Presentation | [November 29 presentation run](https://github.com/Arete0920/Jirehfinancialaid/actions/runs/46318602917) | Historical repository control result |
| Dependency integrity | [Dependency evidence workflow](https://github.com/Arete0920/Jirehfinancialaid/actions/workflows/dependency-audit.yml) | Review actual exact-checkout report and findings |
| Source provenance | [Offline release packaging](RELEASE_PACKAGING.md) | Commit, tree, per-file digests and archive digest |
| Tenant and process security | [Restricted runtime](RESTRICTED_ACCEPTANCE_RUNTIME.md) | Target acceptance still requires independent evidence |
| Release authorization | [Readiness ledger](PRODUCTION_READINESS.md) | Explicit owner decision required |

The three November 29 runs above refer to application commit
`3a6a79640b4778a64b1f0e1d521ac4495be7df0d` as recorded in the ledger.
Do not present their results as belonging to a later revision.

For each candidate, open [GitHub Actions](https://github.com/Arete0920/Jirehfinancialaid/actions)
and the actual release ledger; match commit, event, job result and artifacts.
Record only observed coverage and quality metrics; a test count is not a
coverage percentage. Missing, stale, skipped or failed evidence is not green.
Retain source and evidence securely beyond ordinary artifact expiration.
An automated cross-workflow scorecard and signed attestations remain future
work; this index intentionally does not manufacture either.

## 2. Architecture and security

Start with the [implementation map and partner guardrails](STANDALONE_PARTNER_ARCHITECTURE.md).
Review the [restricted runtime](RESTRICTED_ACCEPTANCE_RUNTIME.md) and actual
model, migration and service source for database constraints and scoped grants.
The conceptual diagrams are navigational; the implementation and tests control.
Target-specific topology, threat modeling and an independent security review
remain separate acceptance obligations.

## 3. Supply chain and intellectual property

| Review item | Evidence or required disposition |
| --- | --- |
| Runtime and verification dependencies | `requirements.txt`, `requirements-webauthn-ci.txt`, and the browser workflow version pin |
| Declared Python component inventory | CycloneDX JSON emitted by the existing dependency evidence workflow; not an installed-system inventory |
| Public advisory and wheel evidence | `current-dependency-evidence.json` from that workflow; verify the exact source SHA |
| Reused CROWN components | [Original reuse register](CROWN_REUSE_EVIDENCE.md) and [additional reuse audit](CROWN_ADDITIONAL_REUSE_AUDIT.md) |
| Third-party license and notice completeness | Obtain installed artifact metadata and applicable notices; reconcile licenses and obligations privately |
| Ownership and transfer rights | Owner and counsel confirm actual rights, assignments, retained rights and transfer restrictions; not established by repository authorship alone |
| Release integrity | Verify source archive, dependency checksums and exact commit; a checksum is not a signed attestation |

The declared inventory does not establish installed versions, native libraries,
operating-system packages, browser binaries, workflow actions, a resolved
dependency graph or license clearance. The buyer must receive the relevant
complete inventory and notices for the actual distribution. Preserve accurate
authorship, historical provenance and legally required disclosures. No
license or ownership conclusion is asserted by this guide.

## 4. Product showcase

Jireh is a standalone school-scoped financial-aid solution for Christian and
Catholic schools. The guided fictional review should demonstrate these
capabilities, subject to the scope and evidence in the readiness ledger:

| Journey | What the reviewer should observe |
| --- | --- |
| Family | Annual application, selected children, saved financial evidence, document handling and consent |
| School director | Scoped case review, school-defined policy, assessment and decision history |
| Operator | Authorized fictional school preparation and restricted operational readback |
| Integrity | Access boundaries, original evidence preservation and the distinction between pending and confirmed settlement |

Use the [existing presenter guide](LOCAL_BROWSER_DEMO.md), not a public
self-service demo. The fee policy is one $55 annual household application
obligation per school, covering selected children. It is not evidence of
real revenue or a live merchant service. No real data, school activation,
payment collection or production deployment is authorized.

For a reviewed visual presentation, capture actual fictional screens from
the verified candidate, record its SHA and audience, review visual content
and metadata, and obtain owner acceptance before distribution. Do not
publish simulated screenshots as application evidence or invent competitive
claims, customer counts or financial projections.

## 5. Operational transition

A successor team should be able to reproduce the installation, verify the
release, operate within authorized boundaries and understand the remaining
commercial obligations. Use these existing procedures and acceptance records:

| Transfer workstream | Starting point | Required completion evidence |
| --- | --- | --- |
| Source and governance | Repository, protected workflows, readiness ledger | Verified administrative transfer, access review and protected delivery controls |
| Developer onboarding | README and [offline package guide](RELEASE_PACKAGING.md) | New maintainer independently reproduces build and required checks |
| Environment and security | [Restricted runtime](RESTRICTED_ACCEPTANCE_RUNTIME.md) | Approved target inventory, role admission, secret rotation and scanner readiness |
| Operations and recovery | [Release acceptance procedures](RELEASE_ACCEPTANCE_PROCEDURES.md) | Actual backup restore, restart, rollback and monitored incident exercises against approved objectives |
| Commercial integration | [Deployment acceptance issue](https://github.com/Arete0920/Jirehfinancialaid/issues/48) and [payment hold](https://github.com/Arete0920/Jirehfinancialaid/issues/50) | Separate target and provider acceptance with owner authorization |
| Legal and commercial handover | Authorized private transaction records | Verified rights, obligations, agreements, recurring costs and agreed transition responsibilities |

The current readiness ledger records approved recovery objectives, but target
measurements, complete scanner readiness and eleven environment gates remain
unverified at the source baseline. Named responders, actual infrastructure
costs, secret custody and contract details must be verified privately. No
buyer access or permissions change is granted by this guide.

### Acceptance rule

An acquiring team should sign off on the exact delivered revision,
reproducible evidence, verified transfer rights, operational handover and
explicit disposition of outstanding obligations. Technical due diligence is
not itself permission to activate commercial operation.
