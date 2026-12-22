// SPDX-License-Identifier: GPL-2.0+
/*!
 * Copyright (c) 2021 TUXEDO Computers GmbH <tux@tuxedocomputers.com>
 *
 * This file is part of tuxedo-drivers.
 *
 * This program is free software; you can redistribute it and/or modify
 * it under the terms of the GNU General Public License as published by
 * the Free Software Foundation; either version 2 of the License, or
 * (at your option) any later version.
 *
 * This program is distributed in the hope that it will be useful,
 * but WITHOUT ANY WARRANTY; without even the implied warranty of
 * MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
 * GNU General Public License for more details.
 *
 * You should have received a copy of the GNU General Public License along
 * with this program; if not, see <https://www.gnu.org/licenses/>.
 */

#define pr_fmt(fmt) KBUILD_MODNAME ": " fmt
#include <linux/acpi.h>
#include <linux/module.h>
#include <linux/wmi.h>
#include <linux/version.h>
#include <linux/delay.h>
#include "uniwill_interfaces.h"

#define UNIWILL_EC_REG_LDAT	0x8a
#define UNIWILL_EC_REG_HDAT	0x8b
#define UNIWILL_EC_REG_FLAGS	0x8c
#define UNIWILL_EC_REG_CMDL	0x8d
#define UNIWILL_EC_REG_CMDH	0x8e

#define UNIWILL_EC_BIT_RFLG	0
#define UNIWILL_EC_BIT_WFLG	1
#define UNIWILL_EC_BIT_BFLG	2
#define UNIWILL_EC_BIT_CFLG	3
#define UNIWILL_EC_BIT_DRDY	7

#define UW_EC_BUSY_WAIT_CYCLES 30
#define UW_EC_BUSY_WAIT_DELAY  15

/* Preserve the existing x86_64 request: four-byte argument, one reserved
 * byte, function, and two reserved bytes. */
#define UW_WMI_EC_INPUT_SIZE	8
/* All callers provide a ten-dword response buffer. */
#define UW_WMI_EC_RESPONSE_WORDS	10

static bool uniwill_ec_direct = false;

DEFINE_MUTEX(uniwill_ec_lock);

/*
 * Currently known functions for this are:
 * 0: Write via WMI
 * 1: Read via WMI
 * 5: Apparently used for toggling features. Currently only used for toggling
 * the NB02 local dimming feature (only possible via WMI). It is unclear what
 * other functionalities this might have.
 */
static int uw_wmi_ec_evaluate(u8 function, u32 arg, u32 *return_buffer)
{
	acpi_status status;
	union acpi_object *out_acpi;
	int e_result = 0;
	/* WMI consumes the request synchronously; its fixed eight bytes need
	 * no per-transaction allocation. Keep every reserved byte zero. */
	u8 wmi_arg[UW_WMI_EC_INPUT_SIZE] = { 0 };

	u8 wmi_instance = 0x00;
	u32 wmi_method_id = 0x04;
	struct acpi_buffer wmi_in = { sizeof(wmi_arg), wmi_arg };
	struct acpi_buffer wmi_out = { ACPI_ALLOCATE_BUFFER, NULL };

	if (!return_buffer)
		return -EINVAL;

	memcpy(wmi_arg, &arg, sizeof(arg));
	wmi_arg[5] = function;

	mutex_lock(&uniwill_ec_lock);

	status = wmi_evaluate_method(UNIWILL_WMI_MGMT_GUID_BC, wmi_instance, wmi_method_id, &wmi_in, &wmi_out);
	out_acpi = (union acpi_object *) wmi_out.pointer;

	if (ACPI_FAILURE(status)) {
		pr_err("uniwill_wmi.h: Error evaluating method\n");
		e_result = -EIO;
	} else if (!out_acpi || out_acpi->type != ACPI_TYPE_BUFFER ||
		   !out_acpi->buffer.pointer ||
		   out_acpi->buffer.length < sizeof(u32) ||
		   out_acpi->buffer.length > UW_WMI_EC_RESPONSE_WORDS * sizeof(u32)) {
		pr_err("Invalid WMI EC response\n");
		e_result = -EIO;
	} else {
		memcpy(return_buffer, out_acpi->buffer.pointer, out_acpi->buffer.length);
	}

	mutex_unlock(&uniwill_ec_lock);

	kfree(out_acpi);

	return e_result;
}

/**
 * EC address read through WMI
 */
