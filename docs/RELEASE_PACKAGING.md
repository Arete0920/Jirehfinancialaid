# Standalone offline release packaging

Advances [#48](https://github.com/Arete0920/Jirehfinancialaid/issues/48), especially source provenance and repeatable dependency installation. This is **offline acceptance evidence**, not a deployed customer application, a production image, a hosting selection or authorization to release.

The source builder reads only the requested immutable Git commit. It checks every selected archived file against its tracked blob, refuses symlinks and missing required paths, and records the commit, tree, source archive SHA-256 and per-file digests. It does not include untracked files or working-tree edits. Before emitting the archive and manifest, the builder applies the repository presentation guard to every verified selected blob and its path using the same exact-object review rules as the foundation check. The governance policy remains part of this technical acceptance bundle for transparent due diligence; a customer distribution requires its own reviewed inventory and applicable notices. The selected source includes test/demo modules for acceptance and must not be treated as a hardened production distribution.

Run the builder in a Git checkout using Python 3.12:

```bash
python scripts/build_release_bundle.py --revision "$(git rev-parse HEAD)" --output artifacts/offline-bundle
```

The dedicated GitHub workflow downloads only the existing hash-pinned Linux CPython 3.12 binary wheels, installs them in a separate environment without an index, checks dependencies, and imports the packaged closed runtime with ephemeral fictional settings. It checks liveness and the closed route set without connecting to a production database. It also starts the packaged demo using the offline-installed dependencies, checks the loopback presenter page and workspace sign-in, and stops the temporary process. The artifact contains the source tar, source evidence JSON, wheelhouse, installed Python component evidence and SHA256SUMS. The installed inventory compares the fresh isolated environment's distribution metadata against every downloaded wheel, records wheel hashes and declared license fields, and identifies notices inside wheel metadata directories by member name and digest. Environment bootstrap tools are reported separately. The report is covered by the bundle checksums. It does not establish a complete native-library inventory, installed-file integrity, legal license clearance, customer distribution completeness or production acceptance. Review original notices in the retained wheels and independently resolve missing or conflicting declarations before distribution. The source now includes the local demo launcher, browser verifier, onboarding rehearsal and the relevant guides. It also includes the restricted-runtime preflight script and [release acceptance procedures](RELEASE_ACCEPTANCE_PROCEDURES.md), so an authorized operator can use the same verified source for target-environment checks. The packaged preflight help check makes no network connection and is not target acceptance. Verify checksums and trusted exact-commit CI before using it. Artifact retention is seven days; retain final evidence in an approved location.

## Native dependency security checkpoint for commercial distribution

Before commercial distribution, inspect the actual exact-main artifact using
the verifier from a trusted reviewed checkout, not code from the unverified
archive. Obtain the full source commit and outer ZIP digest independently
from the GitHub artifact metadata. Run:

```sh
python scripts/verify_native_security.py /path/to/downloaded-artifact.zip --sha256 "$TRUSTED_ARTIFACT_SHA256" --commit "$TRUSTED_SOURCE_SHA"
```

Retain its JSON result with the existing release evidence. Exit 2 or missing
evidence means HOLD. Exit 0 reports only that the observed versions meet
the reviewed December 1, 2026 OpenSSL floors; it is not security clearance.
Revalidate the advisory policy against current upstream information before
each commercial acceptance, verify native build provenance and actual runtime
linkage, and resolve remaining advisory and license obligations. Unknown
layouts, alternate linked builds and distro backports require a separately
reviewed evidence policy. Do not approve distribution using a stale review.
The fictional acceptance bundle is deliberately still produced even when
commercial distribution is held. No deployment, release, or customer-data
authorization follows from this check.

## Use the packaged guided demonstration

On a trusted Linux or WSL2 workstation with Python 3.12, unpack the verified
artifact, verify `SHA256SUMS` from the artifact directory, and install the
packaged application and preproduction dependencies without an index:

```sh
sha256sum -c SHA256SUMS
tar -xf jireh-source.tar
python3.12 -m venv .venv
.venv/bin/python -m pip install --no-index --find-links wheels --only-binary=:all: --require-hashes -r jireh/requirements.txt -r jireh/requirements-webauthn-ci.txt
.venv/bin/python -m pip check
.venv/bin/python jireh/scripts/run_local_browser_demo.py
```

Follow the included `jireh/docs/LOCAL_BROWSER_DEMO.md` on the same machine
at `http://127.0.0.1:8765/local-demo/`. The presenter uses only the seeded
fictional personas. Never expose the loopback service, enter real records, or
reuse a pre-existing database. Ctrl+C stops the temporary demonstration.

The ordinary Chromium workflow now builds the archive from the actual checked
out Git commit and runs the existing browser suite from extracted source,
rather than introducing a second full browser run. Its evidence includes the
source manifest identifying the tested commit and tree. A PR checkout may be
a GitHub-generated merge commit; final release evidence must identify the
exact protected-main commit. Playwright and Chromium are separately installed
test tools, not included in the offline application wheelhouse. The Linux
wheelhouse is not a native Windows installer. A presenter using a preinstalled
browser does not need Playwright to run the demo.

The offline bundle retains path-filtered PR validation and manual dispatch.
Its automatic main build follows successful same-repository foundation CI on
main, verifies the source is the exact current main commit at admission,
and requires the six independent named, integration-pinned engineering
checks on that SHA to pass. Both jobs check out the trusted workflow commit
(`github.sha`); the completed workflow's event SHA is used only to reject a
mismatch. A pull-request validation package now identifies GitHub's tested
merge commit rather than the fork or PR head. Final protected-main artifacts
continue to identify the exact main commit. Missing, skipped, failed, ambiguous or pending
checks never admit an automatic build; pending checks receive a bounded
recheck. A commit without path-triggered browser evidence may need manual
dispatch after owner coordination. Chromium and dependency workflows retain
their path filters. Changes to the bundle workflow also trigger Chromium so
that a packaging-control change has same-commit browser evidence. The
read-only engineering assurance workflow observes completed automatic or
manually dispatched main bundles, including held or failed results. Changing the canonical `docs/PRODUCTION_READINESS.md`
checkpoint triggers those two workflows. Automatic bundle generation is not
release authorization, dependency certification or deployment. Manual and PR
builds retain their original evidence meaning and must not be represented as
certified merely because packaging passes.
The Chromium workflow also watches `manage.py` and the questionnaire field
catalog, which affect extracted-source browser acceptance. This does not
change required branch protection or authorize deployment. The bundle startup
rehearsal is not a replacement for the Chromium suite. For the final
candidate, obtain the offline-bundle, packaged Chromium and dependency
evidence for the same protected-main SHA. Preserve the owner's November 28
acceptance of the workstation presentation; verify the changed application
journey without reopening that approval.

## Use the restricted persistent acceptance profile

The same source and wheelhouse include the hash-locked Gunicorn server and
the separate customer/operator settings. After verifying and installing the
bundle as above, follow [RESTRICTED_ACCEPTANCE_RUNTIME.md](RESTRICTED_ACCEPTANCE_RUNTIME.md)
to supply the authorized persistent PostgreSQL database, distinct roles,
external keys, exact origins, TLS material, fixture manifest, encrypted object
root and real ClamAV endpoint. Run migrations and the reviewed boundary
installer through the migration login, then start each surface with its own
environment and runtime login:

```sh
cd jireh
PYTHONPATH=src ../.venv/bin/python -m jireh.runtime.restricted_server customer
```

The operator process uses `operator` in place of `customer`. These are separate
supervised processes; the installer and application do not create hosting,
roles, secrets or certificates. The separate
[offline fictional worker](offline_fictional_fixture_worker.md) handles only
explicitly scoped intake and settlement fixtures. No HTTP settlement writer
or commercial payment adapter is included.

For an exact-candidate operational result, exercise the extracted source
against the isolated persistent acceptance environment. Record the source
manifest and dependency hashes with fresh sign-in, retained submitted and
effective evidence, decision readback, actual role refusals and process restart.
Recover encrypted database and object evidence into a fresh isolated target
using the retained content keys and separate backup key. Exclude all session
rows, reinstall the matching reviewed grants after restoration, and require
fresh sign-in. Compare target measurements against the
[approved RPO of at most 24 hours and RTO of at most four hours](https://github.com/Arete0920/Jirehfinancialaid/issues/48#issuecomment-7259034010)
using the [existing execution addendum](https://github.com/Arete0920/Jirehfinancialaid/issues/48#issuecomment-7259184446).
Keep earlier local timings and policy-state receipts unchanged; those tiny
fixture observations do not establish target recovery performance. The bundled
closed-runtime probe retains its original meaning and cannot certify this
writable profile.

This is a source/dependency installation rehearsal, not a platform-specific release build. It does not prove a production WSGI/ASGI server, TLS termination, least-privilege DB access, migration parity, encrypted persistent storage, customer routes, monitoring, backup, restore or rollback. It does not establish secret scanning or a signed build attestation. No host, cloud resource, real school, payment integration or production database is created or changed. Continue to use the canonical production-readiness ledger; D1–D3 and the other environment gates remain NOT TESTED until their independent evidence is available. Run the final exact-SHA build only when coordinated and authorized.
