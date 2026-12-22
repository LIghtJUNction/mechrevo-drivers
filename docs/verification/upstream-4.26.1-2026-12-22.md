# TUXEDO v4.26.1 integration

Upstream release: `be20bb8a180ce265f0bf189e9f6e1046bdf908fb`.
Failed synchronization: https://github.com/LIghtJUNction/mechrevo-drivers/actions/runs/50962058650.

The integration retains the downstream Clevo ioctl error contract, raw three-byte duty handling on existing boards, Uniwill fan command/state locks, synchronous failure reporting, PM recovery and EC transaction/cache invariants. Aura Gen5 V7xxTUx exposes one logical fan and mirrors the first duty to the fourth byte; only that board receives the upstream minimum-duty mapping. TUXEDO-branded boards receive the upstream fast restart transport/timing, and the three named TUXEDO short-timer boards receive counter maintenance. Existing MECHREVO restart timing and transport remain unchanged. Selected EC transport calls participate in the existing transaction lock and cache invalidation.

Verification on light, 2026-12-22:
- 457 Uniwill runtime, concurrency, binding, and source tests passed.
- 21 Clevo ioctl runtime tests passed.
- 19 upstream synchronization tests and 2 upstream-release tests passed.
- Kernel module build against 7.3.6-arch1-2 succeeded.

These are compile and hardware-free regression results, not a physical fan or EC timing validation. Modules were not installed or reloaded. Hardware behavior on newly supported TUXEDO models remains unverified; do not infer mechanical speed or thermal safety from successful mocked writes.
