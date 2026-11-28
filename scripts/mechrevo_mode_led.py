#!/usr/bin/python3 -I
# SPDX-License-Identifier: GPL-2.0-or-later
"""Mirror the root tccd service's active GM6PX0X profile to the EC mode byte."""

from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import runpy
import stat
import subprocess
import sys


CONTROL = "/usr/bin/mechrevo-control"
DEVICE_ID = Path("/sys/class/tuxedo_io/tuxedo_io/dev")
LOCK = Path("/run/mechrevo-mode-led.lock")
OPEN_FLAGS = os.O_CLOEXEC | os.O_NOFOLLOW
TCCD = "com.tuxedocomputers.tccd"
TCCD_PATH = "/com/tuxedocomputers/tccd"
DBUS = "org.freedesktop.DBus"
DBUS_PATH = "/org/freedesktop/DBus"


def bus_value(destination, path, interface, method, reply_signature, *args):
    response = subprocess.run(
        ["/usr/bin/busctl", "--system", "--timeout=2s", "--json=short",
         "call", destination, path, interface, method, *args],
        capture_output=True, text=True, encoding="utf-8", timeout=3,
        env={"PATH": "/usr/bin", "LC_ALL": "C.UTF-8"},
    )
    if response.returncode:
        raise RuntimeError(f"{method}: {response.stderr.strip()[:500]}")
    reply = json.loads(response.stdout)
    expected_type = {"s": str, "u": int}[reply_signature]
    if (not isinstance(reply, dict) or reply.get("type") != reply_signature
            or not isinstance(reply.get("data"), list) or len(reply["data"]) != 1
            or type(reply["data"][0]) is not expected_type):
        raise RuntimeError(f"无效的系统总线回执: {method}")
    return reply["data"][0]


def tccd_owner():
    owner = bus_value(DBUS, DBUS_PATH, DBUS, "GetNameOwner", "s", "s", TCCD)
    if re.fullmatch(r":[0-9]+(?:\.[0-9]+)+", owner) is None:
        raise RuntimeError("无效的 tccd 总线连接名")
    return owner


def active_profile(controller, owner):
    payload = bus_value(owner, TCCD_PATH, TCCD, "GetActiveProfileJSON", "s")
    return controller["active_profile_info"](json.loads(payload))[1]


@contextmanager
def open_descriptor(path, flags, mode=0o600):
    fd = os.open(path, flags | OPEN_FLAGS, mode)
    try:
        yield fd
    finally:
        os.close(fd)


def sync_mode_led(controller):
    if not controller["gm6px0x_profile_supported"]():
        raise RuntimeError("性能灯同步只支持已验证的 GM6PX0X 固件")
    with open_descriptor(LOCK, os.O_WRONLY | os.O_CREAT) as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        owner = tccd_owner()
        uid = bus_value(DBUS, DBUS_PATH, DBUS, "GetConnectionUnixUser", "u", "s", owner)
        if uid != 0:
            raise RuntimeError("tccd 必须由 root 运行")
        profile_id = active_profile(controller, owner)
        mode_key = controller["PROFILE_MODE_KEYS"].get(profile_id)
        if mode_key is None:
            raise RuntimeError("当前 tccd 档位没有已知的 EC 模式")
        target = controller["EC_MODE_BYTES"][mode_key]
        with open_descriptor(controller["EC_CONTROL_DEVICE"], os.O_RDWR) as device:
            info = os.fstat(device)
            if not stat.S_ISCHR(info.st_mode) or info.st_uid != 0:
                raise RuntimeError("无效的 tuxedo_io 设备节点")
            actual_id = f"{os.major(info.st_rdev)}:{os.minor(info.st_rdev)}"
            if actual_id != DEVICE_ID.read_text().strip():
                raise RuntimeError("tuxedo_io 设备与内核注册信息不匹配")
            if controller["read_mode_byte"](device) != target:
                if active_profile(controller, owner) != profile_id:
                    raise RuntimeError("性能灯同步前 tccd 档位已变化")
                controller["write_mode_byte"](device, target)
        if tccd_owner() != owner or active_profile(controller, owner) != profile_id:
            raise RuntimeError("性能灯同步期间 tccd 档位或连接已变化")
        return profile_id


def main():
    if len(sys.argv) != 1 or os.geteuid() != 0:
        print("性能灯同步助手需要 root 且不接受参数", file=sys.stderr)
        return 1
    try:
        print(sync_mode_led(runpy.run_path(CONTROL)))
    except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
        print(f"性能灯同步失败: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
