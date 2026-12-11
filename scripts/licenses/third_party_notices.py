#!/usr/bin/env python3
"""Offline generation and package checks for Aegis-added third-party notices.

Chromium's generated chrome://credits remains required separately. This is not
a complete SBOM, a linker inventory, or a release-qualification decision.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import struct
import subprocess  # nosec B404 - fixed /usr/bin/codesign verification with argument list.
import sys
import zipfile

ROOT = Path(__file__).resolve().parents[2]
ENHANCEMENTS = "apps/browser/overlay/chrome/browser/resources/aegis/enhancements_shared/vendor"
LOCAL_AI = "apps/browser/overlay/chrome/browser/resources/aegis_agent/local_ai"
RULES = "apps/ios/BrowserKit/Resources"
SDK = "scripts/licenses/sdk-licenses"
ACCESS = "scripts/licenses/access-core"
IOS_CORE = "apps/ios/EmbeddedCore"
MAC_CORE = "apps/browser/access-owned-core"
MAC_CORE_LOCK = f"{MAC_CORE}/owned-core-lock.json"
MAC_CORE_HELPER_REL = "Helpers/xray"
MAC_CORE_MANIFEST_REL = "Resources/AegisAccessCore/core-manifest.json"
MAC_CORE_BUILD_CERT_SHA1 = "7C33B517942161311A087CE893D2F1CE9B204B44"
MAC_CORE_BUILD_TEAM_ID = "R3JK7R29AC"
MAC_CORE_DEFAULT_BUILD_REQUIREMENT = (
    f'=anchor apple generic and certificate leaf = H"{MAC_CORE_BUILD_CERT_SHA1}" '
    f'and certificate leaf[subject.OU] = "{MAC_CORE_BUILD_TEAM_ID}"'
)
MACHO_LC_CODE_SIGNATURE = 0x1d
CSMAGIC_EMBEDDED_SIGNATURE = 0xfade0cc0
CSMAGIC_CODEDIRECTORY = 0xfade0c02
MAC_CORE_REQUIRED_FLAGS = (
    "exclusiveLoopbackTcp",
    "parentExitWatch",
    "parentHeldListenerLease",
    "systemAllocatedTcpPort",
    "localHttpNoAuth",
    "localSocks5NoAuth",
)
GPLV3 = "scripts/licenses/geosite/xtls-gpl-3.0.txt"
MEDIA_LICENSES = "scripts/licenses/media"
FFMPEG_LGPL = f"{MEDIA_LICENSES}/ffmpeg-lgpl-2.1.txt"
OPENH264_LICENSE = f"{MEDIA_LICENSES}/openh264-LICENSE.txt"
GO_COMPANION_LICENSES = {
    "github.com/juju/ratelimit": (
        "GNU GPL v3 (accompanies the LGPLv3 under section 4(b))", GPLV3),
    "github.com/klauspost/compress": ("Finite State Entropy (BSD terms)", f"{ACCESS}/finite-state-entropy-BSD.txt"),
    "github.com/molecule-man/go-brrr": ("Arm Optimized Routines (MIT terms)", f"{ACCESS}/arm-optimized-routines-MIT.txt"),
    "github.com/refraction-networking/utls": ("quic-go (MIT terms)", f"{ACCESS}/quic-go-MIT.txt"),
}
IOS_OUTPUT = "apps/ios/AegisApp/ThirdPartyNotices.txt"
MAC_OUTPUT = "apps/browser/MACOS_THIRD_PARTY_NOTICES.txt"
JS_LICENSES = ["markdown-it-LICENSE", "DOMPurify-LICENSE", "task-lists-LICENSE",
               "acorn-LICENSE", "highlight-LICENSE"]


def read(root, relative):
    path = root / relative
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"Missing or symlinked notice input: {relative}")
    return path.read_bytes()


def sdk_records(root):
    records = json.loads(read(root, f"{SDK}/manifest.json"))
    pins = json.loads(read(root, "apps/ios/Aegis.xcodeproj/project.xcworkspace/xcshareddata/swiftpm/Package.resolved"))["pins"]
    expected = {(p["identity"], p["state"]["version"], p["state"]["revision"], p["location"]) for p in pins}
    actual = {(p["identity"], p["version"], p["revision"], p["repository"]) for p in records}
    if expected != actual or len(records) != len(expected):
        raise ValueError("Swift Package pins changed; refresh the SDK license inventory")
    for item in records:
        for notice in [item, *item.get("additionalNotices", [])]:
            name = notice["file"]
            if Path(name).name != name:
                raise ValueError("Invalid SDK license filename")
            if hashlib.sha256(read(root, f"{SDK}/{name}")).hexdigest() != notice["sha256"]:
                raise ValueError(f"SDK license hash mismatch: {item['identity']} / {name}")
    return records


def access_core_records(root):
    records = json.loads(read(root, f"{ACCESS}/manifest.json"))
    if not records:
        raise ValueError("Access-core license inventory is empty")
    for item in records:
        name = item["file"]
        if Path(name).name != name:
            raise ValueError("Invalid access-core license filename")
        if hashlib.sha256(read(root, f"{ACCESS}/{name}")).hexdigest() != item["sha256"]:
            raise ValueError(f"Access-core license hash mismatch: {item['identity']}")
        for key in ("identity", "version", "license", "commit", "repository", "url"):
            if not item.get(key):
                raise ValueError(f"Access-core license missing {key}: {name}")
    return records


def go_runtime_records(root, platform):
    inventory = json.loads(read(root, f"{ACCESS}/go-runtime.json"))
    if platform == "ios":
        lock = json.loads(read(root, f"{IOS_CORE}/embedded-core-lock.json"))
        go_version = lock["toolchain"]["go"]
        for name in ("go.mod", "go.sum"):
            actual = hashlib.sha256(read(root, f"{IOS_CORE}/bridge/{name}")).hexdigest()
            if actual != inventory["iosInputs"][name]:
                raise ValueError(f"iOS Go pins changed in {name}; refresh the Access runtime license inventory")
    else:
        raw_lock = read(root, MAC_CORE_LOCK)
        if hashlib.sha256(raw_lock).hexdigest() != inventory["macosLockSha256"]:
            raise ValueError("macOS core pins changed; refresh the Access runtime license inventory")
        go_version = json.loads(raw_lock)["toolchain"]["go"]
    if go_version != inventory["goVersion"]:
        raise ValueError("Go toolchain changed; refresh the Access runtime license inventory")
    modules = [item for item in inventory["modules"] if platform == "ios" or item["macos"]]
    paths = [item["module"] for item in modules]
    if len(paths) != len(set(paths)) or "github.com/xtls/xray-core" not in paths:
        raise ValueError("Invalid Access runtime license inventory")
    for records in [inventory["goNotices"], *(item["notices"] for item in modules)]:
        if not records:
            raise ValueError("Missing Access runtime license materials")
        for notice in records:
            name = notice["file"]
            if Path(name).name != name:
                raise ValueError("Invalid Access runtime license filename")
            if hashlib.sha256(read(root, f"{ACCESS}/{name}")).hexdigest() != notice["sha256"]:
                raise ValueError(f"Access runtime license hash mismatch: {name}")
    return inventory, modules


def verify_go_notice_sources(root, materials, upstream):
    for item in materials:
        relative = PurePosixPath(item["upstreamFile"])
        if relative.is_absolute() or ".." in relative.parts or not relative.parts:
            raise ValueError(f"Invalid upstream notice path: {relative}")
        source = read(upstream, relative)
        if lines := item.get("lines"):
            first, last = lines
            if not 1 <= first <= last <= len(source.splitlines()):
                raise ValueError(f"Invalid notice line range: {relative}")
            source = b"".join(source.splitlines(keepends=True)[first - 1:last])
        if source != read(root, f"{ACCESS}/{item['file']}"):
            raise ValueError(f"Access runtime notice differs from its pinned source: {relative} in {upstream.name}")


def notice_section(root, title, path, attribution=""):
    return (f"\n{'=' * 72}\n{title}\nSource file: {path}\n\n" + attribution
            + read(root, path).decode("utf-8").rstrip() + "\n")


def render_access_runtime(platform, root=ROOT):
    sections = ["\nAccess runtime open-source notices\n"]

    def append_license(label, path):
        sections.append(f"\n{label}:\n\n" + read(root, path).decode("utf-8").rstrip() + "\n")

    def include_go(title, materials, source):
        first, *rest = materials
        # Keep each dependency's source and primary license together in the
        # existing per-component notice view. Preserve additional notice texts.
        sections.append(notice_section(root, title, f"{ACCESS}/{first['file']}", source + "\n\n"))
        for item in rest:
            append_license(f"Upstream {item['upstreamFile']}", f"{ACCESS}/{item['file']}")

    inventory, modules = go_runtime_records(root, platform)
    xray = next(item for item in access_core_records(root) if item["identity"] == "Xray-core")
    for item in modules:
        title = f"{item['module']} {item['version']}"
        source = f"Source code for this version: {item['source']}"
        if archive := item.get("sourceArchive"):
            source += f"\nGo module source archive: {archive}"
        if item["module"] == "github.com/xtls/xray-core":
            if xray["commit"][:12] != item["version"].rsplit("-", 1)[-1]:
                raise ValueError("Xray notice version differs from the Go module pin")
            title = f"Xray-core {xray['version']} — {xray['license']}"
            if platform == "macos":
                source += ("\nThe macOS binary uses the above upstream revision plus the Aegis patch.\n"
                           "The covered source, including the modified files, is available under MPL-2.0.\n"
                           f"Patch, source lock and build instructions: {inventory['macosSourceSnapshot']}")
        include_go(title, item["notices"], source)
        if companion := GO_COMPANION_LICENSES.get(item["module"]):
            append_license(*companion)
    include_go(f"Go {inventory['goVersion']} — runtime and standard library", inventory["goNotices"],
               f"Source code for this version: https://go.dev/dl/go{inventory['goVersion']}.src.tar.gz")
    return "\n".join(sections)


def render(platform, root=ROOT, *, bundled_xray=False):
    sections = ["GCSA Aegis — Third-party licenses and acknowledgements\n",
                "Third-party works retain their own licenses. These notices do not change those licenses.\n"]

    def include(title, path, attribution=""):
        sections.append(notice_section(root, title, path, attribution))

    include("Web enhancements — component versions and sources", f"{ENHANCEMENTS}/NOTICE.txt")
    for name in JS_LICENSES:
        include(name, f"{ENHANCEMENTS}/{name}")
    if platform == "macos":
        sections.append("\nChromium and its bundled dependencies: open chrome://credits in Aegis.\n"
                        "The following notices supplement, and do not replace, Chromium's generated credits.\n")
        include(
            "FFmpeg (Chromium Chrome-branded media configuration) — LGPL-2.1-or-later",
            FFMPEG_LGPL,
            "Chromium builds FFmpeg with ffmpeg_branding=\"Chrome\" (CONFIG_GPL=0, CONFIG_NONFREE=0,\n"
            "CONFIG_VERSION3=0) under the GNU Lesser General Public License version 2.1 or later.\n"
            "Full file-level notices are also embedded in chrome://credits (third_party/ffmpeg/CREDITS.chromium).\n"
            "Upstream source: https://chromium.googlesource.com/chromium/third_party/ffmpeg.git\n"
            "Pinned Chromium/FFmpeg DEPS and Aegis build scripts: https://github.com/gcsagroup/aegis-browser\n"
            "(see apps/browser/CHROMIUM_VERSION, apps/browser/CHROMIUM_COMMIT, apps/browser/args/,\n"
            "apps/browser/patches/, and apps/browser/scripts/).\n"
            "Relinking & source availability (LGPL v2.1 Section 6): macOS release builds statically link\n"
            "FFmpeg into the browser framework (macOS development component builds ship libffmpeg.dylib;\n"
            "Windows x64 builds ship a standalone ffmpeg.dll). Corresponding FFmpeg, Chromium, and Aegis\n"
            "source code and build instructions are provided in the repositories above; for at least three\n"
            "years from distribution, recipients may also request corresponding relinkable source/build\n"
            "materials via https://github.com/gcsagroup/aegis-browser/issues.\n"
            "Debugging permission (LGPL v2.1 Section 6): notwithstanding any other terms, you may modify\n"
            "FFmpeg for your own use and reverse engineer this software to the extent required to debug\n"
            "such modifications.\n"
            "IJG acknowledgment: portions of FFmpeg (libavcodec/jfdctfst.c, libavcodec/jfdctint_template.c,\n"
            "libavcodec/jrevdct.c) are based in part on the work of the Independent JPEG Group (IJG).\n"
            "Patent notice: FFmpeg's LGPL v2.1+ license does not grant or imply patent licenses for\n"
            "H.264/AVC, AAC, HEVC/H.265, or other third-party patented media formats.\n\n",
        )
        include(
            "OpenH264 (Cisco Systems) — BSD-2-Clause",
            OPENH264_LICENSE,
            "Bundled by Chromium when proprietary_codecs = true (media_use_openh264).\n"
            "Upstream source: https://github.com/cisco/openh264 · https://www.openh264.org/\n"
            "Important patent notice (per Chromium third_party/openh264/README.chromium): while the\n"
            "OpenH264 source code is licensed under BSD-2-Clause, other license(s) may apply to compiled\n"
            "binaries (e.g. MPEG-LA / Via LA H.264 patents). No patent license is granted or implied.\n"
            "Host OS hardware media codecs (such as Apple VideoToolbox) remain governed by OS terms.\n\n",
        )
        include("libtorrent-rasterbar 2.1.1 — BSD-3-Clause — https://www.libtorrent.org/",
                "apps/browser/overlay/third_party/aegis_libtorrent/LICENSE")
        for title, name in [("libtorrent upstream complete license and component notices", "UPSTREAM_LICENSE.txt"),
                            ("Apple Public Source License 2.0", "APSL-2.0.txt"),
                            ("Bundled routing-header source availability", "SOURCE_OFFER.txt")]:
            include(title, f"apps/browser/overlay/third_party/aegis_libtorrent/{name}")
        include("Boost headers used by the libtorrent integration — Boost Software License 1.0",
                "apps/browser/overlay/third_party/aegis_libtorrent/BOOST_LICENSE_1_0.txt")
        for title, name in [("libtorrent bundled try_signal — BSD-3-Clause", "TRY_SIGNAL_LICENSE.txt"),
                            ("libtorrent bundled ed25519 — public-domain and zlib declarations", "ED25519_LICENSE.txt")]:
            include(title, f"apps/browser/overlay/third_party/aegis_libtorrent/{name}")
        include("Local translation and model runtime — sources and modifications", f"{LOCAL_AI}/NOTICE.txt")
        for name in ["bergamot/LICENSE", "vendor/fzstd-LICENSE", "vendor/js-md5-LICENSE", "vendor/onnxruntime-web-LICENSE", "vendor/onnxruntime-web-NOTICES"]:
            include(name, f"{LOCAL_AI}/{name}")
        sections.append("\nBergamot modified source is distributed in the Aegis source repository:\n"
                        "https://github.com/gcsagroup/aegis-browser/tree/ea594be84df63c0514b94f9ab3873b36a2af3752/"
                        "apps/browser/overlay/chrome/browser/resources/aegis_agent/local_ai/bergamot\n"
                        "Downloaded model weights have separate notices and are not covered by this inventory.\n")
        if bundled_xray:
            sections.append(render_access_runtime("macos", root))
    elif platform == "ios":
        include(
            "GeoSite standard data — sources and licenses",
            GPLV3,
            "The unmodified standard geosite.dat is shipped in the iOS app. It provides the domestic and overseas rule inputs.\n"
            "Distribution: https://github.com/XTLS/Xray-rules-dat/releases/tag/20261203192555\n"
            "Pinned converter source, included input data, and input download scripts: "
            "https://github.com/XTLS/Xray-rules-dat/tree/71449413dd268821143695c5bf3720545f392e63\n"
            "Upstream release workflow: "
            "https://github.com/XTLS/Xray-rules-dat/blob/20261203192555/.github/workflows/release.yml\n"
            "The release identifies the converter revision. It does not include a snapshot of every downloaded rule input.\n"
            "The GeoSite tools have their own MIT terms. The data comes from the following sources.\n"
            "V2Fly Domain List Community — MIT — https://github.com/v2fly/domain-list-community\n"
            "GFWList data — LGPL-2.1 — https://github.com/gfwlist/gfwlist/blob/master/list.txt\n"
            "Iran-v2ray-rules — GPL-3.0 — https://github.com/Chocolate4U/Iran-v2ray-rules\n"
            "DynX-AntiBan-Domains — MIT — https://github.com/MrDevAnony/DynX-AntiBan-Domains\n"
            "Re:filter lists — https://github.com/1andrevich/Re-filter-lists\n"
            "Iran sanctioned domains — https://github.com/armanlife/iran-sanctioned-domains\n"
            "RunetFreedom domains — https://github.com/runetfreedom/russia-domains-list\n"
            "Antifilter.Download community list — https://community.antifilter.download/list/domains.lst\n\n"
            "XTLS project license — GPL-3.0 — https://github.com/XTLS/Xray-rules-dat/blob/20261203192555/LICENSE\n\n",
        )
        include("V2Fly Domain List Community and inherited GeoSite tools — MIT",
                f"{ACCESS}/v2fly-domain-list-community.txt",
                "Inherited license: https://github.com/XTLS/Xray-rules-dat/blob/71449413dd268821143695c5bf3720545f392e63/LICENSE-inherited\n\n")
        include("GFWList data — LGPL-2.1", "scripts/licenses/geosite/gfwlist-lgpl-2.1.txt",
                "Source project: https://github.com/gfwlist/gfwlist\n"
                "The encoding and conversion scripts are available in the XTLS source linked above.\n\n")
        include("EasyList and EasyPrivacy — The EasyList authors", f"{RULES}/FILTER-LICENSE.txt")
        include("NoCoin — Hosh — https://github.com/hoshsadiq/adblock-nocoin-list", f"{RULES}/nocoin-LICENSE.txt")
        include("Phishing Block List — The Block List Project", f"{RULES}/phishing-LICENSE.txt")
        include("Rule snapshot provenance", f"{RULES}/security-rules-sources.json")
        sections.append("\nPublic Suffix List — MPL-2.0\n"
                        "The unmodified source list is included in AegisPolicyKit.framework/public_suffix_list.dat.\n"
                        "Source snapshot: https://github.com/publicsuffix/list/blob/"
                        "3929462652695bad04f0a27afb600974014a3c8b/public_suffix_list.dat\n")
        include("Mozilla Public License 2.0 (Public Suffix List)", f"{LOCAL_AI}/bergamot/LICENSE")
        sections.append(render_access_runtime("ios", root))
        reference = next(item for item in access_core_records(root) if item["identity"] == "libXray")
        include(f"libXray {reference['version']} — {reference['license']} (reference only)",
                f"{ACCESS}/{reference['file']}",
                f"Source reference: {reference['repository']}/tree/{reference['commit']}\n"
                "The iOS app links the Aegis bridge to Xray-core. It does not link libXray.\n\n")
        sections.append("\nSwift Package SDK notices\n"
                        "This section preserves the repository license for every resolved package, including optional dependencies.\n"
                        "It is not an assertion that each package is linked into this app.\n"
                        "Repository source licenses do not establish the license of precompiled SDK binaries.\n"
                        "Google Analytics is not open source; use is also subject to Google's applicable SDK/service terms:\n"
                        "https://developers.google.com/terms and https://firebase.google.com/terms/analytics\n")
        for item in sdk_records(root):
            include(f"{item['identity']} {item['version']}\n{item['url']}", f"{SDK}/{item['file']}")
            for notice in item.get("additionalNotices", []):
                include(f"{notice['component']}\n{notice['url']}", f"{SDK}/{notice['file']}")
    else:
        raise ValueError("Unsupported notice platform")
    return "\n".join(sections).encode("utf-8")


def check_outputs(root=ROOT):
    for platform, path in [("ios", IOS_OUTPUT), ("macos", MAC_OUTPUT)]:
        if read(root, path) != render(platform, root):
            raise ValueError(f"Stale generated notices: {path}; run scripts/licenses/third_party_notices.py generate")
    go_runtime_records(root, "macos")


def ipa_members(root=ROOT):
    """License resources which must survive Xcode's archive/export steps."""
    members = {"Payload/Aegis.app/ThirdPartyNotices.txt": render("ios", root)}
    framework = "Payload/Aegis.app/Frameworks/BrowserKit.framework/"
    for name in ["FILTER-LICENSE.txt", "nocoin-LICENSE.txt", "phishing-LICENSE.txt", "security-rules-sources.json"]:
        members[framework + name] = read(root, f"{RULES}/{name}")
    for name in [*JS_LICENSES, "NOTICE.txt"]:
        members[framework + "enhancements_shared/vendor/" + name] = read(root, f"{ENHANCEMENTS}/{name}")
    members["Payload/Aegis.app/Frameworks/AegisPolicyKit.framework/public_suffix_list.dat"] = read(root, "apps/ios/AegisPolicyKit/Resources/public_suffix_list.dat")
    return members


