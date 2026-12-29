# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
SUMMARY = "Opt-in prebuilt ROS 2 Lyrical telemetry agent and observer"
DESCRIPTION = "Packages operator-supplied Linux release bytes for a machine-specific glibc image"
LICENSE = "Apache-2.0"
LIC_FILES_CHKSUM = "file://LICENSE;md5=3b83ef96387f14655fc854ddc3c6bd57"

PACKAGE_ARCH = "${MACHINE_ARCH}"
COMPATIBLE_HOST = "(x86_64|aarch64|arm)-.*-linux.*"
ROSKVA_RELEASE_DIR ?= ""
ROSKVA_GLIBC_LOADER ?= ""
ROSKVA_RELEASE_SHA256 ?= ""
ROSKVA_RELEASE_ZIP ?= "roskva-linux-${@{'arm':'armv7hf'}.get(d.getVar('TARGET_ARCH'),d.getVar('TARGET_ARCH'))}.zip"
PACKAGECONFIG ??= ""
PACKAGECONFIG[observer] = ",,,"
ROSKVA_OBSERVER_RDEPENDS ?= "rclpy rcl-interfaces rosidl-runtime-py"
ROSKVA_RELEASE_FILE = "${ROSKVA_RELEASE_DIR}/${ROSKVA_RELEASE_ZIP}"

python () {
    import re
    if d.getVar('TCLIBC') != 'glibc':
        raise bb.parse.SkipRecipe('the released agent requires glibc')
    if d.getVar('TARGET_ARCH') == 'arm':
        tunes = set(d.getVar('TUNE_FEATURES').split())
        compatible = set(d.getVar('PACKAGE_EXTRA_ARCHS').split()) | tunes
        if ('callconvention-hard' not in tunes or 'bigendian' in tunes or not
            any(v.startswith(('armv7a','armv7ve')) for v in compatible)):
            raise bb.parse.SkipRecipe('ARM release requires a little-endian ARMv7-A/VE hard-float target')
    if not d.getVar('ROSKVA_RELEASE_DIR') or not re.fullmatch('[a-f0-9]{64}', d.getVar('ROSKVA_RELEASE_SHA256')):
        raise bb.parse.SkipRecipe('set ROSKVA_RELEASE_DIR and exact per-machine ROSKVA_RELEASE_SHA256')
}

SRC_URI = "file://stage_release.py file://observer.sh.in"
S = "${WORKDIR}/release"
DEPENDS = "glibc libgcc"
RDEPENDS:${PN}:append:aarch64 = " libgcc"

do_stage_release[file-checksums] += "${ROSKVA_RELEASE_FILE}:True"
do_stage_release[cleandirs] = "${S}"
do_stage_release() {
    python3 "${WORKDIR}/stage_release.py" stage --require-licenses \
        --archive "${ROSKVA_RELEASE_FILE}" --sha256 "${ROSKVA_RELEASE_SHA256}" \
        --arch "${TARGET_ARCH}" --out "${S}" --readelf readelf
}
addtask stage_release after do_unpack before do_configure do_populate_lic

do_configure[noexec] = "1"
do_compile[noexec] = "1"
do_install() {
    python3 "${WORKDIR}/stage_release.py" install --stage "${S}" --dest "${D}" \
        --root "${RECIPE_SYSROOT}" --libdir "${libdir}" --base-libdir "${base_libdir}" \
        --bindir "${bindir}" --libexecdir "${libexecdir}" --loader "${ROSKVA_GLIBC_LOADER}" \
        --observer-wrapper "${WORKDIR}/observer.sh.in" --readelf readelf \
        ${@bb.utils.contains('PACKAGECONFIG', 'observer', '--observer', '', d)}
}

INHIBIT_PACKAGE_STRIP = "1"
INHIBIT_PACKAGE_DEBUG_SPLIT = "1"
PACKAGES =+ "${@bb.utils.contains('PACKAGECONFIG', 'observer', d.getVar('PN') + '-observer', '', d)}"
FILES:${PN}-observer = "${bindir}/roskva-observer ${libexecdir}/roskva/observer ${libexecdir}/roskva/shared_io ${libexecdir}/roskva/adapters"
FILES:${PN} = "${libexecdir}/roskva/LICENSE ${libexecdir}/roskva/NOTICE ${libexecdir}/roskva/THIRD_PARTY_NOTICES.txt ${bindir}/roskva-agent ${libexecdir}/roskva/roskva-agent"
RDEPENDS:${PN}-observer = "${PN} python3-core python3-json python3-logging python3-netclient python3-io python3-threading python3-crypt python3-datetime python3-xml ${ROSKVA_OBSERVER_RDEPENDS}"
