# Private native candidate retention

This reusable workflow preserves the previously successful combined source-build recipe while removing the historical application SHA, pinning the PostgreSQL source checksum, admitting only current protected-main source with all six exact-head checks, and retaining the **same tested archive** in an owner-controlled private caller. It is not an automatic commercial release, a hosted deployment or an authorization to distribute binary components.

## Required operator decisions

- Establish and authorize a dedicated private repository owned by Arete0920 with protected main. Do not use the public application repository or another product's repository for candidate bytes.
- Approve the private repository's access, artifact retention, billing and durable private storage. The Actions artifacts expire after seven days.
- Before keyless signing, approve publication of the signing workload identity and artifact digest to the public Sigstore transparency log. No artifact bytes or credentials belong in that log. If disclosure is not authorized, use a separately approved private signing authority; do not silently change trust policy.
- Complete native license, system-library inventory, upstream support, maintenance and commercial distribution review. The alternate build remains on HOLD.

## Call the reviewed workflow

After this workflow is accepted into protected main, pin the reusable workflow reference to the actual accepted workflow commit. In the dedicated **private** repository, create a manual workflow on protected main:

```yaml
name: Jireh private candidate
on:
  workflow_dispatch:
    inputs:
      source_sha:
        required: true
        type: string
permissions:
  contents: read
  actions: read
jobs:
  build:
    uses: Arete0920/Jirehfinancialaid/.github/workflows/private-native-candidate.yml@REPLACE_WITH_REVIEWED_WORKFLOW_COMMIT
    with:
      source_sha: ${{ inputs.source_sha }}
```

Dispatch only once the final source is protected main and exact-source required checks and browser acceptance have passed. If path filtering omitted the browser check for a source-only tooling change, use the existing browser workflow's manual dispatch on that exact main commit; do not substitute an earlier run. The build validates caller privacy, ownership and protection using GitHub API responses, confirms source identity before and after acceptance, and uploads only the original archive bytes after native runtime, PostgreSQL, TLS and extracted browser tests succeed. If either protected main moves, do not relabel the archive as the newer candidate.

Download the retained private artifact and evidence under authorized access. Verify the outer digest and preserve the archive, source commit/tree, workflow run and package evidence together. The archive remains a fictional acceptance candidate; no real-school provisioning, paid submission, hosted certification or commercial use.

## Authentication boundary

Sign the retained archive itself from the authorized private caller after download and exact digest comparison. Use the reviewed Cosign executable pinned to SHA-256 `318a99ade4156a0c4113aa983b46c0a0830fa7896a096c63121ee47b610a94c6` (v3.1.6), with an independently approved workflow identity, issuer and workflow SHA. Run `scripts/verify_candidate_provenance.py` from the trusted application checkout after its own protected acceptance; do not execute a verifier supplied by the candidate being authenticated. Reject modified bytes, incorrect signing identity and source mismatch. Keyless signing requires separate disclosure approval as above.

No public binary upload, payment integration, cloud provisioning, external customer activity, or commercial clearance is included. The historical source build proved feasibility, not bit-for-bit reproducibility; every retained candidate must be tested and verified on its own bytes.
