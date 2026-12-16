# Copyright 2025 TIER IV, INC. All rights reserved.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

#
# ------ pilot-auto related ------ #
#
PILOT_AUTO_PLATFORM = "vnd.tier4.pilot-auto.platform"
PLATFORM_ECU = "vnd.tier4.pilot-auto.platform.ecu"
PLATFORM_ECU_HARDWARE_MODEL = "vnd.tier4.pilot-auto.platform.ecu.hardware-model"
PLATFORM_ECU_HARDWARE_SERIES = "vnd.tier4.pilot-auto.platform.ecu.hardware-series"
PLATFORM_ECU_ARCH = "vnd.tier4.pilot-auto.platform.ecu.architecture"
PILOT_AUTO_PROJECT = "vnd.tier4.pilot-auto.project"
PILOT_AUTO_PROJECT_VERSION = "vnd.tier4.pilot-auto.project.version"
PILOT_AUTO_PROJECT_SOURCE = "vnd.tier4.pilot-auto.project.source-repo"
PILOT_AUTO_PROJECT_COMMIT = "vnd.tier4.pilot-auto.project.release-commit"
PILOT_AUTO_PROJECT_BRANCH = "vnd.tier4.pilot-auto.project.release-branch"

#
# ------ web-auto related ------ #
#
WEB_AUTO_ENV = "vnd.tier4.web-auto.env"
WEB_AUTO_PROJECT = "vnd.tier4.web-auto.project"
WEB_AUTO_PROJECT_ID = "vnd.tier4.web-auto.project-id"
WEB_AUTO_CATALOG = "vnd.tier4.web-auto.catalog"
WEB_AUTO_CATALOG_ID = "vnd.tier4.web-auto.catalog-id"
WEB_AUTO_CICD_RELEASE_ID = "vnd.tier4.web-auto.cicd.release-id"
WEB_AUTO_CICD_RELEASE_NAME = "vnd.tier4.web-auto.cicd.release-name"

#
# ------ OTA related ------ #
#
BUILD_TOOL_VERSION = "vnd.tier4.ota.ota-image-builder.version"
OTA_RELEASE_KEY = "vnd.tier4.ota.release-key"
OTA_IMAGE_CREATED_AT = "vnd.tier4.ota.image.created-at"
OTA_IMAGE_SIGNED_AT = "vnd.tier4.ota.image.signed-at"
OTA_IMAGE_BLOBS_COUNT = "vnd.tier4.ota.image.blobs-count"
OTA_IMAGE_BLOBS_SIZE = "vnd.tier4.ota.image.blobs-size"

#
# ------ partition-based OTA image related ------ #
#
PARTITION_IMAGE_FILESYSTEM = "vnd.tier4.ota.partition-image.filesystem"
PARTITION_IMAGE_VERITY_ROOT_HASH = "vnd.tier4.ota.partition-image.verity.root-hash"
PARTITION_IMAGE_VERITY_HASH_OFFSET = "vnd.tier4.ota.partition-image.verity.hash-offset"
PARTITION_IMAGE_UNCOMPRESSED_DIGEST = (
    "vnd.tier4.ota.partition-image.uncompressed.digest"
)
PARTITION_IMAGE_UNCOMPRESSED_SIZE = "vnd.tier4.ota.partition-image.uncompressed.size"
PARTITION_IMAGE_DELTA_ALGORITHM = "vnd.tier4.ota.partition-image.delta.algorithm"
PARTITION_IMAGE_DELTA_SOURCE_DIGEST = (
    "vnd.tier4.ota.partition-image.delta.source-digest"
)
PARTITION_IMAGE_DELTA_SOURCE_SIZE = "vnd.tier4.ota.partition-image.delta.source-size"
PARTITION_IMAGE_VENDOR_PACKAGE_FORMAT = (
    "vnd.tier4.ota.partition-image.vendor-package.format"
)
PARTITION_IMAGE_VENDOR_PACKAGE_BLOCK_DIGESTS = (
    "vnd.tier4.ota.partition-image.vendor-package.block-digests"
)
PARTITION_IMAGE_FIRMWARE_FORMAT = "vnd.tier4.ota.partition-image.firmware.format"

#
# ------ overlay related ------ #
#
OVERLAY_VERSION = "vnd.tier4.ota.overlay.version"

#
# ------ special hardware related ------ #
#
NVIDIA_JETSON_BSP_VER = "vnd.nvidia.jetson.bsp_ver"

#
# ------ system image related ------ #
#
SYS_IMAGE_BASE_IMAGE = "vnd.tier4.image.base-image"
OS = "vnd.tier4.image.os"
OS_VERSION = "vnd.tier4.image.os.version"
SYS_IMAGE_REGULAR_FILES_COUNT = "vnd.tier4.image.rootfs.regular-files-count"
SYS_IMAGE_NON_REGULAR_FILES_COUNT = "vnd.tier4.image.rootfs.non-regular-files-count"
SYS_IMAGE_DIRS_COUNT = "vnd.tier4.image.rootfs.dirs-count"
SYS_IMAGE_UNIQUE_FILES_COUNT = "vnd.tier4.image.rootfs.unique-files-entries-count"
SYS_IMAGE_UNIQUE_FILES_SIZE = "vnd.tier4.image.rootfs.unique-files-entries-size"
SYS_IMAGE_SIZE = "vnd.tier4.image.rootfs.size"

#
# ------ update agent release package ------ #
#
UPDATE_AGENT_TYPE = "vnd.tier4.ota.update-agent.type"
UPDATE_AGENT_VERSION = "vnd.tier4.ota.update-agent.version"
UPDATE_AGENT_ARCH = "vnd.tier4.ota.update-agent.architecture"
