# Jireh Financial Aid

**Standalone financial-aid management for Christian and Catholic schools.**

Jireh brings annual household applications, financial evidence, school-configured aid policy, director assessment and decision workflows into a single school-scoped system. It is designed to operate independently of any student information system.

**Release status: preproduction; commercial release is not authorized.** The [production readiness ledger](docs/PRODUCTION_READINESS.md) is the authoritative record of implemented scope, exact-commit verification, remaining acceptance gates and release decisions. Fictional acceptance is not certification for real-family data, live payments or a production environment.

## Product capabilities

| Area | Implemented and exercised within the recorded fictional scope |
| --- | --- |
| Family workspace | Authenticated annual application, multiple children, school-specific questionnaire, save/resume, document evidence, consent and receipt readback |
| Financial aid | Versioned financial evidence and school policies; need, mission, marketing/enrollment, merit and hardship categories |
| Director workspace | Scoped case review, assessment, decisions, budget controls and historical readback |
| School operations | School-scoped access, invitation and two-proof redemption; restricted customer and operator runtime profiles |
| Security and integrity | Encrypted financial evidence, explicit access grants, PostgreSQL integrity constraints, audited transitions and fail-closed boundaries |

See the [readiness ledger](docs/PRODUCTION_READINESS.md) for the precise scope and unresolved requirements for each workflow. No live award, school activation, production deployment, or payment collection is authorized.

## Architecture and verification

- Python 3.12 and Django 5.2 LTS; PostgreSQL 16 integrity tests, with SQLite used for appropriate disposable tests.
- Separate restricted customer and operator profiles with reviewed database roles, scoped sessions and external key configuration.
- Encrypted financial evidence and versioned historical records; controlled corrections preserve the original evidence.
- Protected pull requests, automated foundation checks, browser acceptance and exact-commit source packaging.

The [November 29 application checkpoint](https://github.com/Arete0920/Jirehfinancialaid/commit/3a6a79640b4778a64b1f0e1d521ac4495be7df0d) recorded six passing checks, including 924 PostgreSQL tests and extracted-source Chromium acceptance. These results apply to that commit only. See the [foundation run](https://github.com/Arete0920/Jirehfinancialaid/actions/runs/46318602915), [browser run](https://github.com/Arete0920/Jirehfinancialaid/actions/runs/46318602985), and [presentation run](https://github.com/Arete0920/Jirehfinancialaid/actions/runs/46318602917). Obtain the final candidate's own exact-commit evidence before acceptance.

## Product boundaries

- One $55 fee per school, household and annual application, covering all selected children. Final `SUBMITTED` requires authoritative server-side settlement; client success or payment initiation is insufficient. No live payment adapter or collection is enabled. [Provider authorization hold](https://github.com/Arete0920/Jirehfinancialaid/issues/50).
- Jireh SGO is outside this product. CROWN and other student information systems are optional future integrations, not runtime dependencies.
- No production deployment, real-family processing or real-school provisioning is authorized. All eleven target-environment gates require separate evidence. Do not commit credentials or real family/student data.

## Review and demonstration

| Resource | Purpose |
| --- | --- |
| [Acquisition review guide](https://github.com/Arete0920/Jirehfinancialaid/blob/main/docs/ACQUISITION_REVIEW.md) | Technical due diligence, component evidence, product showcase and ownership transition |
| [Architecture and partner guardrails](https://github.com/Arete0920/Jirehfinancialaid/blob/main/docs/STANDALONE_PARTNER_ARCHITECTURE.md) | System, domain and lifecycle diagrams; independent operation boundaries |
| [Production readiness ledger](docs/PRODUCTION_READINESS.md) | Current scope, dated verification, gates and release authority |
| [Guided demonstration](docs/LOCAL_BROWSER_DEMO.md) | Local, presenter-led fictional walkthrough |
| [Offline acceptance package](docs/RELEASE_PACKAGING.md) | Exact-commit source and dependency verification |
| [Restricted acceptance runtime](docs/RESTRICTED_ACCEPTANCE_RUNTIME.md) | Persistent preproduction environment and role boundaries |
| [Release acceptance procedures](docs/RELEASE_ACCEPTANCE_PROCEDURES.md) | Operational verification and acceptance requirements |
| [Repository presentation and attribution policy](docs/REPOSITORY_PRESENTATION_AND_ATTRIBUTION_POLICY.md) | Governance, factual disclosure and provenance |

Use only the guided, fictional environment for demonstrations. Never expose the local presenter, enter real records or treat a successful walkthrough as commercial certification.

## Development checks

Use Python 3.12 in an isolated environment and install the pinned requirements.

```bash
python -m pip install --only-binary=:all: --require-hashes -r requirements.txt -r requirements-webauthn-ci.txt
PYTHONPATH=src python -m unittest discover -s tests -v
PYTHONPATH=src python -m django makemigrations schools financial_aid --check --dry-run --settings=jireh.schools.test_settings
PYTHONPATH=src python -m django test jireh.schools jireh.financial_aid --settings=jireh.schools.test_settings
python -m compileall -q src tests
```

To rehearse the fictional first-director approval before household invitation:

```bash
PYTHONPATH=src python -m django test jireh.schools.test_first_director_mfa.FirstDirectorOnboardingTests --settings=jireh.schools.test_settings
```

The [repository workflows](https://github.com/Arete0920/Jirehfinancialaid/actions) establish the governed test environment. Disposable test settings must never be deployed.

## Source preservation and governance

Jireh's product owner retains release authority. Automated checks and advisory engineering feedback are not independent human approval. Changes use narrow, reversible pull requests and evidence for the exact commit.

The [CROWN reference repository](https://github.com/Arete0920/Crown-CSMS) is historical source material; only reviewed, appropriately licensed components are transferred. The [retired source-copy proposal](https://github.com/Arete0920/Jirehfinancialaid/pull/1) is not a standalone application. Prior implementation notes remain available in the [November 30 historical README](https://github.com/Arete0920/Jirehfinancialaid/blob/06b7cbbb93b2ad3caf2d5bd1241df54412018322/README.md). Required attribution, licenses and authentic development history remain intact.