def verify_ipa(archive, root=ROOT):
    if len(archive.namelist()) != len(set(archive.namelist())):
        raise ValueError("Ambiguous IPA members")
    for name, content in ipa_members(root).items():
        try:
            info = archive.getinfo(name)
        except KeyError as exc:
            raise ValueError(f"Missing IPA license resource: {name}") from exc
        if info.file_size != len(content) or archive.read(info) != content:
            raise ValueError(f"IPA license resource differs from source: {name}")


def _is_macho_header(header):
    if header[:4] in (b"\xfe\xed\xfa\xce", b"\xce\xfa\xed\xfe",
                      b"\xfe\xed\xfa\xcf", b"\xcf\xfa\xed\xfe"):
        return True
    byte_order = {
        b"\xca\xfe\xba\xbe": "big",
        b"\xbe\xba\xfe\xca": "little",
        b"\xca\xfe\xba\xbf": "big",
        b"\xbf\xba\xfe\xca": "little",
    }.get(header[:4])
    return bool(byte_order and len(header) == 8 and 1 <= int.from_bytes(header[4:], byte_order) <= 16)


def _has_macho_slice_code_signature(data, offset=0, size=None):
    if size is None:
        size = len(data) - offset
    if size < 28 or offset < 0 or offset + size > len(data):
        return False
    magic = data[offset:offset + 4]
    if magic == b"\xcf\xfa\xed\xfe":
        endian, header_size = "<", 32
    elif magic == b"\xfe\xed\xfa\xcf":
        endian, header_size = ">", 32
    elif magic == b"\xce\xfa\xed\xfe":
        endian, header_size = "<", 28
    elif magic == b"\xfe\xed\xfa\xce":
        endian, header_size = ">", 28
    else:
        return False
    if size < header_size:
        return False
    ncmds, sizeofcmds = struct.unpack_from(endian + "II", data, offset + 16)
    cmds_end = offset + header_size + sizeofcmds
    if cmds_end > offset + size:
        return False
    pos = offset + header_size
    sig_loc = None
    for _ in range(ncmds):
        if pos + 8 > cmds_end:
            return False
        cmd, cmdsize = struct.unpack_from(endian + "II", data, pos)
        if cmdsize < 8 or pos + cmdsize > cmds_end:
            return False
        if cmd == MACHO_LC_CODE_SIGNATURE:
            if cmdsize != 16 or sig_loc is not None:
                return False
            dataoff, datasize = struct.unpack_from(endian + "II", data, pos + 8)
            sig_loc = (dataoff, datasize)
        pos += cmdsize
    if sig_loc is None:
        return False
    dataoff, datasize = sig_loc
    if dataoff < header_size + sizeofcmds or datasize < 12 or dataoff + datasize > size:
        return False
    sb_start = offset + dataoff
    sb_magic, sb_len, sb_count = struct.unpack_from(">III", data, sb_start)
    if sb_magic != CSMAGIC_EMBEDDED_SIGNATURE or sb_len < 12 or sb_len > datasize:
        return False
    if sb_count == 0 or 12 + sb_count * 8 > sb_len:
        return False
    has_code_directory = False
    for index in range(sb_count):
        slot_type, blob_off = struct.unpack_from(">II", data, sb_start + 12 + index * 8)
        if blob_off < 12 + sb_count * 8 or blob_off + 8 > sb_len:
            return False
        if slot_type == 0:
            cd_magic, cd_len = struct.unpack_from(">II", data, sb_start + blob_off)
            if cd_magic != CSMAGIC_CODEDIRECTORY or cd_len < 8 or blob_off + cd_len > sb_len:
                return False
            has_code_directory = True
    return has_code_directory


