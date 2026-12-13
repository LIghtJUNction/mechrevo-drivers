# SDDM greeter fan handoff: offline verification and hardware limits

Review baseline: `9a4b8cac0ba571c189c669091ca477eda5803274` (PR #1).

**Hardware status: unverified.** The exact GM6PX0X DMI/BIOS match is an eligibility
check, not evidence of hardware qualification. This change was not installed,
loaded or exercised on a physical notebook. The existing 62°C entry and 75°C
exit thresholds, AC/session/GPU eligibility, TCC version check and thermald
start condition are unchanged. No new EC addresses, fan limits or profiles are
introduced; the real `/etc/tcc/settings` file is never written by recovery.

The guard creates a root-only runtime recovery marker before publishing the
private settings view. Stopping the guard removes that view but preserves the
marker. A separate recovery unit runs after the guard stops, avoiding a
blocking TCC restart inside the guard's stop job. It retries on failure and
clears the marker only after a completed restart and D-Bus readback matching the
current real settings. On shutdown it does not restart TCC. The marker is
runtime state and does not survive reboot.

The guard and `mechrevo-greeter-fan-recovery.service` must be installed together
with the script, existing timer and TCC drop-in; the recovery unit is triggered
by `OnSuccess`/`OnFailure` and is not independently enabled. The design requires
systemd supporting `OnSuccess=` (v249 or newer). Do not enable the greeter
handoff until the complete unit set has been reviewed and validated.

Offline regression coverage: mock private bind-mount lifetime, failed and
expired system-state/restart requests, stale and unavailable D-Bus readback,
interrupted view publication, unlink failure, restart recovery, user settings
changes, shutdown, pending-state reentry prevention, and existing temperature,
AC, session, GPU and exact firmware boundaries. Domain discovery includes
`test_upstream_release.py` (driver), `test_mechrevo_pcie.py` (power), and
`test_mechrevo_greeter_fan.py` (thermal).

Before hardware acceptance, verify the actual systemd stop/recovery ordering,
private mount removal, tccd readiness and settings readback, fan response and
thermal behavior, login/logout, AC loss, GPU wake, temperature-triggered exit,
interrupted recovery, shutdown and reboot on the exact supported firmware.
Other models and firmware versions remain unverified. Offline mocks and static
unit parsing do not prove physical fan response or thermal safety.
