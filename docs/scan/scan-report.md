# Security Scan Report — bulletproof-metrics-engine

**Scanner:** Code Hardener (`standard` profile — 12 code-appropriate scanners:
trivy, gitleaks, opengrep, checkov, grype, syft, oxlint, ruff, bandit, dockle,
hadolint, typos).
**Scan date:** 2026-07-24
**Branch:** `main`
**Final scan ID:** `f1f1cf98-40ed-4d60-b245-0c611fd9a44d`

> **Scope:** this report covers version 1.0.0 source code and its Python
> dependencies as of 2026-07-24. It does not cover the 1.1.0 backfill endpoint or
> the container image. Base-OS findings in the image are listed in
> [../SECURITY-ACCEPTED-RISK.md](../SECURITY-ACCEPTED-RISK.md).

## Result

| | |
|---|---|
| **Score** | **963 / 1000 — "excellent"** |
| **Critical** | **0** ✅ |
| **High** | **0** ✅ |
| Medium | 1 (residual — cosmetic, see below) |
| Low | 12 (informational — licenses / pinned-SHA notes) |
| Info | 23 |
| Secrets (gitleaks) | **PASS — 0 secrets** ✅ |

The first pass scored 800 with **2 HIGH** findings. All HIGH findings were fixed
and a re-scan of the committed fixes confirmed **0 critical / 0 high**.

## Fixes applied (this scan cycle)

| Severity | Scanner / rule | Finding | Fix |
|----------|----------------|---------|-----|
| **HIGH** | opengrep `missing-user` (CWE-250) | `Dockerfile` did not set a `USER`, so the container ran as root. | Added a dedicated non-root user (`appuser`, uid 10001), `chown`ed `/data` and `/app` to it, and set `USER appuser` before the healthcheck/CMD. Verified: `docker run --rm --entrypoint sh <img> -c 'id -un'` → `appuser`. |
| **HIGH** | trivy `DS-0002` | "Image user should not be 'root'" — same root cause as above. | Resolved by the same non-root `USER` change. |
| Medium | grype / trivy `CVE-2025-27516` | `jinja2 3.1.5` — Jinja2 sandbox breakout via the `attr` filter (GHSA-cpwx-vrp4-4pq7). | Bumped `jinja2` to **3.1.6** (advisory `firstPatchedVersion`). |
| Medium | opengrep `github-actions-mutable-action-tag` (CWE-1357) ×2 | `.github/workflows/ci.yml` used mutable tags `actions/checkout@v4` and `actions/setup-python@v5`. | Pinned both to commit SHAs (`actions/checkout@11d5960…` `# v4`, `actions/setup-python@a26af69…` `# v5`). |
| Medium | opengrep `missing-integrity` (CWE-353) | Dashboard loaded Chart.js from a CDN with no subresource-integrity check. | Added `integrity="sha384-…"` (computed from the pinned `chart.js@4.4.1` bytes) and `crossorigin="anonymous"` to the `<script>` tag. |

Medium findings dropped from **6 → 1** and HIGH from **2 → 0** as a result.

## What remains (low-risk, intentionally not changed)

- **1 × Medium — ruff `F401` unused import** (`app/ingest.py:14`, `pathlib.Path`
  imported but unused). This is a cosmetic dead-import lint, not a security or
  correctness issue. It is left in place deliberately: auto-fixing lint warnings
  in bulk risks stripping intentional/defensive code, so residual cosmetic lints
  are documented rather than swept. Removing this single line is safe if desired.
- **12 × Low** — all informational:
  - `syft SBOM-LICENSE-UNKNOWN` on the 7 pinned Python packages and the 2 pinned
    GitHub Actions: syft cannot infer a license from a bare `requirements.txt`
    pin or a pinned action SHA. Real licenses are documented in
    [../SBOM.md](../SBOM.md) (all MIT / BSD-3-Clause).
  - `trivy LICENSE-*` compliance notes (Apache-2.0 on `LICENSE`, BSD-3-Clause on
    jinja2/httpx) — informational license accounting, no action needed.
- **23 × Info** — advisory/context findings, no action required.

## Signed artifacts

Produced from the final clean scan (`f1f1cf98-40ed-4d60-b245-0c611fd9a44d`):

| Artifact | File |
|----------|------|
| Full findings report (Markdown) | [`scan-report-full.md`](scan-report-full.md) |
| SARIF | [`scan-report.sarif.json`](scan-report.sarif.json) |
| in-toto attestation (Ed25519) | [`attestation.json`](attestation.json) |

The attestation is an `in-toto` statement signed with an Ed25519 key
(`ed25519-local`), binding the subject `bulletproof-metrics-engine`
(digest `9dff00ce…`) to this scan. SARIF artifact URIs are repo-relative (no host
paths).

---

Apache-2.0 © 2026 bulletproofsoftware-ai. See [LICENSE](../../LICENSE) and [NOTICE](../../NOTICE).
