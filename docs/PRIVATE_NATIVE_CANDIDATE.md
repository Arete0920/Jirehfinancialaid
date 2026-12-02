# Private native candidate retention

This reusable workflow preserves the previously successful combined source-build recipe while removing the historical application SHA, pinning the PostgreSQL source checksum, admitting only current protected-main source with all six exact-head checks, and retaining the **same tested archive** in an owner-controlled private caller. It is not an automatic commercial release, a hosted deployment or an authorization to distribute binary components.

## Required operator decisions

- Establish and authorize a dedicated private repository owned by Arete0920 with protected main. Do not use the public application repository or another product's repository for candidate bytes.
- Approve the private repository's access, artifact retention, billing and durable private storage. The Actions artifacts expire after seven days.
- Before keyless signing, approve publication of the signing workload identity and artifact digest to the public Sigstore transparency log. No artifact bytes or credentials belong in that log. If disclosure is not authorized, use a separately approved private signing authority; do not silently change trust policy.
- Complete native license, system-library inventory, upstream support, maintenance and commercial distribution review. The alternate build remains on HOLD.

## Call the reviewed workflow

After this workflow is accepted into protected main, copy [the private caller template](PRIVATE_NATIVE_CALLER.yml) to `.github/workflows/jireh-private-release.yml` in the dedicated **private** repository. Replace its one `REPLACE_WITH_REVIEWED_WORKFLOW_COMMIT` placeholder with the actual accepted workflow commit. Keep the template outside the public executable workflow directory. Protect the caller's main branch before dispatch. The default build-only path does not sign or disclose public transparency-log metadata; an authorized operator must explicitly enable `authorize_public_sigstore_metadata`.

Dispatch only once the final source is protected main and exact-source required checks and browser acceptance have passed. If path filtering omitted the browser check for a source-only tooling change, use the existing browser workflow's manual dispatch on that exact main commit; do not substitute an earlier run. The build validates caller privacy, ownership and protection using GitHub API responses, confirms source identity before and after acceptance, and uploads only the original archive bytes after native runtime, PostgreSQL, TLS and extracted browser tests succeed. If either protected main moves, do not relabel the archive as the newer candidate.

Download the retained private artifact and evidence under authorized access. Verify the outer digest and preserve the archive, source commit/tree, workflow run and package evidence together. The archive remains a fictional acceptance candidate; no real-school provisioning, paid submission, hosted certification or commercial use.

## Authentication boundary

The builder returns the accepted archive SHA-256 and immutable artifact ID. The authorized signing job downloads that ID, checks the digest and signs the exact archive with the pinned Cosign v3.1.6 executable. A separate job without signing permission independently downloads the archive and signature by immutable artifact ID, checks out the exact trusted application source, invokes `scripts/verify_candidate_provenance.py` with the source tree and protected caller workflow identity/SHA, and rejects wrong identity and modified bytes. It retains an authentication-only JSON receipt. Preserve the archive, signature, receipt and build evidence in approved durable private storage before the seven-day expiration. Never execute the verifier supplied by the package itself. Public PR checks do not exercise this reusable private workflow: actual build, signing and independent verification remain necessary. Public Sigstore metadata disclosure requires explicit approval as above.

No public binary upload, payment integration, cloud provisioning, external customer activity, or commercial clearance is included. The historical source build proved feasibility, not bit-for-bit reproducibility; every retained candidate must be tested and verified on its own bytes.
