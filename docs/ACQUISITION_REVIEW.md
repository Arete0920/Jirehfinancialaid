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
The [engineering assurance workflow](https://github.com/Arete0920/Jirehfinancialaid/actions/workflows/engineering-assurance.yml)
now generates exact-commit JSON and Markdown snapshots after existing main
workflows complete. The [first observed report](https://github.com/Arete0920/Jirehfinancialaid/actions/runs/46428612830/artifacts/15384140991)
was generated for protected commit `6d9c4bba892f6c1e77c81a32406780b57d04225c`
on November 30. Its seven regression tests passed. The report correctly
showed passing, pending and not-observed checks at its collection time.
A successful reporting job does not mean all engineering checks passed.
Use a fresh snapshot after the final candidate's required workflows and
quality analysis complete; review the underlying check runs and the
canonical release ledger. Signed build attestations, coverage percentages
and target acceptance are separate evidence, not inferred from this report.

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
| Installed Python components and notices | Review the exact-candidate offline bundle's installed-component report, where available; reconcile licenses and obligations privately |
| Ownership and transfer rights | Owner and counsel confirm actual rights, assignments, retained rights and transfer restrictions; not established by repository authorship alone |
| Release integrity | Verify source archive, dependency checksums and exact commit; a checksum is not a signed attestation |

The declared inventory does not establish installed versions, native libraries,
operating-system packages, browser binaries, workflow actions, a resolved
dependency graph or license clearance. The buyer must receive the relevant
complete inventory and notices for the actual distribution. Preserve accurate
authorship, historical provenance and legally required disclosures. No
license or ownership conclusion is asserted by this guide.

### Dated supply-chain evidence and remaining obligations

- The [protected-main dependency artifact](https://github.com/Arete0920/Jirehfinancialaid/actions/runs/46383047799/artifacts/15359751358)
  for `dfce0731068709968761588bcfb039970a80482a` was downloaded and its
  ZIP digest matched the GitHub record. All 13 declared component names and
  versions matched the accompanying audit; that report contained zero
  public OSV advisory matches. Full external schema validation was not
  established. These findings are limited to that revision and scope.
- The [protected-main installed-component package](https://github.com/Arete0920/Jirehfinancialaid/actions/runs/46433922139/artifacts/15387270636)
  for `4f08801bb4ee48f076cc31f9ee12a1481cf7e03d` records 11 installed
  Python components matched to downloaded wheels, plus the environment
  bootstrap tool separately. Independent download and archive inspection
  matched the recorded ZIP digest, all 14 checksum entries, all 11 wheel
  digests and all 18 recorded notice-file digests. Five focused inventory
  tests passed. This evidence applies to that protected-main revision,
  not a later candidate or a commercial release. The Linux wheelhouse
  is not the full installed environment.
- Some components declare licenses only through legacy metadata or
  classifiers; several include additional notices. In particular, the
  inspected packages `psycopg` and `psycopg-binary` declare
  LGPL-3.0-only. Review distribution and native-library obligations with
  qualified counsel; do not treat metadata or zero advisory matches as
  license clearance.
- The November 30 repository inspection observed public visibility and
  no detected repository license or root license file. No ownership,
  grant of rights or transfer conclusion follows. Confirm the intended
  repository access model, actual ownership and appropriate notices with
  the owner and counsel before transaction delivery. Do not independently
  change repository visibility or adopt a license.
- The inspected tree contains CODEOWNERS but no dedicated security
  reporting policy. Establish an authorized private vulnerability-reporting
  channel and documented response ownership before customer operation;
  do not publish confidential contacts or findings without approval.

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

### Visual evidence — proposed buyer review selection

The [November 30 browser acceptance run](https://github.com/Arete0920/Jirehfinancialaid/actions/runs/46378518203) passed on protected-main commit
`853543c39bcc3a4d6cc7f236cde98c3c1f144637`. Its
[original browser artifact](https://github.com/Arete0920/Jirehfinancialaid/actions/runs/46378518203/artifacts/15358105841)
contains 26 screenshots, one video and the source-evidence manifest. The
downloaded archive digest matched GitHub's recorded SHA-256:

`2bd1ea219f61a5971dc6b7126242add7a407854b02af050310662ec8349affd0`

The manifest identifies that same commit and tree
`cbb488e6f8d98569b3048d6c9c1d37584753a43f`. The following original
screenshots were individually inspected for the proposed executive review
sequence. Each retains the fictional-use notices and contains no PNG metadata
fields reported by the inspection library. They are historical fictional
acceptance evidence, not screenshots of a live installation.

| Review sequence | Original screenshot | What it demonstrates |
| --- | --- | --- |
| 1. Family application | `customer-workspace-family.png` | Saved annual draft, two selected children, financial and document navigation |
| 2. Document handling | `customer-workspace-documents.png` | Fictional file intake, saved version and correction controls |
| 3. Director workload | `customer-workspace-director.png` | School-scoped draft counts, simulated budget and case navigation |
| 4. Need-aid planning | `director-saved-need-projection.png` | Hypothetical projection tied to financial and school-plan revisions; no binding award |

Exact image digests, in the same order:

```text
e53c7f69985feb1255173cf802da9e886487c891230b0bfcf9c6e98b3fba1037  customer-workspace-family.png
bb2dbfd1c527f41f0a683867e0de1942b9e9a4fb04b5e20ce013ba96f3b4fd9c  customer-workspace-documents.png
3047c7c1b63d9f0f097461df65cdbe50c997e965213589a79da7440f8d8eb564  customer-workspace-director.png
41c7c2287efec7cd8d00bd04e1961d937686870061b3604246813cce13b9ea89  director-saved-need-projection.png
```

The original artifact was observed to expire on December 14, 2026.
Authorized reviewers may need repository access to download it; retain the
approved evidence in an authorized location before expiry. Neither a digest
match nor visual inspection is owner approval for external publication.
Do not commit the images, publish marketing materials or remove their notices
without exact-asset and audience approval. Refresh the evidence for the actual
final candidate and distinguish a guided presentation from independent
acceptance.

### Product strengths for buyer review

The following are observable product design characteristics, not claims of
market exclusivity or comparative superiority.

| Strength | Reviewable evidence |
| --- | --- |
| Independent operation | Standalone runtime and architecture guide; no required SIS dependency |
| School-specific financial aid | Published school policies, annual household scope, and [five-category assessment contract](FIVE_BUCKET_ASSESSMENT_CONTRACT.md) |
| Multi-child annual application | Family journey and one school/household/year obligation |
| Evidence integrity | Encrypted financial records, original submission preservation and controlled corrections |
| Explainable school decisions | Versioned evidence, director review, planning and decision history within the recorded fictional scope |

The commercial fee policy is distinct from pricing rights for software
licensing, support or an acquisition. Do not imply a commercial licensing
model or revenue forecast not separately authorized and substantiated.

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

### Successor-team acceptance sequence

Use the existing installation and operating procedures rather than a second
runbook or competing release ledger. The prospective successor records its
own observed results in the authorized transition record.

| Step | Successor responsibility | Required evidence before sign-off |
| --- | --- | --- |
| 1. Establish custody | Verify authorized repository access, the delivered commit and tree, administrative responsibility and branch protection. | Exact source identity; verified access and authority register; no shared credentials. |
| 2. Reproduce the installation | Follow [offline acceptance packaging](RELEASE_PACKAGING.md) in an isolated supported Python environment. Verify the archive, manifest and wheel hashes before installation. | Checksum verification, dependency installation without an index, dependency check and exact-source startup logs. |
| 3. Verify engineering controls | Run the documented foundation checks and fictional browser journeys or review fresh trusted evidence for the delivered source. | Exact-commit results; recorded exceptions; no substitution of stale evidence. |
| 4. Demonstrate application behavior | Exercise the approved fictional family and director journeys and scope-denial controls using the documented demonstration. | Observed application, evidence, assessment and decision readback; no live payment or customer data. |
| 5. Verify operations | Follow the restricted-runtime and release acceptance procedures for authorized environment admission, recovery, monitoring and rollback. | Target-specific evidence, including observed recovery objectives, scanner readiness and actual role boundaries. |
| 6. Resolve commercial and legal dependencies | Reconcile source rights, notices, contracts, infrastructure costs, integration holds and authorized support ownership privately. | Approved disposition of obligations and costs; separate provider and deployment authorizations. |
| 7. Record acceptance | Reconcile remaining findings against the canonical readiness ledger and obtain the designated owner's decision. | Exact-version acceptance record with responsible reviewers, dates and outstanding conditions. |

Use only fictional records until the applicable release gates are satisfied.
Do not transfer private keys or credentials through the repository, browser
artifacts or transaction documentation. Arrange secure authorized custody and
rotation separately. A successful offline installation is one transition
milestone, not authorization to deploy or process real applications.

### Acquisition review closeout

| Workstream | Current evidence | Still required for a final buyer delivery |
| --- | --- | --- |
| Assurance | Automated snapshot and existing protected checks | Final exact-main evidence and a refreshed complete report; independent security and target acceptance remain separate |
| Architecture | System, domain and lifecycle maps with source links | Successor review of actual schema, target topology and applicable threat model |
| Supply chain and rights | Declared inventory and installed-wheel evidence | Final exact-main package, full distribution inventory, external format validation, legal notices and confirmed transfer rights |
| Product showcase | Inspected historical fictional screen selection | Review of actual final candidate; exact-asset and audience approval before external distribution |
| Transition | Seven-stage successor sequence and existing procedures | Independent successor installation and authorized operational exercises; privately confirmed costs, access, rights and obligations |

The five workstreams organize existing implementation and evidence. They
do not expand the release cutline or close product, security or provider
issues. Check the [current open issues](https://github.com/Arete0920/Jirehfinancialaid/issues)
and the canonical readiness ledger before every delivery.

### Acceptance rule

An acquiring team should sign off on the exact delivered revision,
reproducible evidence, verified transfer rights, operational handover and
explicit disposition of outstanding obligations. Technical due diligence is
not itself permission to activate commercial operation.
