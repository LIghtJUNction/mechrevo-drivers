/* SPDX-License-Identifier: GPL-2.0+ */
#ifndef MECHREVO_EC_SENSORS_H
#define MECHREVO_EC_SENSORS_H

#include <linux/types.h>

int mechrevo_ec_fan_temperature(int channel, u8 *degrees);

#endif
