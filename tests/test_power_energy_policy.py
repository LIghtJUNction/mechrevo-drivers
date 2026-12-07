"""Energy policy transactions use a fake host; no real services or sysfs writes."""
import contextlib
import hashlib
import io
import json
import unittest
from unittest import mock
import uuid
import xml.etree.ElementTree as ET

from test_mechrevo_power import FakeHost, POWER


class EnergyPolicyTransactions(unittest.TestCase):
    def setUp(self):
        self.host = FakeHost(self)
        self.controller = self.host.controller
        self.old_hash = POWER.QUALIFIED_THERMALD_SHA256
        target = mock.patch.object(self.host.env, "read_temperature_target", return_value={
            "platform_info_raw": 1 << 30,
            "temperature_target_raw": (100 << 16) | (20 << 24),
            "tjmax_celsius": 100,
            "tcc_offset_celsius": 20,
            "tcc_activation_celsius": 80,
        })
        target.start()
        self.addCleanup(target.stop)

    def state(self):
        return json.loads(self.host.read(POWER.STATE))

    def snapshot(self):
        return {name: self.host.path(name).read_bytes() if self.host.path(name).exists() else None
                for name in (POWER.XML, POWER.DROPIN, POWER.STATE)}

    def install_rebuild(self, qualified=True):
        binary = self.host.write("/usr/bin/thermald", "different isolated stock 2.5.13 rebuild\n")
        binary_hash = hashlib.sha256(binary.read_bytes()).hexdigest()
        rebuilds = mock.patch.object(POWER, "QUALIFIED_THERMALD_REBUILDS",
                                     frozenset((binary_hash,)) if qualified else frozenset())
        rebuilds.start()
        self.addCleanup(rebuilds.stop)
        return binary_hash

    def assert_no_archive(self):
        self.assertFalse(self.host.path(POWER.BACKUP_ROOT).exists())

    def test_explicit_set_requalifies_known_rebuild_and_preserves_initial_ceiling(self):
        self.controller.set_limit(55)
        original = self.state()
        new_hash = self.install_rebuild()
        protected = self.host.protected_controls()
        result = self.controller.set_limit(35, target_celsius=75, polling_seconds=1)
        state = self.state()
        self.assertTrue(result["holding_now"])
        self.assertEqual(result["errors"], [])
        self.assertEqual(state["thermald_sha256"], new_hash)
        self.assertEqual(state["initial_ceiling_uw"], original["initial_ceiling_uw"])
        self.assertEqual(state["initial_limits"], original["initial_limits"])
        self.assertEqual(self.host.limits(), [35_000_000, 35_000_000])
        self.assertEqual(self.host.protected_controls(), protected)
        self.assertNotIn("transaction", state)

    def test_status_and_apply_do_not_implicitly_accept_known_rebuild(self):
        self.controller.set_limit(55)
        self.install_rebuild()
        before = self.snapshot()
        with mock.patch.object(self.host.env, "write_control", wraps=self.host.env.write_control) as writes:
            result = self.controller.status()
            self.assertFalse(result["holding_now"])
            self.assertTrue(result["errors"])
            self.assertEqual(self.snapshot(), before)
            with self.assertRaises(POWER.PowerError):
                self.controller.apply()
        writes.assert_not_called()
        state = self.state()
        self.assertEqual(state["thermald_sha256"], self.old_hash)
        self.assertFalse(state["last_apply"]["success"])
        self.assertEqual(self.host.read(POWER.XML).encode(), before[POWER.XML])
        self.assertTrue(self.host.active)

    def test_unknown_rebuild_rejects_explicit_set_before_any_configuration_write(self):
        self.controller.set_limit(55)
        self.install_rebuild(qualified=False)
        before = self.snapshot()
        with mock.patch.object(self.host.env, "atomic", wraps=self.host.env.atomic) as atomic, \
                mock.patch.object(self.host.env, "write_control", wraps=self.host.env.write_control) as writes:
            with self.assertRaises(POWER.PowerError):
                self.controller.set_limit(35, target_celsius=75, polling_seconds=1)
        atomic.assert_not_called()
        writes.assert_not_called()
        self.assertEqual(self.snapshot(), before)
        self.assertTrue(self.host.active)

        new_hash = hashlib.sha256(self.host.path("/usr/bin/thermald").read_bytes()).hexdigest()
        state = self.state()
        state["thermald_sha256"] = "a" * 64
        self.host.write(POWER.STATE, json.dumps(state))
        before = self.snapshot()
        with mock.patch.object(POWER, "QUALIFIED_THERMALD_REBUILDS", frozenset((new_hash,))), \
                mock.patch.object(self.host.env, "atomic", wraps=self.host.env.atomic) as atomic, \
                mock.patch.object(self.host.env, "write_control", wraps=self.host.env.write_control) as writes:
            with self.assertRaises(POWER.PowerError):
                self.controller.set_limit(35, target_celsius=75, polling_seconds=1)
        atomic.assert_not_called()
        writes.assert_not_called()
        self.assertEqual(self.snapshot(), before)

    def test_known_rebuild_does_not_authorize_overwriting_foreign_configuration(self):
        self.controller.set_limit(55)
        self.install_rebuild()
        self.host.write(POWER.XML, self.host.read(POWER.XML) + "\n<!-- external edit -->\n")
        before = self.snapshot()
        with mock.patch.object(self.host.env, "atomic", wraps=self.host.env.atomic) as atomic, \
                mock.patch.object(self.host.env, "write_control", wraps=self.host.env.write_control) as writes:
            with self.assertRaises(POWER.PowerError):
                self.controller.set_limit(35, target_celsius=75, polling_seconds=1)
        atomic.assert_not_called()
        writes.assert_not_called()
        self.assertEqual(self.snapshot(), before)

    def test_75c_policy_preserves_cooling_range_hysteresis_and_native_fallback_order(self):
        result = self.controller.set_limit(35, target_celsius=75, polling_seconds=1,
                                           rapl_debounce_seconds=0)
        root = ET.fromstring(self.host.read(POWER.XML))
        ranges = {item.findtext("Type"): item
                  for item in root.findall("./Platform/CoolingDevices/CoolingDevice")}
        self.assertEqual(set(ranges), {"rapl_controller", "rapl_controller_mmio"})
        for item in ranges.values():
            self.assertEqual(item.findtext("MinState"), "35000000")
            self.assertEqual(item.findtext("MaxState"), "17500000")
        self.assertEqual(ranges["rapl_controller"].findtext("DebouncePeriod"), "0")
        self.assertIsNone(ranges["rapl_controller_mmio"].find("DebouncePeriod"))
        trip = root.find("./Platform/ThermalZones/ThermalZone/TripPoints/TripPoint")
        self.assertEqual(trip.findtext("Temperature"), "75000")
        self.assertEqual(trip.findtext("Hyst"), "3000")
        self.assertEqual(trip.findtext("SensorType"), "x86_pkg_temp")
        self.assertEqual(trip.findtext("ControlType"), "SEQUENTIAL")
        self.assertEqual([item.findtext("type") for item in trip.findall("CoolingDevice")],
                         ["rapl_controller", "intel_pstate", "intel_powerclamp", "cpufreq", "Processor"])
        self.assertEqual(root.findtext("./Platform/PollingInterval"), "1")
        self.assertTrue(result["holding_now"])
        self.assertTrue(result["temperature_target"]["software_precedes_hardware"])

    def test_unsupported_targets_and_implicit_debounce_dependencies_remain_rejected(self):
        for target, polling, debounce in ((74, 1, None), (76, 1, None), (True, 1, None),
                                          (75, None, 0), (None, 1, 0)):
            with self.subTest(target=target, polling=polling, debounce=debounce):
                with self.assertRaises((POWER.PowerError, ValueError)):
                    self.controller.set_limit(35, target_celsius=target,
                                              polling_seconds=polling,
                                              rapl_debounce_seconds=debounce)
                self.assertEqual(self.snapshot(), {name: None for name in self.snapshot()})
                self.assertEqual(self.host.limits(), [140_000_000, 140_000_000])
        self.assert_no_archive()

    def test_no_backup_set_and_clear_preserve_transactions_without_creating_archive(self):
        self.controller.backup_enabled = False
        result = self.controller.set_limit(35, target_celsius=75, polling_seconds=1)
        self.assertTrue(result["holding_now"])
        self.assertEqual(self.state()["backup"], "not-requested")
        self.assert_no_archive()
        with mock.patch.object(self.host.env, "write_control", wraps=self.host.env.write_control) as writes:
            cleared = self.controller.clear()
        writes.assert_not_called()
        self.assertTrue(cleared["success"])
        self.assertEqual(cleared["backup"], "not-requested")
        self.assertEqual(self.snapshot(), {name: None for name in self.snapshot()})
        self.assertTrue(self.host.active)
        self.assert_no_archive()

    def test_no_backup_restart_failure_restores_previous_policy_and_active_daemon(self):
        self.controller.backup_enabled = False
        self.controller.set_limit(55, target_celsius=90, polling_seconds=1)
        previous_xml = self.host.read(POWER.XML)
        self.host.restart_failures = [True, False]
        with self.assertRaises(POWER.PowerError):
            self.controller.set_limit(35, target_celsius=75, polling_seconds=1)
        self.assertEqual(self.host.read(POWER.XML), previous_xml)
        self.assertEqual(self.state()["cap_uw"], 55_000_000)
        self.assertEqual(self.state()["target_celsius"], 90)
        self.assertNotIn("transaction", self.state())
        self.assertTrue(self.host.active)
        self.assertTrue(self.controller.status()["holding_now"])
        self.assert_no_archive()

    def test_no_backup_orphan_recovery_keeps_thermal_daemon_and_does_not_raise_limits(self):
        self.controller.backup_enabled = False
        self.controller.set_limit(35, target_celsius=75, polling_seconds=1)
        state = self.state()
        transaction = str(uuid.uuid4())
        state["operation_id"] = transaction
        state["transaction"] = {"id": transaction, "operation": "set",
                                "owner": self.host.env.process_identity()}
        self.host.write(POWER.STATE, json.dumps(state))
        identity = self.host.env.process_identity
        with mock.patch.object(self.host.env, "process_identity",
                               side_effect=lambda pid=None: identity() if pid is None else None), \
                mock.patch.object(self.host.env, "write_control", wraps=self.host.env.write_control) as writes:
            result = self.controller.recover()
        writes.assert_not_called()
        self.assertTrue(result["success"])
        self.assertEqual(result["backup"], "not-requested")
        self.assertEqual(self.snapshot(), {name: None for name in self.snapshot()})
        self.assertTrue(self.host.active)
        self.assert_no_archive()

    def test_cli_no_backup_option_reaches_each_mutating_command(self):
        cases = ((["set", "35", "--target-celsius", "75", "--polling-seconds", "1",
                   "--no-backup"], "set_limit"),
                 (["clear", "--no-backup"], "clear"),
                 (["recover", "--no-backup"], "recover"))
        for argv, method in cases:
            with self.subTest(command=argv[0]):
                self.controller.backup_enabled = True
                seen = []

                def invoked(*args, **kwargs):
                    seen.append((self.controller.backup_enabled, args, kwargs))
                    return {"success": True}

                with mock.patch.object(POWER, "PowerController", return_value=self.controller), \
                        mock.patch.object(self.controller, method, side_effect=invoked), \
                        contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(POWER.main(argv), 0)
                self.assertEqual(len(seen), 1)
                self.assertFalse(seen[0][0])
                if method == "set_limit":
                    self.assertEqual(seen[0][1], (35,))
                    self.assertEqual(seen[0][2], {"target_celsius": 75, "polling_seconds": 1,
                                                 "rapl_debounce_seconds": None})

    def test_backup_opt_out_is_not_the_default_for_new_controller(self):
        self.assertTrue(self.controller.backup_enabled)
        self.controller.set_limit(35, target_celsius=75)
        archive = self.host.path(self.state()["backup"])
        self.assertTrue(archive.is_file())
        self.assertTrue(archive.is_relative_to(self.host.path(POWER.BACKUP_ROOT)))

    def test_known_rebuild_restart_failure_restores_prior_policy_with_current_qualification(self):
        self.controller.backup_enabled = False
        self.controller.set_limit(55, target_celsius=90, polling_seconds=1)
        previous_xml = self.host.read(POWER.XML)
        new_hash = self.install_rebuild()
        self.host.restart_failures = [True, False]
        with self.assertRaises(POWER.PowerError):
            self.controller.set_limit(35, target_celsius=75, polling_seconds=1)
        state = self.state()
        self.assertEqual(self.host.read(POWER.XML), previous_xml)
        self.assertEqual(state["cap_uw"], 55_000_000)
        self.assertEqual(state["thermald_sha256"], new_hash)
        self.assertNotIn("transaction", state)
        self.assertTrue(self.host.active)
        self.assertTrue(self.controller.status()["holding_now"])
        self.assert_no_archive()

    def test_binary_changes_again_during_migration_refuses_rollback_without_claiming_success(self):
        self.controller.backup_enabled = False
        self.controller.set_limit(55, target_celsius=90, polling_seconds=1)
        known_hash = self.install_rebuild()
        runner = self.host.env.runner
        restarts = []

        def replace_binary_at_restart(argv):
            if argv == ["systemctl", "restart", "thermald.service"]:
                restarts.append(tuple(argv))
                self.host.write("/usr/bin/thermald", "unqualified binary replaced during migration\n")
            return runner(argv)

        self.host.env.runner = replace_binary_at_restart
        with mock.patch.object(self.host.env, "write_control", wraps=self.host.env.write_control) as writes:
            with self.assertRaisesRegex(POWER.PowerError,
                                        "ROLLBACK FAILED: Requalified thermald changed; rollback refused"):
                self.controller.set_limit(35, target_celsius=75, polling_seconds=1)
        writes.assert_not_called()
        self.assertEqual(len(restarts), 1)
        state = self.state()
        self.assertEqual(state["thermald_sha256"], known_hash)
        self.assertEqual(state["transaction"]["operation"], "set")
        self.assertFalse(state["last_apply"]["success"])
        self.assertFalse(self.controller.status()["holding_now"])
        receipts = [json.loads(path.read_text())
                    for path in self.host.path(POWER.RECEIPTS).glob("*.json")]
        self.assertTrue(any(receipt["operation"] == "set" and not receipt["success"]
                            and "ROLLBACK FAILED" in receipt.get("recovery", "")
                            for receipt in receipts))
        self.assert_no_archive()

    def test_75c_zero_hysteresis_xml_is_rejected_even_with_matching_stored_file_hash(self):
        self.controller.backup_enabled = False
        self.controller.set_limit(35, target_celsius=75, polling_seconds=1)
        xml = self.host.read(POWER.XML)
        self.assertEqual(xml.count("<Hyst>3000</Hyst>"), 1)
        xml = xml.replace("<Hyst>3000</Hyst>", "<Hyst>0</Hyst>")
        self.host.write(POWER.XML, xml)
        state = self.state()
        state["managed_hashes"][POWER.XML] = hashlib.sha256(xml.encode()).hexdigest()
        self.host.write(POWER.STATE, json.dumps(state))
        before = self.snapshot()
        result = self.controller.status()
        self.assertFalse(result["holding_now"])
        self.assertTrue(any("Managed configuration does not match state" in error
                            for error in result["errors"]))
        for operation in (lambda: self.controller.set_limit(35, target_celsius=75, polling_seconds=1),
                          self.controller.clear):
            with mock.patch.object(self.host.env, "atomic", wraps=self.host.env.atomic) as atomic, \
                    mock.patch.object(self.host.env, "write_control", wraps=self.host.env.write_control) as writes:
                with self.assertRaisesRegex(POWER.PowerError, "Managed configuration does not match state"):
                    operation()
            atomic.assert_not_called()
            writes.assert_not_called()
            self.assertEqual(self.snapshot(), before)
        self.assert_no_archive()


if __name__ == "__main__":
    unittest.main()