static int uw_ec_read_addr_wmi(u8 addr_low, u8 addr_high, union uw_ec_read_return *output)
{
	u32 uw_data[UW_WMI_EC_RESPONSE_WORDS];
	u32 arg = ((u32)addr_high << 8) | ((u32)addr_low);

	int ret = uw_wmi_ec_evaluate(UNIWILL_WMI_FUNCTION_READ, arg, uw_data);
	if (ret)
		return ret;

	if (uw_data[0] == 0xfefefefe) {
		pr_err("WMI read error: 0x%02x%02x\n", addr_high, addr_low);
		return -EIO;
	}

	output->dword = uw_data[0];
	// pr_debug("addr: 0x%02x%02x value: %0#4x (high: %0#4x) result: %d\n", addr_high, addr_low, output->bytes.data_low, output->bytes.data_high, ret);
	return ret;
}

/**
 * EC address write through WMI
 */
static int uw_ec_write_addr_wmi(u8 addr_low, u8 addr_high, u8 data_low, u8 data_high, union uw_ec_write_return *output)
{
	u32 uw_data[UW_WMI_EC_RESPONSE_WORDS];
	u32 arg = ((u32)data_high << 24) | ((u32)data_low << 16) |
		  ((u32)addr_high << 8) | ((u32)addr_low);

	int ret = uw_wmi_ec_evaluate(UNIWILL_WMI_FUNCTION_WRITE, arg, uw_data);
	if (ret)
		return ret;

	if (uw_data[0] == 0xfefefefe) {
		pr_err("WMI write error, addr: 0x%02x%02x, data: %0#4x\n", addr_high, addr_low, data_low);
		return -EIO;
	}

	output->dword = uw_data[0];
	return ret;
}

/**
 * Direct EC address read
 */
static int uw_ec_read_addr_direct(u8 addr_low, u8 addr_high, union uw_ec_read_return *output)
{
	union uw_ec_read_return staged = { .dword = 0 };
	int result, cleanup_result, count = 0, polls = 0;
	u8 tmp, flags;
	bool ready = false, bflag = false;

	if (IS_ERR_OR_NULL(output))
		return -EINVAL;
	mutex_lock(&uniwill_ec_lock);
	result = ec_read(UNIWILL_EC_REG_FLAGS, &flags);
	if (result)
		goto unlock;
	if (flags & (1 << UNIWILL_EC_BIT_BFLG)) {
		pr_debug("read: BFLG set\n");
		bflag = true;
	}

	flags |= (1 << UNIWILL_EC_BIT_BFLG);
	/* Even an unsuccessful write may have reached the EC. From this
	 * attempt onward, always try the existing handshake release. */
	result = ec_write(UNIWILL_EC_REG_FLAGS, flags);
	if (result)
		goto cleanup;
	result = ec_write(UNIWILL_EC_REG_LDAT, addr_low);
	if (result)
		goto cleanup;
	result = ec_write(UNIWILL_EC_REG_HDAT, addr_high);
	if (result)
		goto cleanup;

	flags &= ~(1 << UNIWILL_EC_BIT_DRDY);
	flags |= (1 << UNIWILL_EC_BIT_RFLG);
	result = ec_write(UNIWILL_EC_REG_FLAGS, flags);
	if (result)
		goto cleanup;

	for (count = 0; count < UW_EC_BUSY_WAIT_CYCLES; ++count) {
		msleep(UW_EC_BUSY_WAIT_DELAY);
		++polls;
		result = ec_read(UNIWILL_EC_REG_FLAGS, &tmp);
		if (result)
			goto cleanup;
		ready = !!(tmp & (1 << UNIWILL_EC_BIT_DRDY));
		if (ready)
			break;
	}
	/* The final allowed poll is still a successful response. */
	if (!ready) {
		pr_err("uw ec read timeout, addr: 0x%02x%02x\n", addr_high, addr_low);
		result = -EIO;
		goto cleanup;
	}
	result = ec_read(UNIWILL_EC_REG_CMDL, &staged.bytes.data_low);
	if (result)
		goto cleanup;
	result = ec_read(UNIWILL_EC_REG_CMDH, &staged.bytes.data_high);
	if (result)
		goto cleanup;

cleanup:
	cleanup_result = ec_write(UNIWILL_EC_REG_FLAGS, 0x00);
	if (cleanup_result) {
		pr_err("Could not release direct EC read handshake: %d\n", cleanup_result);
		if (!result)
			result = cleanup_result;
	}
	/* Neither a partial response nor an unverified release is success. */
	if (!result)
		*output = staged;
	if (bflag) {
		if (!result)
			pr_debug("addr: 0x%02x%02x value: %0#4x (high: %0#4x) result: %d\n", addr_high, addr_low, staged.bytes.data_low, staged.bytes.data_high, result);
		else
			pr_debug("addr: 0x%02x%02x result: %d\n", addr_high, addr_low, result);
	}
	if (polls > 1)
		pr_debug("read wait count: %i\n", polls);
unlock:
	mutex_unlock(&uniwill_ec_lock);
	return result;
}

