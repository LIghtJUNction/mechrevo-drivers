#!/usr/bin/python3 -I
# SPDX-License-Identifier: GPL-2.0-or-later
"""Measure the GM6PX0X graphics link and optionally retain a CUDA context."""

import argparse
from contextlib import contextmanager, ExitStack
import ctypes as ct
import json
import math
from pathlib import Path
import signal
import subprocess
import sys
import time

PORT = "0000:00:01.0"
GPU = "0000:01:00.0"
SYS = Path("/sys")
RATES = {"2.5": 1, "5.0": 2, "8.0": 3, "16.0": 4, "32.0": 5, "64.0": 6}
AER = ("cor", "nonfatal", "fatal")
IDENTITY = {
    "sys_vendor": "MECHREVO",
    "product_name": "Kuangshi16Pro Series GM6PX0X",
    "board_name": "GM6PX0X",
    "bios_version": "N.1.09MRO07",
}
MIB = 1024 * 1024
BUFFER = 8 * MIB
GEN1_X8_LIMIT = 2.0  # 2.5 GT/s * 8 lanes * 8/10 encoding / 8 bits per byte
OK, ERROR, GEN1, SKIP = range(4)


def emit(event, **data):
    print(json.dumps({"event": event, **data}, allow_nan=False), flush=True)


def read(path):
    return path.read_text().strip()


def device(bdf):
    return SYS / "bus/pci/devices" / bdf


def qualify():
    dmi = SYS / "class/dmi/id"
    if any(read(dmi / key) != value for key, value in IDENTITY.items()):
        raise RuntimeError("unqualified machine or BIOS")
    gpu, port = device(GPU), device(PORT)
    if gpu.resolve(strict=True).parent != port.resolve(strict=True):
        raise RuntimeError("unexpected PCI hierarchy")
    for node, vendor, product in ((port, "0x8086", "0x460d"), (gpu, "0x10de", "0x28a0")):
        if (read(node / "vendor"), read(node / "device")) != (vendor, product):
            raise RuntimeError("unexpected PCI device")


def mains():
    ac = SYS / "class/power_supply/AC0"
    return read(ac / "type") == "Mains" and read(ac / "online") == "1"


def errors():
    return {k: int(read(device(PORT) / ("aer_rootport_total_err_" + k))) for k in AER}


def link(bdf, which="current"):
    base = device(bdf)
    speed = read(base / (which + "_link_speed"))
    width = int(read(base / (which + "_link_width")))
    rate = speed.removesuffix(" GT/s PCIe")
    if rate not in RATES or width not in (1, 2, 4, 8):
        raise RuntimeError(f"invalid PCIe reading on {bdf}: {speed} x{width}")
    return RATES[rate], width


def pair():
    return link(PORT), link(GPU)


def status():
    runtime = {bdf: read(device(bdf) / "power/runtime_status") for bdf in (PORT, GPU)}
    data = {"runtime": runtime, "ac": mains()}
    if all(state == "active" for state in runtime.values()):
        data.update(port=link(PORT), gpu=link(GPU), gpu_max=link(GPU, "max"))
    emit("snapshot", **data)
    return OK


class Cuda:
    """Use only the driver ABI. Each process owns its CUDA primary context."""

    def __init__(self):
        self.lib = ct.CDLL("libcuda.so.1")

    def call(self, name, *args):
        result = getattr(self.lib, name)(*args)
        if result:
            raise RuntimeError(f"{name} failed with CUDA error {result}")

    @contextmanager
    def context(self):
        self.call("cuInit", 0)
        dev, ctx = ct.c_int(), ct.c_void_p()
        self.call("cuDeviceGetByPCIBusId", ct.byref(dev), GPU.encode("ascii"))
        self.call("cuDevicePrimaryCtxRetain", ct.byref(ctx), dev)
        try:
            self.call("cuCtxSetCurrent", ctx)
            yield
        finally:
            self.call("cuDevicePrimaryCtxRelease_v2", dev)

    def measure(self, seconds):
        samples = []
        host, gpu, size = ct.c_void_p(), ct.c_uint64(), ct.c_size_t(BUFFER)
        with ExitStack() as cleanup:
            self.call("cuMemAllocHost_v2", ct.byref(host), size)
            cleanup.callback(self.call, "cuMemFreeHost", host)
            self.call("cuMemAlloc_v2", ct.byref(gpu), size)
            cleanup.callback(self.call, "cuMemFree_v2", gpu)
            ct.memset(host, 0x3C, BUFFER)
            for direction, copy, dst, src in (
                ("h2d", "cuMemcpyHtoD_v2", gpu, host),
                ("d2h", "cuMemcpyDtoH_v2", host, gpu),
            ):
                self.call(copy, dst, src, size)
                self.call("cuCtxSynchronize")
                for _ in range(3):
                    start = time.monotonic()
                    count = 0
                    while True:
                        self.call(copy, dst, src, size)
                        count += 1
                        if time.monotonic() - start >= seconds:
                            break
                    self.call("cuCtxSynchronize")
                    elapsed = time.monotonic() - start
                    port, card = pair()
                    samples.append(dict(direction=direction, port=port, gpu=card,
                                        gb_s=round(count * BUFFER / elapsed / 1e9, 3)))
        return samples


