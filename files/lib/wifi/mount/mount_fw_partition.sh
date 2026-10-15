#!/bin/sh
#
#Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
#SPDX-License-Identifier: BSD-3-Clause-Clear
#

# These helpers are packaged for 256M. Select Kobuk by its device tree;
# the SDX service owns the mountpoint and preserves rootfs/calibration paths.
if [ -r /sys/firmware/devicetree/base/compatible ] &&
        tr '\000' '\n' < /sys/firmware/devicetree/base/compatible |
        grep -qx 'qcom,sdxkova-idp'; then
        # Rootfs-only images may omit the optional partition service.
        [ -e /etc/init.d/wifi_fw_mount ] || exit 0
        [ -x /etc/init.d/wifi_fw_mount ] || exit 1
        exec /etc/init.d/wifi_fw_mount start
fi

# This script will be used in lowmem profiles for FW_UMOUNT feature.
# This helps mounting back the FW Partition to DDR

# Rootfs firmware does not require the optional partition service.
[ -r /etc/init.d/wifi_fw_mount ] || exit 0
. /etc/init.d/wifi_fw_mount
. /lib/functions.sh

check_already_mounted=$(mount | grep -c WIFI_FW)
[ "$check_already_mounted" -gt 0 ] && return

if [ -e /sys/firmware/devicetree/base/MP_256 ] ; then
        echo " WIFI FW mount started " > /dev/console 2>&1
        boot
fi