/** Direct EC address write; same bounded handshake and error rules. */
static int uw_ec_write_addr_direct(u8 addr_low, u8 addr_high, u8 data_low, u8 data_high, union uw_ec_write_return *output)
{
	union uw_ec_write_return staged = { .dword = 0 };
	int result, cleanup_result, count = 0, polls = 0;
	u8 tmp, flags;
	bool ready = false, bflag = false;

	if (IS_ERR_OR_NULL(output))
		return -EINVAL;
	mutex_lock(&uniwill_ec_lock);
	result = ec_read(UNIWILL_EC_REG_FLAGS, &flags);
	if (result)
		goto unlock;
	if (flags & (1 << UNIWILL_EC_BIT_BFLG)) {
		pr_debug("write: BFLG set\n");
		bflag = true;
	}

	flags |= (1 << UNIWILL_EC_BIT_BFLG);
	/* Even an unsuccessful write may have reached the EC. From this
	 * attempt onward, always try the existing handshake release. */
	result = ec_write(UNIWILL_EC_REG_FLAGS, flags);
	if (result)
		goto cleanup;
	result = ec_write(UNIWILL_EC_REG_LDAT, addr_low);
	if (result)
		goto cleanup;
	result = ec_write(UNIWILL_EC_REG_HDAT, addr_high);
	if (result)
		goto cleanup;
	result = ec_write(UNIWILL_EC_REG_CMDL, data_low);
	if (result)
		goto cleanup;
	result = ec_write(UNIWILL_EC_REG_CMDH, data_high);
	if (result)
		goto cleanup;

	flags &= ~(1 << UNIWILL_EC_BIT_DRDY);
	flags |= (1 << UNIWILL_EC_BIT_WFLG);
	result = ec_write(UNIWILL_EC_REG_FLAGS, flags);
	if (result)
		goto cleanup;

	for (count = 0; count < UW_EC_BUSY_WAIT_CYCLES; ++count) {
		msleep(UW_EC_BUSY_WAIT_DELAY);
		++polls;
		result = ec_read(UNIWILL_EC_REG_FLAGS, &tmp);
		if (result)
			goto cleanup;
		ready = !!(tmp & (1 << UNIWILL_EC_BIT_DRDY));
		if (ready)
			break;
	}
	/* The final allowed poll is still a successful response. */
	if (!ready) {
		pr_err("uw ec write timeout, addr: 0x%02x%02x, value: %0#4x\n", addr_high, addr_low, data_low);
		result = -EIO;
		goto cleanup;
	}
	staged.bytes.addr_low = addr_low;
	staged.bytes.addr_high = addr_high;
	staged.bytes.data_low = data_low;
	staged.bytes.data_high = data_high;

cleanup:
	cleanup_result = ec_write(UNIWILL_EC_REG_FLAGS, 0x00);
	if (cleanup_result) {
		pr_err("Could not release direct EC write handshake: %d\n", cleanup_result);
		if (!result)
			result = cleanup_result;
	}
	/* Neither a partial response nor an unverified release is success. */
	if (!result)
		*output = staged;
	if (bflag)
		pr_debug("addr: 0x%02x%02x value: %0#4x result: %d\n", addr_high, addr_low, data_low, result);
	if (polls > 1)
		pr_debug("write wait count: %i\n", polls);
unlock:
	mutex_unlock(&uniwill_ec_lock);
	return result;
}

static int uw_wmi_read_ec_ram_sel(u16 addr, u8 *data, bool uniwill_ec_direct_overwrite)
{
	int result;
	u8 addr_low, addr_high;
	union uw_ec_read_return output;

	if (IS_ERR_OR_NULL(data))
		return -EINVAL;

	addr_low = addr & 0xff;
	addr_high = (addr >> 8) & 0xff;

	if (uniwill_ec_direct_overwrite) {
		result = uw_ec_read_addr_direct(addr_low, addr_high, &output);
	} else {
		result = uw_ec_read_addr_wmi(addr_low, addr_high, &output);
	}

	if (!result)
		*data = output.bytes.data_low;
	return result;
}


static int uw_wmi_read_ec_ram(u16 addr, u8 *data)
{
	return uw_wmi_read_ec_ram_sel(addr, data, uniwill_ec_direct);
}

static int uw_wmi_write_ec_ram_sel(u16 addr, u8 data, bool uniwill_ec_direct_overwrite)
{
	int result;
	u8 addr_low, addr_high, data_low, data_high;
	union uw_ec_write_return output;

	addr_low = addr & 0xff;
	addr_high = (addr >> 8) & 0xff;
	data_low = data;
	data_high = 0x00;

	if (uniwill_ec_direct_overwrite)
		result = uw_ec_write_addr_direct(addr_low, addr_high, data_low, data_high, &output);
	else
		result = uw_ec_write_addr_wmi(addr_low, addr_high, data_low, data_high, &output);

	return result;
}

