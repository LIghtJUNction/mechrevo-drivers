"""Execute the upstream release changes against controlled kernel boundaries."""

from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from test_peripheral_driver_failures import function

ROOT = Path(__file__).resolve().parents[1]
CC = shutil.which("cc")


@unittest.skipUnless(CC, "a C compiler is required")
class UpstreamRelease(unittest.TestCase):
    def run_c(self, source, debug=False):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "runtime.c"
            binary = Path(folder) / "runtime"
            path.write_text(source)
            command = [CC, "-std=c11", "-Wall", "-Wextra", "-Werror",
                       "-Wno-unused-parameter", "-fsanitize=undefined",
                       "-fno-sanitize-recover=all"]
            if debug:
                command.append("-DDEBUG")
            result = subprocess.run(command + [str(path), "-o", str(binary)],
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            result = subprocess.run([str(binary)], capture_output=True,
                                    text=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_ctgp_visibility_keeps_managed_groups_and_exact_board_boundaries(self):
        source = (ROOT / "src/tuxedo_nb02_nvidia_power_ctrl/"
                  "tuxedo_nb02_nvidia_power_ctrl.c").read_text()
        # Include the actual array, visibility callback, group and registration.
        body = source[source.index("static struct attribute *power_ctrl_attrs[]"):
                      source.index("static int __init tuxedo_nb02_nvidia_power_ctrl_probe")]
        fixture = r'''
#include <assert.h>
#include <errno.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdio.h>
#include <string.h>
typedef unsigned short umode_t;
#define __unused __attribute__((unused))
#define __init
#define DMI_BOARD_NAME 1
struct kobject { int unused; };
struct attribute { const char *name; umode_t mode; };
struct device_attribute { struct attribute attr; };
struct attribute_group {
    struct attribute **attrs;
    umode_t (*is_visible)(struct kobject *, struct attribute *, int);
};
struct device { struct kobject kobj; };
struct platform_device { struct device dev; };
static struct device_attribute dev_attr_ctgp_offset = {{"ctgp_offset", 0644}};
#ifdef DEBUG
static struct device_attribute dev_attr_ctgp_enable = {{"ctgp_enable", 0600}};
static struct device_attribute dev_attr_db_offset = {{"db_offset", 0640}};
static struct device_attribute dev_attr_db_enable = {{"db_enable", 0600}};
static struct device_attribute dev_attr_tpp_offset = {{"tpp_offset", 0644}};
#endif
static const char *board;
static int dmi_match(int field, const char *expected)
{
    assert(field == DMI_BOARD_NAME);
    return board && strcmp(board, expected) == 0;
}
static int registrations, registration_error;
static const struct attribute_group *registered_group;
static int devm_device_add_group(struct device *dev,
                                 const struct attribute_group *group)
{
    assert(dev);
    ++registrations;
    registered_group = group;
    return registration_error;
}
/* @DRIVER@ */
static void check_visibility(struct platform_device *dev, bool unsupported)
{
    assert(init_sysfs_attrs(dev) == 0);
    assert(registered_group == &power_ctrl_attr_group && registered_group->is_visible);
    int count = 0, hidden = 0;
    for (; registered_group->attrs[count]; ++count) {
        struct attribute *attr = registered_group->attrs[count];
        bool ctgp = !strcmp(attr->name, "ctgp_offset") || !strcmp(attr->name, "ctgp_enable");
        umode_t mode = registered_group->is_visible(&dev->dev.kobj, attr, count);
        assert(mode == (unsupported && ctgp ? 0 : attr->mode));
        hidden += mode == 0;
    }
#ifdef DEBUG
    assert(count == 5 && hidden == (unsupported ? 2 : 0));
#else
    assert(count == 1 && hidden == (unsupported ? 1 : 0));
#endif
}
int main(void)
{
    const char *unsupported[] = {
        "PHxTxX1", "PHxTQx1", "PHxARX1_PHxAQF1", "PH6AG01_PH6AQ71_PH6AQI1",
        "PH4PRX1_PH6PRX1", "PH4PG31", "PH6PG01_PH6PG71", "GXxHRXx",
        "GXxMRXx", "XxHP4NAx", "XxKK4NAx_XxSP4NAx", "XxAR4NAx"
    };
    const char *supported[] = {NULL, "", "GM6PX0X", "GM6BG0Q", "XxAF5xxx", "phxtxx1"};
    struct platform_device dev = {0};
    for (size_t i = 0; i < sizeof(unsupported) / sizeof(unsupported[0]); ++i) {
        char similar[128];
        board = unsupported[i]; check_visibility(&dev, true);
        snprintf(similar, sizeof(similar), "%s-extra", unsupported[i]);
        board = similar; check_visibility(&dev, false);
        snprintf(similar, sizeof(similar), "%s", unsupported[i]);
        similar[strlen(similar) - 1] = '\0';
        board = similar; check_visibility(&dev, false);
    }
    for (size_t i = 0; i < sizeof(supported) / sizeof(supported[0]); ++i) {
        board = supported[i]; check_visibility(&dev, false);
    }
    int before = registrations;
    registration_error = -ENOMEM;
    assert(init_sysfs_attrs(&dev) == -ENOMEM && registrations == before + 1);
    return 0;
}
'''
        for debug in (False, True):
            with self.subTest(debug=debug):
                self.run_c(fixture.replace("/* @DRIVER@ */", body), debug)

    def test_lightbar_7001_commands_stop_on_each_hid_failure(self):
        source = (ROOT / "src/ite_8291_lb/ite_8291_lb.c").read_text()
        body = function(source, "ite8291_write_on") + "\n" + function(source, "ite8291_write_off")
        fixture = r'''
#include <assert.h>
#include <errno.h>
#include <stdint.h>
#include <string.h>
typedef uint8_t u8;
struct hid_device { int product; };
static u8 sent[4][8];
static int calls, fail_at;
static int ite8291_write_control(struct hid_device *dev, u8 *bytes)
{
    assert(dev->product == 0x7001 && calls < 4);
    memcpy(sent[calls++], bytes, 8);
    return calls == fail_at ? -EPIPE : 0;
}
static int ite8291_write_lightbar_mono(struct hid_device *dev, int r, int g, int b, int brightness)
{ assert(0); return -EIO; }
static void msleep(unsigned int milliseconds) { assert(0); }
/* @DRIVER@ */
int main(void)
{
    const u8 on[8] = {0x1a, 0x02, 0x01, 0x04, 0, 0, 0, 1};
    const u8 off[4][8] = {
        {0x12, 0, 3, 0, 0, 0, 0, 0}, {0x08, 5, 0, 0, 0, 0, 0, 0},
        {0x08, 1, 2, 0, 0, 0, 0, 0}, {0x1a, 2, 0, 0, 0, 0, 0, 1}
    };
    struct hid_device dev = {0x7001};
    assert(ite8291_write_on(&dev) == 0 && calls == 1 && !memcmp(sent[0], on, 8));
    calls = 0; fail_at = 1;
    assert(ite8291_write_on(&dev) == -EPIPE && calls == 1);
    for (fail_at = 0; fail_at <= 4; ++fail_at) {
        calls = 0;
        assert(ite8291_write_off(&dev) == (fail_at ? -EPIPE : 0));
        assert(calls == (fail_at ? fail_at : 4));
        assert(!memcmp(sent, off, calls * 8));
    }
    dev.product = 0xffff; calls = 0;
    assert(ite8291_write_on(&dev) == -ENOSYS && calls == 0);
    assert(ite8291_write_off(&dev) == -ENOSYS && calls == 0);
    return 0;
}
'''
        self.run_c(fixture.replace("/* @DRIVER@ */", body))


if __name__ == "__main__":
    unittest.main()
