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
        exec /etc/init.d/wifi_fw_mount stop
fi

exit 0