static int uw_wmi_write_ec_ram(u16 addr, u8 data)
{
	return uw_wmi_write_ec_ram_sel(addr, data, uniwill_ec_direct);
}

struct uniwill_interface_t uniwill_wmi_interface = {
	.string_id = UNIWILL_INTERFACE_WMI_STRID,
	.read_ec_ram = uw_wmi_read_ec_ram,
	.write_ec_ram = uw_wmi_write_ec_ram,
	.wmi_evaluate = uw_wmi_ec_evaluate,
	.read_ec_ram_sel = uw_wmi_read_ec_ram_sel,
	.write_ec_ram_sel = uw_wmi_write_ec_ram_sel,
};

#if LINUX_VERSION_CODE < KERNEL_VERSION(5, 3, 0)
static int uniwill_wmi_probe(struct wmi_device *wdev)
#else
static int uniwill_wmi_probe(struct wmi_device *wdev, const void *dummy_context)
#endif
{
	int status;

	// Look for for GUIDs used on uniwill devices
	status =
		wmi_has_guid(UNIWILL_WMI_EVENT_GUID_0) &&
		wmi_has_guid(UNIWILL_WMI_EVENT_GUID_1) &&
		wmi_has_guid(UNIWILL_WMI_EVENT_GUID_2) &&
		wmi_has_guid(UNIWILL_WMI_MGMT_GUID_BA) &&
		wmi_has_guid(UNIWILL_WMI_MGMT_GUID_BB) &&
		wmi_has_guid(UNIWILL_WMI_MGMT_GUID_BC);
	
	if (!status) {
		pr_debug("probe: At least one Uniwill GUID missing\n");
		return -ENODEV;
	}

	status = uniwill_add_interface(&uniwill_wmi_interface);
	if (status)
		return status;

	pr_info("interface initialized\n");

	return 0;
}

#if LINUX_VERSION_CODE < KERNEL_VERSION(5, 13, 0)
static int uniwill_wmi_remove(struct wmi_device *wdev)
#else
static void uniwill_wmi_remove(struct wmi_device *wdev)
#endif
{
	pr_debug("uniwill_wmi driver remove\n");
	uniwill_remove_interface(&uniwill_wmi_interface);
#if LINUX_VERSION_CODE < KERNEL_VERSION(5, 13, 0)
	return 0;
#endif
}

static void uniwill_wmi_notify(struct wmi_device *wdev, union acpi_object *obj)
{
	u32 code;

	if (!IS_ERR_OR_NULL(uniwill_wmi_interface.event_callb)) {
		if (obj) {
			if (obj->type == ACPI_TYPE_INTEGER) {
				code = obj->integer.value;
				// Execute registered callback
				uniwill_wmi_interface.event_callb(code);
			} else {
				pr_debug("unknown event type - %d (%0#6x)\n", obj->type, obj->type);
			}
		} else {
			pr_debug("expected ACPI object doesn't exist\n");
		}
	} else {
		pr_debug("no registered callback\n");
	}
}

static const struct wmi_device_id uniwill_wmi_device_ids[] = {
	// Listing one should be enough, for a driver that "takes care of all anyways"
	// also prevents probe (and handling) per "device"
	{ .guid_string = UNIWILL_WMI_EVENT_GUID_2 },
	{ }
};

static struct wmi_driver uniwill_wmi_driver = {
	.driver = {
		.name = UNIWILL_INTERFACE_WMI_STRID,
		.owner = THIS_MODULE
	},
	.id_table = uniwill_wmi_device_ids,
	.probe = uniwill_wmi_probe,
	.remove = uniwill_wmi_remove,
	.notify = uniwill_wmi_notify,
};

module_wmi_driver(uniwill_wmi_driver);

MODULE_AUTHOR("TUXEDO Computers GmbH <tux@tuxedocomputers.com>");
MODULE_DESCRIPTION("Driver for Uniwill WMI interface");
MODULE_LICENSE("GPL");

/*
 * If set to true, the module will use the replicated WMI functions
 * (direct ec_read/ec_write) to read and write to the EC RAM instead
 * of the original (WMI).
 *
 * The original functions didn't use to be
 * preferred since they use large delays in the I/O loop. However,
 * they have proven to be more stable and are therefore set as
 * the current default.
 */
module_param_cb(ec_direct_io, &param_ops_bool, &uniwill_ec_direct, S_IWUSR | S_IRUSR | S_IRGRP | S_IROTH);
MODULE_PARM_DESC(ec_direct_io, "Do not use WMI methods to read/write EC RAM (default: false).");

MODULE_DEVICE_TABLE(wmi, uniwill_wmi_device_ids);
MODULE_ALIAS_UNIWILL_WMI();