def classify(samples):
    if len(samples) != 6 or [s["direction"] for s in samples] != ["h2d"] * 3 + ["d2h"] * 3:
        return SKIP
    if all(s["port"] == s["gpu"] == (4, 8) and
           GEN1_X8_LIMIT < s["gb_s"] < 16 for s in samples):
        return OK
    if all(s["port"] == s["gpu"] == (1, 8) and
           0 < s["gb_s"] <= GEN1_X8_LIMIT for s in samples):
        return GEN1
    return SKIP


def headroom(holding):
    result = subprocess.run(
        ["/usr/bin/nvidia-smi", "-i", GPU, "--query-gpu=temperature.gpu,memory.free",
         "--format=csv,noheader,nounits"], capture_output=True, text=True, timeout=3, check=True,
        env={"LC_ALL": "C"},
    )
    temperature, free = map(float, result.stdout.strip().split(","))
    if not math.isfinite(temperature) or not 0 < temperature < 82:
        return "temperature"
    if not math.isfinite(free) or free < (768 if holding else 1024):
        return "low_vram"
    return None


def gate(baseline, *, holding=False):
    if not mains():
        return "no_ac"
    if errors() != baseline:
        return "aer_changed"
    if holding and pair() != ((4, 8), (4, 8)):
        return "link_changed"
    return headroom(holding)


def observe(guard, seconds, stop):
    if not mains():
        emit("skipped", reason="no_ac")
        return SKIP
    baseline = errors()
    if guard and any(baseline.values()):
        emit("skipped", reason="prior_aer", aer=baseline)
        return SKIP
    reason = gate(baseline)
    if stop.requested or reason:
        emit("skipped", reason=reason or "signal")
        return SKIP
    cuda = Cuda()
    with cuda.context():
        if link(GPU, "max") != (4, 8):
            emit("skipped", reason="unexpected_capability")
            return SKIP
        if stop.requested or not mains():
            emit("skipped", reason="signal" if stop.requested else "no_ac")
            return SKIP
        samples = cuda.measure(0.02 if guard else 0.25)
        verdict = classify(samples)
        reason = gate(baseline, holding=guard and verdict == OK)
        if reason:
            emit("inconclusive", reason=reason, samples=samples)
            return SKIP
        emit({OK: "gen4_x8", GEN1: "gen1_under_load", SKIP: "inconclusive"}[verdict],
             samples=samples, aer=baseline)
        if not guard or verdict != OK or stop.requested:
            return verdict
        # Buffers have already been released. Retain only the idle context.
        emit("holding", seconds=seconds)
        end = time.monotonic() + seconds
        while not stop.wait(min(5, max(0, end - time.monotonic()))):
            if time.monotonic() >= end:
                break
            reason = gate(baseline, holding=True)
            if reason:
                emit("stopping", reason=reason)
                return SKIP
        emit("stopping", reason="signal" if stop.requested else "timeout")
    return OK


class Stop:
    # A signal can interrupt wait itself. Keep the handler free of locks.
    requested = False

    def request(self, *_):
        self.requested = True

    def wait(self, delay):
        deadline = time.monotonic() + delay
        while not self.requested:
            left = deadline - time.monotonic()
            if left <= 0:
                break
            time.sleep(min(left, 0.5))
        return self.requested


def duration(value):
    number = int(value)
    if not 1 <= number <= 14400:
        raise argparse.ArgumentTypeError("expected 1 to 14400 seconds")
    return number


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    sub = cli.add_subparsers(dest="command")
    sub.add_parser("status", help="snapshot without CUDA or nvidia-smi (default)")
    sub.add_parser("probe", help="measure sustained PCIe transfers on AC")
    guard = sub.add_parser("guard", help="experimental AC-only Gen4 context hold")
    guard.add_argument("--seconds", type=duration, default=7200, help="hold time (default 7200)")
    args = cli.parse_args()
    try:
        qualify()
        if args.command in (None, "status"):
            return status()
        stop = Stop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, stop.request)
        return observe(args.command == "guard", getattr(args, "seconds", 0), stop)
    except (OSError, RuntimeError, ValueError, AttributeError, subprocess.SubprocessError) as exc:
        emit("error", detail=str(exc))
        return ERROR


if __name__ == "__main__":
    sys.exit(main())