def has_macho_code_signature(data):
    if len(data) < 8:
        return False
    magic = data[:4]
    if magic in (b"\xca\xfe\xba\xbe", b"\xbe\xba\xfe\xca",
                 b"\xca\xfe\xba\xbf", b"\xbf\xba\xfe\xca"):
        is_64 = magic in (b"\xca\xfe\xba\xbf", b"\xbf\xba\xfe\xca")
        endian = ">" if magic in (b"\xca\xfe\xba\xbe", b"\xca\xfe\xba\xbf") else "<"
        nfat = struct.unpack_from(endian + "I", data, 4)[0]
        if not 1 <= nfat <= 16:
            return False
        arch_size = 32 if is_64 else 20
        if 8 + nfat * arch_size > len(data):
            return False
        for index in range(nfat):
            base = 8 + index * arch_size
            if is_64:
                slice_off, slice_size = struct.unpack_from(endian + "QQ", data, base + 8)
            else:
                slice_off, slice_size = struct.unpack_from(endian + "II", data, base + 8)
            if not _has_macho_slice_code_signature(data, slice_off, slice_size):
                return False
        return True
    return _has_macho_slice_code_signature(data)


def _validate_framework_xray_manifest(
    manifest_path,
    actual_sha256,
    expected_source_sha256,
    *,
    require_source_field=True,
):
    manifest = json.loads(manifest_path.read_text("utf-8"))
    if not isinstance(manifest, dict):
        raise ValueError("Bundled macOS Xray has no matching license and source record")
    source_value = (manifest.get("sourceArtifactSha256")
                    if require_source_field
                    else manifest.get("sourceArtifactSha256", expected_source_sha256))
    if (manifest.get("schemaVersion") != 2 or
            manifest.get("binaryRelativePath") != MAC_CORE_HELPER_REL or
            "binaryPath" in manifest or
            manifest.get("binarySha256") != actual_sha256 or
            source_value != expected_source_sha256 or
            not all(manifest.get(flag) is True for flag in MAC_CORE_REQUIRED_FLAGS)):
        raise ValueError("Bundled macOS Xray has no matching license and source record")


