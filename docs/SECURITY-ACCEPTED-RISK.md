# Accepted security risk — container image — bulletproof-metrics-engine

Generated 2026-11-04 (1.2.1) from a `trivy image --severity HIGH,CRITICAL` scan of the release image.
Base OS: debian 13.7.

These HIGH/CRITICAL findings are in **base operating-system packages for which the distribution has published no fixed version**. They cannot be removed by upgrading. They are accepted until a fix ships; rebuild with `docker build --no-cache` to pick the fix up (the Dockerfile upgrades OS packages at build time, but a cached build reuses the old upgrade layer).
By release-process rule (not a CI job), any vulnerability that HAS a fix, and any vulnerability in an application (language) dependency, blocks a release instead and is never listed here.

Accepted: **45** (CRITICAL 0, HIGH 45).

| Severity | Package | Installed | CVE |
|---|---|---|---|
| HIGH | bsdutils | 1:2.41.5-0+deb13u1 | CVE-2026-76642 |
| HIGH | bsdutils | 1:2.41.5-0+deb13u1 | CVE-2026-78408 |
| HIGH | bsdutils | 1:2.41.5-0+deb13u1 | CVE-2026-78409 |
| HIGH | bsdutils | 1:2.41.5-0+deb13u1 | CVE-2026-78410 |
| HIGH | libacl1 | 2.3.2-2+b1 | CVE-2026-54369 |
| HIGH | libblkid1 | 2.41.5-0+deb13u1 | CVE-2026-76642 |
| HIGH | libblkid1 | 2.41.5-0+deb13u1 | CVE-2026-78408 |
| HIGH | libblkid1 | 2.41.5-0+deb13u1 | CVE-2026-78409 |
| HIGH | libblkid1 | 2.41.5-0+deb13u1 | CVE-2026-78410 |
| HIGH | liblastlog2-2 | 2.41.5-0+deb13u1 | CVE-2026-76642 |
| HIGH | liblastlog2-2 | 2.41.5-0+deb13u1 | CVE-2026-78408 |
| HIGH | liblastlog2-2 | 2.41.5-0+deb13u1 | CVE-2026-78409 |
| HIGH | liblastlog2-2 | 2.41.5-0+deb13u1 | CVE-2026-78410 |
| HIGH | libmount1 | 2.41.5-0+deb13u1 | CVE-2026-76642 |
| HIGH | libmount1 | 2.41.5-0+deb13u1 | CVE-2026-78408 |
| HIGH | libmount1 | 2.41.5-0+deb13u1 | CVE-2026-78409 |
| HIGH | libmount1 | 2.41.5-0+deb13u1 | CVE-2026-78410 |
| HIGH | libncursesw6 | 6.5+20250216-2 | CVE-2025-69720 |
| HIGH | libsmartcols1 | 2.41.5-0+deb13u1 | CVE-2026-76642 |
| HIGH | libsmartcols1 | 2.41.5-0+deb13u1 | CVE-2026-78408 |
| HIGH | libsmartcols1 | 2.41.5-0+deb13u1 | CVE-2026-78409 |
| HIGH | libsmartcols1 | 2.41.5-0+deb13u1 | CVE-2026-78410 |
| HIGH | libsqlite3-0 | 3.46.1-7+deb13u2 | CVE-2026-119373 |
| HIGH | libsystemd0 | 257.13-1~deb13u1 | CVE-2026-16742 |
| HIGH | libtinfo6 | 6.5+20250216-2 | CVE-2025-69720 |
| HIGH | libudev1 | 257.13-1~deb13u1 | CVE-2026-16742 |
| HIGH | libuuid1 | 2.41.5-0+deb13u1 | CVE-2026-76642 |
| HIGH | libuuid1 | 2.41.5-0+deb13u1 | CVE-2026-78408 |
| HIGH | libuuid1 | 2.41.5-0+deb13u1 | CVE-2026-78409 |
| HIGH | libuuid1 | 2.41.5-0+deb13u1 | CVE-2026-78410 |
| HIGH | login | 1:4.16.0-2+really2.41.5-0+deb13u1 | CVE-2026-76642 |
| HIGH | login | 1:4.16.0-2+really2.41.5-0+deb13u1 | CVE-2026-78408 |
| HIGH | login | 1:4.16.0-2+really2.41.5-0+deb13u1 | CVE-2026-78409 |
| HIGH | login | 1:4.16.0-2+really2.41.5-0+deb13u1 | CVE-2026-78410 |
| HIGH | mount | 2.41.5-0+deb13u1 | CVE-2026-76642 |
| HIGH | mount | 2.41.5-0+deb13u1 | CVE-2026-78408 |
| HIGH | mount | 2.41.5-0+deb13u1 | CVE-2026-78409 |
| HIGH | mount | 2.41.5-0+deb13u1 | CVE-2026-78410 |
| HIGH | ncurses-base | 6.5+20250216-2 | CVE-2025-69720 |
| HIGH | ncurses-bin | 6.5+20250216-2 | CVE-2025-69720 |
| HIGH | perl-base | 5.40.1-6+deb13u1 | CVE-2026-9538 |
| HIGH | util-linux | 2.41.5-0+deb13u1 | CVE-2026-76642 |
| HIGH | util-linux | 2.41.5-0+deb13u1 | CVE-2026-78408 |
| HIGH | util-linux | 2.41.5-0+deb13u1 | CVE-2026-78409 |
| HIGH | util-linux | 2.41.5-0+deb13u1 | CVE-2026-78410 |
