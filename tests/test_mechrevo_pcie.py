"""Exercise PCIe classification, context lifetime and AC power gates without a GPU."""

import argparse
from contextlib import redirect_stdout
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("pcie", ROOT / "scripts/mechrevo_pcie.py")
pcie = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(pcie)
REAL_MEASURE = pcie.Cuda.measure


def samples(gen=4, speed=10.0):
    return [dict(direction=d, port=(gen, 8), gpu=(gen, 8), gb_s=speed)
            for d in ["h2d"] * 3 + ["d2h"] * 3]


class Topology(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.enterContext(mock.patch.object(pcie, "SYS", Path(tmp.name)))
        self.port = pcie.device(pcie.PORT)
        self.gpu = pcie.device(pcie.GPU)
        self.port.mkdir(parents=True)
        (self.port / pcie.GPU).mkdir()
        self.gpu.symlink_to(self.port / pcie.GPU)
        dmi = pcie.SYS / "class/dmi/id"
        dmi.mkdir(parents=True)
        for name, value in pcie.IDENTITY.items():
            (dmi / name).write_text(value + "\n")
        for node, vendor, device in ((self.port, "0x8086", "0x460d"), (self.gpu, "0x10de", "0x28a0")):
            (node / "vendor").write_text(vendor)
            (node / "device").write_text(device)
            (node / "power").mkdir()
            (node / "power/runtime_status").write_text("suspended")
        pcie.qualify()

    def test_unknown_device_and_wrong_port(self):
        (self.gpu / "device").write_text("0x1234")
        with self.assertRaisesRegex(RuntimeError, "device"):
            pcie.qualify()
        self.gpu.unlink()
        self.gpu.mkdir()
        with self.assertRaisesRegex(RuntimeError, "hierarchy"):
            pcie.qualify()

    def test_unqualified_bios(self):
        (pcie.SYS / "class/dmi/id/bios_version").write_text("unknown")
        with self.assertRaisesRegex(RuntimeError, "BIOS"):
            pcie.qualify()

    def test_suspended_status_does_not_read_link_or_open_cuda(self):
        with mock.patch.object(pcie, "mains", return_value=False), \
                mock.patch.object(pcie, "Cuda") as driver, \
                mock.patch.object(pcie, "subprocess") as smi, redirect_stdout(io.StringIO()) as out:
            self.assertEqual(pcie.status(), pcie.OK)
            self.assertNotIn("gpu", json.loads(out.getvalue()))
            driver.assert_not_called()
            smi.run.assert_not_called()

    def test_link_format_and_unknown_speed(self):
        (self.port / "current_link_width").write_text("8\n")
        speed = self.port / "current_link_speed"
        speed.write_text("2.5 GT/s PCIe\n")
        self.assertEqual(pcie.link(pcie.PORT), (1, 8))
        speed.write_text("Unknown")
        with self.assertRaises(RuntimeError):
            pcie.link(pcie.PORT)


class Diagnosis(unittest.TestCase):
    def test_both_directions_and_all_six_samples_required(self):
        self.assertEqual(pcie.classify(samples()), pcie.OK)
        self.assertEqual(pcie.classify(samples(1, 1.02)), pcie.GEN1)
        for values in ([], samples()[:-1], samples(3), samples(1, 2.1), samples(4, 2.0),
                       samples(4, float("nan")), samples(4, 16)):
            self.assertEqual(pcie.classify(values), pcie.SKIP)
        for key, wrong in (("direction", "d2h"), ("port", (1, 8)), ("gpu", (4, 4)),
                           ("gb_s", 1.99)):
            mixed = samples()
            mixed[0][key] = wrong
            self.assertEqual(pcie.classify(mixed), pcie.SKIP)

    def test_duration_is_bounded(self):
        self.assertEqual(pcie.duration("1"), 1)
        self.assertEqual(pcie.duration("14400"), 14400)
        for value in ("0", "-1", "14401"):
            with self.assertRaises(argparse.ArgumentTypeError):
                pcie.duration(value)

    @mock.patch.object(subprocess, "run")
    def test_no_missing_or_unsafe_telemetry(self, run):
        for row, expected in (("81.99,1024", None), ("82,2048", "temperature"),
                              ("nan,2048", "temperature"), ("30,1023", "low_vram"),
                              ("30,inf", "low_vram")):
            run.return_value.stdout = row
            self.assertEqual(pcie.headroom(False), expected)
        self.assertIn(pcie.GPU, run.call_args.args[0])
        run.return_value.stdout = "55,768"
        self.assertIsNone(pcie.headroom(True))
        run.return_value.stdout = "55,767"
        self.assertEqual(pcie.headroom(True), "low_vram")
        run.return_value.stdout = "N/A,2048"
        with self.assertRaises(ValueError):
            pcie.headroom(False)


class Lifetime(unittest.TestCase):
    def setUp(self):
        self.out = self.enterContext(redirect_stdout(io.StringIO()))
        self.ac = self.enterContext(mock.patch.object(pcie, "mains", return_value=True))
        self.aer = self.enterContext(mock.patch.object(pcie, "errors", return_value={"cor": 0}))
        self.link = self.enterContext(mock.patch.object(pcie, "link", return_value=(4, 8)))
        self.smi = self.enterContext(mock.patch.object(pcie, "headroom", return_value=None))
        self.lib = self.enterContext(mock.patch.object(pcie.ct, "CDLL")).return_value
        for name in ("cuInit", "cuDeviceGetByPCIBusId", "cuDevicePrimaryCtxRetain",
                     "cuCtxSetCurrent", "cuDevicePrimaryCtxRelease_v2"):
            getattr(self.lib, name).return_value = 0
        self.measure = self.enterContext(mock.patch.object(pcie.Cuda, "measure", return_value=samples()))
        self.stop = pcie.Stop()

    def test_no_ac_or_prior_errors_skip_without_gpu(self):
        self.ac.return_value = False
        self.assertEqual(pcie.observe(True, 10, self.stop), pcie.SKIP)
        self.ac.return_value = True
        self.aer.return_value = {"nonfatal": 1}
        self.assertEqual(pcie.observe(True, 10, self.stop), pcie.SKIP)
        self.lib.cuInit.assert_not_called()
        self.smi.assert_not_called()

    def test_gen1_exits_without_hold(self):
        self.measure.return_value = samples(1, 1.01)
        self.assertEqual(pcie.observe(True, 10, self.stop), pcie.GEN1)
        self.assertNotIn("holding", self.out.getvalue())
        self.lib.cuDevicePrimaryCtxRelease_v2.assert_called_once()

    def test_probe_does_not_hold_even_on_gen4(self):
        self.assertEqual(pcie.observe(False, 0, self.stop), pcie.OK)
        self.assertNotIn("holding", self.out.getvalue())
        self.measure.assert_called_once_with(0.25)
        self.lib.cuDevicePrimaryCtxRelease_v2.assert_called_once()

    def test_release_on_signal(self):
        def interrupt(delay):
            self.stop.request()
            return True
        self.stop.wait = interrupt
        self.assertEqual(pcie.observe(True, 10, self.stop), pcie.OK)
        self.assertIn("holding", self.out.getvalue())
        self.assertIn("signal", self.out.getvalue())
        self.lib.cuDevicePrimaryCtxRelease_v2.assert_called_once()
        self.assertEqual(self.lib.cuDeviceGetByPCIBusId.call_args.args[1], pcie.GPU.encode())

    def test_timeout_releases_context(self):
        with mock.patch.object(pcie.time, "monotonic", side_effect=[0, 0, 0, 11, 11]):
            self.assertEqual(pcie.observe(True, 10, self.stop), pcie.OK)
        self.assertIn("timeout", self.out.getvalue())
        self.lib.cuDevicePrimaryCtxRelease_v2.assert_called_once()

    def test_lost_ac_errors_drop_and_memory_pressure_release(self):
        for change, reason in (("ac", "no_ac"), ("aer", "aer_changed"),
                               ("link", "link_changed"), ("smi", "low_vram")):
            with self.subTest(change=change):
                obj = getattr(self, change)
                previous = obj.return_value

                def fault(delay):
                    obj.return_value = {"ac": False, "aer": {"cor": 1},
                                        "link": (1, 8), "smi": "low_vram"}[change]
                    return False
                self.stop.wait = fault
                self.assertEqual(pcie.observe(True, 10, self.stop), pcie.SKIP)
                self.assertIn(reason, self.out.getvalue().splitlines()[-1])
                self.lib.cuDevicePrimaryCtxRelease_v2.assert_called_once()
                self.lib.reset_mock()
                obj.return_value = previous

    def test_telemetry_timeout_still_releases(self):
        self.smi.side_effect = [None, subprocess.TimeoutExpired("nvidia-smi", 3)]
        with self.assertRaises(subprocess.TimeoutExpired):
            pcie.observe(True, 10, self.stop)
        self.lib.cuDevicePrimaryCtxRelease_v2.assert_called_once()

    def test_cuda_copy_failure_unwinds_in_reverse_order(self):
        self.enterContext(mock.patch.object(pcie.Cuda, "measure", REAL_MEASURE))
        self.enterContext(mock.patch.object(pcie.ct, "memset"))
        for name in ("cuMemAllocHost_v2", "cuMemAlloc_v2", "cuMemFree_v2", "cuMemFreeHost"):
            getattr(self.lib, name).return_value = 0
        self.lib.cuMemcpyHtoD_v2.return_value = 700
        with self.assertRaisesRegex(RuntimeError, "CUDA error 700"):
            pcie.observe(False, 0, self.stop)
        self.assertEqual([c[0] for c in self.lib.mock_calls[-3:]],
                         ["cuMemFree_v2", "cuMemFreeHost", "cuDevicePrimaryCtxRelease_v2"])


if __name__ == "__main__":
    unittest.main()