def build_signing_requirement(identity, team):
    if not isinstance(identity, str) or not re.fullmatch(r"[0-9A-Fa-f]{40}", identity):
        raise ValueError("Invalid signing identity fingerprint")
    if not isinstance(team, str) or not re.fullmatch(r"[A-Z0-9]{10}", team):
        raise ValueError("Invalid signing team identifier")
    return (
        f'=anchor apple generic and certificate leaf = H"{identity.upper()}" '
        f'and certificate leaf[subject.OU] = "{team}"'
    )


def verify_framework_xray_codesign(
    version_dir,
    binary,
    requirements=None,
    *,
    codesign_bin="/usr/bin/codesign",
):
    if not requirements:
        requirements = (MAC_CORE_DEFAULT_BUILD_REQUIREMENT,)
    codesign_path = Path(codesign_bin)
    if not codesign_path.is_absolute() or not codesign_path.is_file():
        raise ValueError("Bundled macOS Xray has no authenticated signing provenance")
    versions_dir = version_dir.parent
    framework_dir = versions_dir.parent
    if (versions_dir.name != "Versions" or versions_dir.is_symlink() or
            not framework_dir.name.endswith(".framework") or
            framework_dir.is_symlink() or not framework_dir.is_dir()):
        raise ValueError("Invalid bundled macOS Xray path")
    for requirement in requirements:
        if not isinstance(requirement, str) or not requirement:
            continue
        ok = True
        for target in (binary, framework_dir):
            # Fixed codesign verification with explicit argument arrays; shell disabled.
            # nosemgrep: dangerous-subprocess-use-audit, dangerous-subprocess-use-tainted-env-args
            result = subprocess.run(  # nosec B603
                [str(codesign_path), "--verify", "--deep", "--strict",
                 "--test-requirement", requirement, str(target)],
                shell=False,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=30,
            )
            if result.returncode != 0:
                ok = False
                break
        if ok:
            return
    raise ValueError("Bundled macOS Xray has no authenticated signing provenance")


def discover_framework_xray_helpers(bundle):
    contents = bundle / "Contents"
    if contents.is_symlink() or not contents.is_dir():
        return []
    frameworks_dir = contents / "Frameworks"
    admitted_versions = set()
    entries = []
    if frameworks_dir.is_symlink():
        raise ValueError("Invalid bundled macOS Xray path")
    if frameworks_dir.is_dir():
        for framework in sorted(frameworks_dir.iterdir()):
            if not framework.name.endswith(".framework"):
                continue
            if framework.is_symlink() or not framework.is_dir():
                raise ValueError("Invalid bundled macOS Xray path")
            versions_dir = framework / "Versions"
            if versions_dir.is_symlink():
                raise ValueError("Invalid bundled macOS Xray path")
            if not versions_dir.is_dir():
                continue
            for version_dir in sorted(versions_dir.iterdir()):
                if version_dir.name == "Current" and version_dir.is_symlink():
                    continue
                if version_dir.is_symlink() or not version_dir.is_dir():
                    raise ValueError("Invalid bundled macOS Xray path")
                helpers_dir = version_dir / "Helpers"
                resources_dir = version_dir / "Resources"
                core_dir = resources_dir / "AegisAccessCore"
                binary = helpers_dir / "xray"
                manifest = core_dir / "core-manifest.json"
                for candidate in (helpers_dir, resources_dir, core_dir, binary, manifest):
                    if candidate.is_symlink():
                        raise ValueError("Invalid bundled macOS Xray path")
                has_core_files = binary.exists() or manifest.exists() or core_dir.exists()
                if not has_core_files:
                    continue
                if not binary.is_file():
                    raise ValueError("Invalid bundled macOS Xray path")
                admitted_versions.add(version_dir.resolve())
                entries.append((version_dir, binary, manifest))
    # Reject any misplaced Helpers/xray or AegisAccessCore outside an admitted
    # Framework version directory so packaging cannot omit notices or signing.
    for dirpath, dirnames, filenames in os.walk(contents, followlinks=False):
        current = Path(dirpath)
        kept = []
        for name in dirnames:
            child = current / name
            if child.is_symlink():
                if name in ("AegisAccessCore", "AegisAlphaAccess"):
                    raise ValueError("Invalid bundled macOS Xray path")
                continue
            kept.append(name)
            if name == "AegisAccessCore" and child.parent.parent.resolve() not in admitted_versions:
                raise ValueError("Invalid bundled macOS Xray path")
        dirnames[:] = kept
        for name in filenames:
            if name == "xray" and current.name == "Helpers":
                if current.parent.resolve() not in admitted_versions:
                    raise ValueError("Invalid bundled macOS Xray path")
    return entries


def verify_framework_xray_helper(
    version_dir,
    binary,
    manifest_path,
    expected_source_sha256,
    *,
    allow_signed=False,
    require_manifest=False,
    signed_provenance_verifier=None,
):
    for candidate in (version_dir, version_dir / "Helpers", binary,
                      version_dir / "Resources", version_dir / "Resources/AegisAccessCore",
                      manifest_path):
        if candidate.is_symlink():
            raise ValueError("Invalid bundled macOS Xray path")
    if not binary.is_file():
        raise ValueError("Invalid bundled macOS Xray path")
    payload = binary.read_bytes()
    actual_sha256 = hashlib.sha256(payload).hexdigest()
    if actual_sha256 == expected_source_sha256:
        if manifest_path.exists():
            if not manifest_path.is_file():
                raise ValueError("Invalid bundled macOS Xray path")
            _validate_framework_xray_manifest(
                manifest_path, actual_sha256, expected_source_sha256, require_source_field=False
            )
        elif require_manifest:
            raise ValueError("Missing sealed runtime manifest for bundled Helpers/xray")
        return actual_sha256
    if not allow_signed:
        raise ValueError("Bundled macOS Xray has no matching license and source record")
    if not has_macho_code_signature(payload) or not manifest_path.is_file():
        raise ValueError("Bundled macOS Xray has no matching license and source record")
    _validate_framework_xray_manifest(
        manifest_path, actual_sha256, expected_source_sha256, require_source_field=True
    )
    verifier = signed_provenance_verifier or verify_framework_xray_codesign
    verifier(version_dir, binary)
    return actual_sha256


def seal_framework_xray_manifest(version_dir, expected_source_sha256):
    helpers_dir = version_dir / "Helpers"
    binary = helpers_dir / "xray"
    resources_dir = version_dir / "Resources"
    core_dir = resources_dir / "AegisAccessCore"
    manifest_path = core_dir / "core-manifest.json"
    for candidate in (version_dir, helpers_dir, binary, resources_dir, core_dir, manifest_path):
        if candidate.is_symlink():
            raise ValueError("Invalid bundled macOS Xray path")
    if not binary.is_file():
        raise ValueError("Invalid bundled macOS Xray path")
    payload = binary.read_bytes()
    if not has_macho_code_signature(payload):
        raise ValueError("Bundled macOS Xray helper is not a signed Mach-O executable")
    signed_sha256 = hashlib.sha256(payload).hexdigest()
    resources_dir.mkdir(exist_ok=True)
    core_dir.mkdir(exist_ok=True)
    manifest = {
        "schemaVersion": 2,
        "binaryRelativePath": MAC_CORE_HELPER_REL,
        "binarySha256": signed_sha256,
        "sourceArtifactSha256": expected_source_sha256,
        "exclusiveLoopbackTcp": True,
        "parentExitWatch": True,
        "parentHeldListenerLease": True,
        "systemAllocatedTcpPort": True,
        "localHttpNoAuth": True,
        "localSocks5NoAuth": True,
    }
    manifest_path.write_bytes((json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8"))
    return manifest_path


def bundled_macos_xray(bundle, root, *, allow_signed=False, signed_provenance_verifier=None):
    assets = list((bundle / "Contents").rglob("AegisAlphaAccess"))
    framework_helpers = discover_framework_xray_helpers(bundle)
    if not assets and not framework_helpers:
        return False
    lock = json.loads(read(root, MAC_CORE_LOCK))
    expected_sha256 = lock["artifact"]["sha256"]
    for directory in assets:
        binary = directory / "xray"
        if directory.is_symlink() or binary.is_symlink() or not binary.is_file():
            raise ValueError("Invalid bundled macOS Xray path")
        if hashlib.sha256(binary.read_bytes()).hexdigest() != expected_sha256:
            raise ValueError("Bundled macOS Xray has no matching license and source record")
    for version_dir, binary, manifest_path in framework_helpers:
        verify_framework_xray_helper(
            version_dir,
            binary,
            manifest_path,
            expected_sha256,
            allow_signed=allow_signed,
            signed_provenance_verifier=signed_provenance_verifier,
        )
    return True


def install_macos(
    bundle,
    root=ROOT,
    *,
    verified_product=False,
    allow_signed_xray=False,
    signed_provenance_verifier=None,
):
    if bundle.is_symlink():
        raise ValueError("Symlink in staged macOS application path")
    # macOS temporary directories may have the system /var -> /private/var alias.
    # Resolve the chosen bundle, then reject symlinks inside that bundle.
    bundle = bundle.resolve()
    directory = bundle / "Contents/Resources"
    output = directory / "AegisThirdPartyNotices.txt"
    source_output = directory / "AegisLibtorrentRouteSource.txt"
    for path in [output, source_output, directory, bundle / "Contents"]:
        if path.is_symlink():
            raise ValueError(f"Symlink in bundle notice path: {path}")
    if not bundle.is_dir():
        raise ValueError("Missing staged macOS application")
    has_xray = bundled_macos_xray(
        bundle,
        root,
        allow_signed=allow_signed_xray,
        signed_provenance_verifier=signed_provenance_verifier,
    )
    base = read(root, MAC_OUTPUT)
    if not verified_product and render("macos", root) != base:
        raise ValueError("Stale generated macOS notices at the product revision")
    contents = base
    if has_xray:
        runtime_root = root
        inventory = root / ACCESS / "go-runtime.json"
        if verified_product and not inventory.exists() and not inventory.is_symlink():
            if read(root, MAC_CORE_LOCK) != read(ROOT, MAC_CORE_LOCK):
                raise ValueError("Bundled macOS Xray has no matching license and source record")
            runtime_root = ROOT
        contents += ("\n" + render_access_runtime("macos", runtime_root)).encode("utf-8")
    directory.mkdir(parents=True, exist_ok=True)
    output.write_bytes(contents)
    source_output.write_bytes(read(root, "apps/browser/overlay/third_party/aegis_libtorrent/UPSTREAM_ROUTE_H.txt"))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=["generate", "check", "install-macos", "verify-ipa"])
    parser.add_argument("artifact", type=Path, nargs="?")
    parser.add_argument("--allow-signed-xray", action="store_true",
                        help="Accept a previously signed Helpers/xray after codesign provenance verification")
    parser.add_argument("--signing-identity", default=None,
                        help="40-hex leaf certificate SHA-1 fingerprint for --allow-signed-xray")
    parser.add_argument("--signing-team", default=None,
                        help="10-character Apple Team ID for --allow-signed-xray")
    args = parser.parse_intermixed_args(argv)
    if args.operation != "install-macos" and (
        args.allow_signed_xray or args.signing_identity is not None or args.signing_team is not None
    ):
        parser.error("Signed Xray options are only valid with install-macos")
    if (args.signing_identity is None) != (args.signing_team is None):
        parser.error("--signing-identity and --signing-team must be provided together")
    if args.signing_identity is not None and not args.allow_signed_xray:
        parser.error("--signing-identity and --signing-team require --allow-signed-xray")
    if args.operation == "generate":
        for platform, path in [("ios", IOS_OUTPUT), ("macos", MAC_OUTPUT)]:
            (ROOT / path).write_bytes(render(platform))
    elif args.operation == "check":
        check_outputs()
    elif args.artifact is None:
        parser.error("artifact is required")
    elif args.operation == "install-macos":
        verifier = None
        if args.allow_signed_xray and args.signing_identity is not None:
            requirement = build_signing_requirement(args.signing_identity, args.signing_team)
            verifier = lambda version_dir, binary: verify_framework_xray_codesign(
                version_dir, binary, (requirement,)
            )
        install_macos(
            args.artifact,
            allow_signed_xray=args.allow_signed_xray,
            signed_provenance_verifier=verifier,
        )
    else:
        with zipfile.ZipFile(args.artifact) as archive:
            verify_ipa(archive)
    print("Aegis third-party notice check passed (not full release acceptance)")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, zipfile.BadZipFile) as error:
        sys.exit(str(error))
