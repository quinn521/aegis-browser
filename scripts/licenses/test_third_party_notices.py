import io
import hashlib
import json
import os
import re
import runpy
import shutil
import struct
import subprocess
import sys
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import warnings
import zipfile

import third_party_notices as notices


def swift_driver_path():
    selected = shutil.which("swift")
    if not selected:
        raise ValueError("Swift driver is unavailable")
    # Preserve argv[0]: Xcode's swift symlink selects driver behavior, whereas
    # invoking its resolved swift-frontend target selects frontend behavior.
    driver = Path(os.path.abspath(selected))
    target = driver.resolve(strict=True)
    if driver.name != "swift" or not target.is_file() or not os.access(target, os.X_OK):
        raise ValueError("Expected an executable Swift driver target")
    return driver


class NoticePackageTests(unittest.TestCase):
    def archive(self, *, missing=None, replaced=None, duplicate=None):
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            for name, data in notices.ipa_members().items():
                if name != missing:
                    archive.writestr(name, (replaced or {}).get(name, data))
            if duplicate:
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore", UserWarning)
                    archive.writestr(duplicate, b"ambiguous alternate notice")
        return zipfile.ZipFile(io.BytesIO(buffer.getvalue()))

    def test_generated_files_match_current_licenses_and_swift_package_pins(self):
        notices.check_outputs()

    def test_access_runtime_keeps_additional_terms_with_their_components(self):
        expected = {
            "github.com/apernet/quic-go ": [b"Ross Oreto"],
            "github.com/juju/ratelimit ": [
                notices.read(notices.ROOT, "scripts/licenses/geosite/xtls-gpl-3.0.txt").rstrip(),
                b"GNU LESSER GENERAL PUBLIC LICENSE",
            ],
            "github.com/klauspost/compress ": [b"Yann Collet", b"Finite State Entropy (BSD terms)"],
            "github.com/refraction-networking/utls ": [
                b"Psiphon Inc.", b"Copyright 2024 The quic-go Authors", b"quic-go (MIT terms)",
                b"Copyright 2022 uTLS Authors", b"Copyright 2023 The uTLS Authors", b"Copyright 2017 Google Inc.",
            ],
            "golang.zx2c4.com/wireguard ": [b"WireGuard LLC"],
            "google.golang.org/protobuf ": [
                b"Copyright 2008 Google Inc.", b"Redistributions in binary form",
                b"Copyright 2008 Google LLC", b"Copyright 2023 Google Inc.",
            ],
            "Go ": [b"Sun Microsystems", b"Lucent Technologies", b"Vita Nuova Holdings"],
        }
        delimiter = "\n" + "=" * 72 + "\n"
        for platform in ("ios", "macos"):
            sections = notices.render_access_runtime(platform).split(delimiter)[1:]
            for name, texts in expected.items():
                with self.subTest(platform=platform, component=name):
                    section = next(part for part in sections if part.startswith(name)).encode()
                    for license_text in texts:
                        self.assertIn(license_text, section)

    def test_historical_ipa_notice_supplement_stays_bound_to_its_published_digest(self):
        path = "scripts/licenses/history/ios-1.0.4-9-access.txt"
        report = notices.read(notices.ROOT, "THIRD_PARTY_NOTICES.md").decode()
        pinned_digest = re.search(rf"\({re.escape(path)}\)\.\nThe supplement has SHA-256 `([0-9a-f]{{64}})`", report)
        self.assertIsNotNone(pinned_digest)
        supplement = notices.read(notices.ROOT, path)
        self.assertEqual(hashlib.sha256(supplement).hexdigest(), pinned_digest[1])
        self.assertIn(b"51122e62d34f09248140e364416d1251dbfa3cb5e6bbd609d85e890c6a60ce40", supplement)

    def test_ios_geosite_notices_distinguish_data_from_encoder_license(self):
        generated = notices.render("ios").decode("utf-8")
        self.assertIn("GeoSite standard data — sources and licenses", generated)
        self.assertIn("GFWList data — LGPL-2.1", generated)
        self.assertIn("https://github.com/gfwlist/gfwlist", generated)
        self.assertNotIn("GeoSite — MIT", generated)

    @unittest.skipUnless(shutil.which("swift"), "Swift is required to exercise the iOS notice parser")
    def test_ios_component_parser_preserves_every_section_and_byte(self):
        # Compile the actual Foundation-only model from the view file, avoiding
        # an Xcode project change or a second implementation of its parser.
        view = (notices.ROOT / "apps/ios/AegisApp/ThirdPartyNoticesView.swift").read_text()
        model = view.split("struct ThirdPartyNoticesDocument {", 1)[1].split(
            "\nstruct ThirdPartyNoticesView:", 1)[0]
        generated = notices.render("ios")
        expected_sources = re.findall(rb"^Source file: (.+)$", generated, re.MULTILINE)
        self.assertIn(b"scripts/licenses/sdk-licenses/mbprogresshud.txt", expected_sources)
        inherited = notices.read(notices.ROOT, f"{notices.ACCESS}/v2fly-domain-list-community.txt")
        self.assertEqual(hashlib.sha256(inherited).hexdigest(), "b9d84a22870d3f21c91a4c6e410c9cc51d00902f5233ad0c84011479244bf7d2")
        self.assertIn(b"LICENSE-inherited\n\n" + inherited.rstrip() + b"\n", generated)
        program = "import Foundation\nstruct ThirdPartyNoticesDocument {" + model + r'''
let data = try Data(contentsOf: URL(fileURLWithPath: CommandLine.arguments[1]))
let text = String(decoding: data, as: UTF8.self)
let document = ThirdPartyNoticesDocument(text: text)
precondition(Data(document.fullText.utf8) == data, "Full notice bytes changed")
precondition(document.notices.count == Int(CommandLine.arguments[2])!, "Missing generated sections")
precondition(document.introduction.contains("Third-party works retain their own licenses."))
for (index, notice) in document.notices.enumerated() {
    precondition(notice.id == index && !notice.title.isEmpty)
    precondition(notice.body.contains("Source file: "))
    precondition(notice.title + notice.body == notice.text)
    let paragraphs = notice.body.components(separatedBy: "\n\n")
    precondition(paragraphs.joined(separator: "\n\n") == notice.body)
}
// Only the exact first generated title is omitted from the footer projection.
let generatedTitle = "GCSA Aegis — Third-party licenses and acknowledgements\n"
let rights = "Third-party works retain their own licenses. These notices do not change those licenses."
precondition(document.introduction.hasPrefix(generatedTitle))
precondition(document.presentedIntroduction == String(document.introduction.dropFirst(generatedTitle.count)))
precondition(document.presentedIntroduction.contains(rights))
precondition(!document.presentedIntroduction.contains("Third-party licenses and acknowledgements"))
let extraIntroduction = "\nAdditional attribution and source-offer terms.\n" + generatedTitle
let expandedIntroduction = document.introduction + extraIntroduction
let expandedText = ([expandedIntroduction] + document.notices.map(\.text))
    .joined(separator: ThirdPartyNoticesDocument.sectionDelimiter)
let expanded = ThirdPartyNoticesDocument(text: expandedText)
precondition(expanded.introduction == expandedIntroduction && expanded.fullText == expandedText)
precondition(expanded.presentedIntroduction == document.presentedIntroduction + extraIntroduction)
precondition(expanded.presentedNotices.count == document.notices.count - 1)
for unfamiliar in ["Custom introduction\n\n" + rights,
                   "GCSA Aegis — Third-party licenses and acknowledgements (additional terms)\n" + rights,
                   "Before the title\n" + generatedTitle + rights, ""] {
    let unknown = ThirdPartyNoticesDocument(text: unfamiliar)
    precondition(unknown.presentedIntroduction == unfamiliar && unknown.fullText == unfamiliar)
}

// Presentation is a projection; all legal bytes survive header removal.
let presented = document.presentedNotices
precondition(presented.count == document.notices.count - 1)
let identities = ["markdown-it", "DOMPurify", "markdown-it-task-lists", "acorn", "highlight.js"]
let inventory = document.notices[0].generatedHeader!.content
let entries = inventory.components(separatedBy: "\n").dropFirst().prefix(5)
for (index, entry) in entries.enumerated() {
    let fields = entry.components(separatedBy: " — ")
    let item = presented[index]
    precondition(item.title == identities[index])
    precondition(item.title + " " + item.version! == fields[0])
    precondition(item.license == fields[1] && item.website!.absoluteString == fields[2])
    precondition(item.subtitle == item.version! + " · " + fields[1])
    let raw = document.notices[index + 1]
    let legal = raw.body.components(separatedBy: "\n\n").dropFirst().joined(separator: "\n\n")
    precondition(item.body == legal && !legal.isEmpty, "Legal body changed")
    for engineering in ["Source file:", "manifest.json", "CDN", "网页增强内置资源"] {
        precondition(!item.body.contains(engineering))
    }
}
precondition(presented[0].body.contains("Copyright (c) 2014 Vitaly Puzrin, Alex Kocharin."))
precondition(presented[0].body.contains("OTHER DEALINGS IN THE SOFTWARE."))
for notice in document.notices.dropFirst(6) {
    let item = presented.first { $0.id == notice.id }!
    precondition(item.title == notice.title)
    precondition(item.body == notice.generatedHeader!.content)
}
precondition(presented.contains { $0.body.contains("Source snapshot: https://github.com/publicsuffix/list/blob/") })
precondition(presented.contains { $0.title.contains("Xray-core") && $0.body.contains("Mozilla Public License Version 2.0") })
precondition(presented.contains { $0.title.contains("libXray") && $0.body.contains("MIT License") })
precondition(presented.contains { $0.title.contains("amneziawg-go") && $0.body.contains("WireGuard LLC") })
precondition(presented.contains {
    $0.title == "google.golang.org/protobuf v1.36.12"
        && $0.body.contains("Copyright (c) 2018 The Go Authors.")
})
precondition(presented.contains {
    $0.title.hasPrefix("github.com/xtls/reality ")
        && $0.body.contains("https://github.com/XTLS/REALITY/tree/")
        && $0.body.contains("Upstream LICENSE-Go:")
})
precondition(presented.contains {
    $0.title == "GeoSite standard data — sources and licenses"
        && $0.body.contains("The unmodified standard geosite.dat is shipped in the iOS app.")
        && $0.body.contains("https://github.com/XTLS/Xray-rules-dat/releases/tag/20261203192555")
        && $0.body.contains("GFWList data — LGPL-2.1")
})
precondition(presented.contains {
    $0.title == "V2Fly Domain List Community and inherited GeoSite tools — MIT"
        && $0.body.contains("71449413dd268821143695c5bf3720545f392e63/LICENSE-inherited")
        && $0.body.contains("Copyright (c) 2018-2019 V2Ray")
})
precondition(presented.contains {
    $0.title == "GFWList data — LGPL-2.1" && $0.body.contains("GNU LESSER GENERAL PUBLIC LICENSE")
})
precondition(!presented.contains { $0.body.contains("Source file:") })

func replacingSection(_ index: Int, with replacement: String) -> String {
    var sections = document.notices.map(\.text)
    sections[index] = replacement
    return ([document.introduction] + sections).joined(separator: ThirdPartyNoticesDocument.sectionDelimiter)
}
func assertFallback(_ input: String) {
    let parsed = ThirdPartyNoticesDocument(text: input)
    precondition(parsed.fullText == input)
    precondition(parsed.presentedNotices.count == parsed.notices.count)
    for (raw, shown) in zip(parsed.notices, parsed.presentedNotices) {
        precondition(shown.id == raw.id && shown.title == raw.title)
        precondition(shown.body == (raw.generatedHeader?.content ?? raw.body))
    }
}
let originalInventory = document.notices[0].text
assertFallback(replacingSection(0, with: originalInventory.replacingOccurrences(of: "markdown-it 15.0.2", with: "unknown 15.0.2")))
assertFallback(replacingSection(0, with: originalInventory + "\nAdditional legal obligation.\n"))
assertFallback(replacingSection(0, with: originalInventory.replacingOccurrences(of: "acorn 8.15.0", with: "markdown-it 8.15.0")))
assertFallback(replacingSection(0, with: originalInventory.replacingOccurrences(of: "https://github.com/acornjs/acorn", with: "invalid URL")))
assertFallback(replacingSection(1, with: "Missing license\nSource file: fixture\n\nKeep me."))
assertFallback(text + ThirdPartyNoticesDocument.sectionDelimiter + document.notices[1].text)
assertFallback(text + ThirdPartyNoticesDocument.sectionDelimiter + originalInventory)
assertFallback(replacingSection(1, with: document.notices[1].text.components(separatedBy: "\n\n")[0] + "\n\n"))
let updated = ThirdPartyNoticesDocument(text: replacingSection(0, with: originalInventory
    .replacingOccurrences(of: "markdown-it 15.0.2 — MIT", with: "markdown-it 99.1 — Future-License")))
precondition(updated.presentedNotices[0].subtitle == "99.1 · Future-License", "Metadata was hardcoded")
// Header-shaped lines in legal content, including URLs and source offers, stay verbatim.
let extraLegal = "\n\nSource file: substantive attribution\nhttps://example.org/source-offer\nCDN legal requirement\n"
let augmented = ThirdPartyNoticesDocument(text: replacingSection(1, with: document.notices[1].text + extraLegal))
precondition(augmented.presentedNotices[0].body == presented[0].body + extraLegal)
let unknownHeader = ThirdPartyNoticesDocument.Notice(id: 0, text: "Title\nSource file: unknown/path\n\nLegal")
precondition(unknownHeader.generatedHeader == nil)
let misplacedHeader = ThirdPartyNoticesDocument.Notice(id: 0, text: "Title\nLegal first\n\nSource file: apps/ios/BrowserKit/Resources/legal\n\nKeep")
precondition(misplacedHeader.generatedHeader == nil)

// Internal license separators must remain inside their component.
let internalSeparators = "Title\nSource file: fixture\n\nLicense\n" + String(repeating: "=", count: 20)
    + "\nMore license\n" + String(repeating: "-", count: 72) + "\nEnd\n"
let fixture = "Introduction\n" + ThirdPartyNoticesDocument.sectionDelimiter + internalSeparators
let parsed = ThirdPartyNoticesDocument(text: fixture)
precondition(parsed.notices.count == 1)
precondition(parsed.notices[0].text == internalSeparators && parsed.fullText == fixture)
precondition(ThirdPartyNoticesDocument(text: "Introduction only\n").notices.isEmpty)
print("Validated \(document.notices.count) notice sections and \(data.count) original bytes")
'''
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            source = directory / "main.swift"
            source.write_text(program)
            resource = directory / "ThirdPartyNotices.txt"
            resource.write_bytes(generated)
            swift = swift_driver_path()
            subprocess.run([str(swift), "-module-cache-path", str(directory / "module-cache"),
                            str(source), str(resource), str(len(expected_sources))],
                           check=True, shell=False, timeout=120)

    def test_swift_symlink_keeps_driver_argv0(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            target = directory / "swift-frontend"
            target.write_bytes(b"fixture executable; process is mocked")
            target.chmod(0o700)
            driver = directory / "swift"
            driver.symlink_to(target.name)
            with patch.object(shutil, "which", return_value=str(driver)), \
                    patch.object(subprocess, "run") as process:
                self.assertEqual(swift_driver_path(), driver.absolute())
                self.assertEqual(driver.resolve(), target.resolve())
                self.test_ios_component_parser_preserves_every_section_and_byte()
                argv = process.call_args.args[0]
                self.assertEqual(argv[0], str(driver.absolute()))
                self.assertEqual(Path(argv[0]).name, "swift")
                self.assertEqual(argv[1], "-module-cache-path")
                self.assertIs(process.call_args.kwargs["shell"], False)
                self.assertIs(process.call_args.kwargs["check"], True)

    def test_swift_driver_rejects_non_executable_target(self):
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp) / "swift-frontend"
            target.write_bytes(b"not executable")
            target.chmod(0o600)
            driver = Path(temp) / "swift"
            driver.symlink_to(target.name)
            with patch.object(shutil, "which", return_value=str(driver)):
                with self.assertRaises(ValueError):
                    swift_driver_path()

    def test_new_sdk_pin_cannot_silently_reuse_old_notices(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            relative = "apps/ios/Aegis.xcodeproj/project.xcworkspace/xcshareddata/swiftpm/Package.resolved"
            path = root / relative
            path.parent.mkdir(parents=True)
            pins = json.loads(notices.read(notices.ROOT, relative))
            pins["pins"][0]["state"]["revision"] = "a" * 40
            path.write_text(json.dumps(pins))
            manifest = root / notices.SDK / "manifest.json"
            manifest.parent.mkdir(parents=True)
            manifest.write_bytes(notices.read(notices.ROOT, f"{notices.SDK}/manifest.json"))
            with self.assertRaisesRegex(ValueError, "pins changed"):
                notices.sdk_records(root)

    def test_archive_preserves_all_required_license_resources(self):
        with self.archive() as archive:
            notices.verify_ipa(archive)

    def test_omitted_vendor_license_or_rule_notice_rejects_export(self):
        for name in notices.ipa_members():
            with self.subTest(name=name), self.archive(missing=name) as archive:
                with self.assertRaisesRegex(ValueError, "Missing IPA license resource"):
                    notices.verify_ipa(archive)

    def test_original_unlicense_only_phishing_notice_is_rejected(self):
        name = "Payload/Aegis.app/Frameworks/BrowserKit.framework/phishing-LICENSE.txt"
        with self.archive(replaced={name: b"This is free and unencumbered software released into the public domain."}) as archive:
            with self.assertRaisesRegex(ValueError, "differs from source"):
                notices.verify_ipa(archive)

    def test_duplicate_zip_names_do_not_hide_alternate_notices(self):
        with self.archive(duplicate="Payload/Aegis.app/ThirdPartyNotices.txt") as archive:
            with self.assertRaisesRegex(ValueError, "Ambiguous IPA members"):
                notices.verify_ipa(archive)

    def test_macos_app_copy_carries_the_complete_libtorrent_notice(self):
        with tempfile.TemporaryDirectory() as temp:
            app = Path(temp) / "Aegis.app"
            app.mkdir()
            notices.install_macos(app)
            actual = (app / "Contents/Resources/AegisThirdPartyNotices.txt").read_bytes()
            original = notices.read(notices.ROOT, "apps/browser/overlay/third_party/aegis_libtorrent/LICENSE")
            self.assertIn(original.rstrip(), actual)
            self.assertIn(b"Copyright (c) 2003-2020, Arvid Norberg", actual)
            self.assertIn(b"Boost Software License", actual)
            for name in ["TRY_SIGNAL_LICENSE.txt", "ED25519_LICENSE.txt", "UPSTREAM_LICENSE.txt", "APSL-2.0.txt", "SOURCE_OFFER.txt"]:
                original = notices.read(notices.ROOT, "apps/browser/overlay/third_party/aegis_libtorrent/" + name)
                self.assertIn(original.rstrip(), actual)
            source = notices.read(notices.ROOT, "apps/browser/overlay/third_party/aegis_libtorrent/UPSTREAM_ROUTE_H.txt")
            self.assertEqual(hashlib.sha256(source).hexdigest(), "3a32fc91cdb7ea12d0acc468072ae4e9de163939872ff277391032d8d4fc8929")
            self.assertEqual((app / "Contents/Resources/AegisLibtorrentRouteSource.txt").read_bytes(), source)
            self.assertIn(b"Apple Inc.", actual)
            self.assertIn(b"Berkeley", actual)

    def test_crashlytics_includes_the_libunwind_copyright(self):
        content = notices.render("ios")
        self.assertIn(b"Hewlett-Packard", content)
        original = notices.read(notices.ROOT, f"{notices.SDK}/firebase-crashlytics.txt")
        self.assertIn(original.rstrip(), content)

    def test_macos_notice_writer_does_not_follow_bundle_symlinks(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            app = directory / "Aegis.app"
            app.mkdir()
            outside = directory / "preserve"
            outside.mkdir()
            (outside / "marker").write_text("keep")
            (app / "Contents").symlink_to(outside, target_is_directory=True)
            with self.assertRaisesRegex(ValueError, "Symlink"):
                notices.install_macos(app)
            self.assertEqual(sorted(p.name for p in outside.iterdir()), ["marker"])

    def test_local_cli_checks_product_codec_disclosure_before_install(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            app = root / "Diagnostic.app"
            app.mkdir()
            preset = root / notices.MAC_RELEASE_GN
            preset.parent.mkdir(parents=True)
            args = root / "args.gn"
            args.write_text("is_component_build = true\nis_official_build = false\n")
            argv = ["install-macos", "--source-dirty", "--gn-args", str(args), str(app)]
            resources = app / "Contents/Resources"
            # Keep the generated notice current while varying only the product release GN.
            read = notices.read

            def read_product(product, relative):
                return read(root if relative == notices.MAC_RELEASE_GN else product, relative)

            with patch.object(notices, "read", side_effect=read_product):
                # Codec assignments from db84d72c.
                preset.write_text('proprietary_codecs = false\nffmpeg_branding = "Chromium"\n')
                with self.assertRaisesRegex(ValueError, "FFmpeg disclosure: proprietary_codecs"):
                    notices.main(argv)
                self.assertFalse((resources / "AegisThirdPartyNotices.txt").exists())
                self.assertFalse((resources / "AegisLibtorrentRouteSource.txt").exists())
                preset.write_bytes(read(notices.ROOT, notices.MAC_RELEASE_GN))
                notices.main(argv)
                installed = (resources / "AegisThirdPartyNotices.txt").read_text()
                self.assertIn("FFmpeg linking mode: component build", installed)

    def test_bundled_macos_core_requires_matching_sources_and_includes_runtime_notices(self):
        with tempfile.TemporaryDirectory() as temp:
            app = Path(temp) / "Aegis.app"
            resources = app / "Contents/Resources"
            core = resources / "AegisAlphaAccess/xray"
            core.parent.mkdir(parents=True)
            core.write_bytes(b"fixture Xray")
            with self.assertRaisesRegex(ValueError, "no matching license and source record"):
                notices.install_macos(app)
            real_read = notices.read
            lock_path = f"{notices.MAC_CORE}/owned-core-lock.json"
            inventory_path = f"{notices.ACCESS}/go-runtime.json"
            lock = json.loads(real_read(notices.ROOT, lock_path))
            lock["artifact"]["sha256"] = hashlib.sha256(core.read_bytes()).hexdigest()
            fixture_lock = json.dumps(lock).encode()

            def read_fixture(root, path):
                if path == lock_path:
                    return fixture_lock
                if path == inventory_path:
                    inventory = json.loads(real_read(root, path))
                    inventory["macosLockSha256"] = hashlib.sha256(fixture_lock).hexdigest()
                    return json.dumps(inventory).encode()
                return real_read(root, path)

            # Exercise the complete package path with a small fixture executable.
            with patch.object(notices, "read", side_effect=read_fixture):
                notices.install_macos(app)
            bundled = (resources / "AegisThirdPartyNotices.txt").read_bytes()
            self.assertIn(b"Patch, source lock and build instructions:", bundled)
            self.assertIn(b"Copyright (c) 2018 The Go Authors.", bundled)

            product = Path(temp) / "older-product"
            product.mkdir()
            route_path = "apps/browser/overlay/third_party/aegis_libtorrent/UPSTREAM_ROUTE_H.txt"

            preset = product / notices.MAC_RELEASE_GN
            preset.parent.mkdir(parents=True)
            preset.write_bytes(real_read(notices.ROOT, notices.MAC_RELEASE_GN))
            older_notices = b"older product material\n" + notices.macos_ffmpeg_section(notices.ROOT).encode()

            def read_older_product(root, path):
                if root == product and path == notices.MAC_OUTPUT:
                    return older_notices
                if root == product and path == route_path:
                    return b"older product material\n"
                return read_fixture(root, path)

            with patch.object(notices, "read", side_effect=read_older_product):
                notices.install_macos(app, product, verified_product=True)
            supplemental = bundled[len(real_read(notices.ROOT, notices.MAC_OUTPUT)):]
            self.assertEqual((resources / "AegisThirdPartyNotices.txt").read_bytes(),
                             older_notices + supplemental)
            self.assertEqual((resources / "AegisLibtorrentRouteSource.txt").read_bytes(), b"older product material\n")

            truncated_notices = older_notices[:-200] + b"\n"
            for label, bad_payload in (
                ("missing-ffmpeg", b"older product material without ffmpeg\n"),
                ("truncated-lgpl", truncated_notices),
            ):
                def read_bad_older_product(root, path, payload=bad_payload):
                    if root == product and path == notices.MAC_OUTPUT:
                        return payload
                    if root == product and path == route_path:
                        return b"older product material\n"
                    return read_fixture(root, path)

                with self.subTest(case=label), patch.object(notices, "read", side_effect=read_bad_older_product):
                    with self.assertRaisesRegex(ValueError, "missing required FFmpeg LGPL v2.1 disclosures"):
                        notices.install_macos(app, product, verified_product=True)

            for label, dup_payload in (
                (
                    "existing-provenance-header",
                    older_notices + b"\n" + b"=" * 72 + b"\n" + notices.PROVENANCE_HEADER_LINE.encode("ascii") + b"\n",
                ),
                (
                    "existing-written-offer-crlf",
                    older_notices + b"\r\nWritten offer (LGPL v2.1 Section 6(c)): stale offer\r\n",
                ),
            ):
                def read_dup_older_product(root, path, payload=dup_payload):
                    if root == product and path == notices.MAC_OUTPUT:
                        return payload
                    if root == product and path == route_path:
                        return b"older product material\n"
                    return read_fixture(root, path)

                with self.subTest(case=label), patch.object(notices, "read", side_effect=read_dup_older_product):
                    with self.assertRaisesRegex(ValueError, "must not already contain a build provenance section"):
                        notices.install_macos(app, product, verified_product=True)

            def read_different_lock(root, path):
                if root == product and path == lock_path:
                    return fixture_lock + b"\n"
                return read_older_product(root, path)

            with patch.object(notices, "read", side_effect=read_different_lock):
                with self.assertRaisesRegex(ValueError, "no matching license and source record"):
                    notices.install_macos(app, product, verified_product=True)

    def _build_signed_macho64(self, body=b"fixture-xray-code"):
        # Minimal valid 64-bit little-endian Mach-O containing one LC_CODE_SIGNATURE
        # pointing to a valid CSMAGIC_EMBEDDED_SIGNATURE + CSMAGIC_CODEDIRECTORY SuperBlob.
        code_dir = struct.pack(">II", notices.CSMAGIC_CODEDIRECTORY, 16) + b"CD012345"
        superblob_len = 12 + 8 + len(code_dir)
        superblob = (
            struct.pack(">III", notices.CSMAGIC_EMBEDDED_SIGNATURE, superblob_len, 1)
            + struct.pack(">II", 0, 20)
            + code_dir
        )
        # Header (32 bytes) + 1 load command (LC_CODE_SIGNATURE, 16 bytes) + body + superblob
        dataoff = 32 + 16 + len(body)
        header = struct.pack("<IIIIIIII", 0xfeedfacf, 0x0100000c, 0, 2, 1, 16, 0, 0)
        lc_sig = struct.pack("<IIII", notices.MACHO_LC_CODE_SIGNATURE, 16, dataoff, len(superblob))
        return header + lc_sig + body + superblob

    def test_framework_helpers_xray_supports_unsigned_and_authenticated_signed_states(self):
        with tempfile.TemporaryDirectory() as temp:
            app = Path(temp) / "Aegis Browser.app"
            version_dir = app / "Contents/Frameworks/Aegis Browser Framework.framework/Versions/158.0.8127.89"
            (version_dir / "Helpers").mkdir(parents=True)
            (version_dir / "Resources").mkdir(parents=True)
            (app / "Contents/Frameworks/Aegis Browser Framework.framework/Versions/Current").symlink_to("158.0.8127.89")
            binary = version_dir / "Helpers/xray"
            unsigned_bytes = b"\xcf\xfa\xed\xfe" + bytes(28) + b"unsigned-xray-payload"
            binary.write_bytes(unsigned_bytes)
            source_sha = hashlib.sha256(unsigned_bytes).hexdigest()

            real_read = notices.read
            lock_path = f"{notices.MAC_CORE}/owned-core-lock.json"
            inventory_path = f"{notices.ACCESS}/go-runtime.json"
            lock = json.loads(real_read(notices.ROOT, lock_path))
            lock["artifact"]["sha256"] = source_sha
            fixture_lock = json.dumps(lock).encode()

            def read_fixture(root, path):
                if path == lock_path:
                    return fixture_lock
                if path == inventory_path:
                    inventory = json.loads(real_read(root, path))
                    inventory["macosLockSha256"] = hashlib.sha256(fixture_lock).hexdigest()
                    return json.dumps(inventory).encode()
                return real_read(root, path)

            # 1. Unsigned locked Helpers/xray succeeds and emits Go/Xray runtime notices.
            with patch.object(notices, "read", side_effect=read_fixture):
                notices.install_macos(app)
            bundled = (app / "Contents/Resources/AegisThirdPartyNotices.txt").read_bytes()
            self.assertIn(b"Patch, source lock and build instructions:", bundled)

            # 2. Unsigned/magic-only replacement cannot be sealed or accepted, even with a hand-written manifest.
            forged_unsigned = b"\xcf\xfa\xed\xfe" + bytes(28) + b"unrelated-unsigned-payload"
            binary.write_bytes(forged_unsigned)
            with self.assertRaisesRegex(ValueError, "signed Mach-O"):
                notices.seal_framework_xray_manifest(version_dir, source_sha)
            manifest_path = version_dir / "Resources/AegisAccessCore/core-manifest.json"
            manifest_path.parent.mkdir(parents=True, exist_ok=True)
            manifest_path.write_text(json.dumps({
                "schemaVersion": 2,
                "binaryRelativePath": "Helpers/xray",
                "binarySha256": hashlib.sha256(forged_unsigned).hexdigest(),
                "sourceArtifactSha256": source_sha,
                **{flag: True for flag in notices.MAC_CORE_REQUIRED_FLAGS},
            }), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "no matching license and source record"):
                notices.verify_framework_xray_helper(version_dir, binary, manifest_path, source_sha, allow_signed=False)
            with self.assertRaisesRegex(ValueError, "no matching license and source record"):
                notices.verify_framework_xray_helper(
                    version_dir, binary, manifest_path, source_sha,
                    allow_signed=True, signed_provenance_verifier=lambda _v, _b: None,
                )
            with patch.object(notices, "read", side_effect=read_fixture):
                with self.assertRaisesRegex(ValueError, "no matching license and source record"):
                    notices.install_macos(app)
                with self.assertRaisesRegex(ValueError, "no matching license and source record"):
                    notices.install_macos(app, allow_signed_xray=True, signed_provenance_verifier=lambda _v, _b: None)

            # 3. Signed Mach-O without a sealed manifest is rejected even with provenance verifier.
            manifest_path.unlink()
            signed_bytes = self._build_signed_macho64(b"signed-xray-body")
            binary.write_bytes(signed_bytes)
            with patch.object(notices, "read", side_effect=read_fixture):
                with self.assertRaisesRegex(ValueError, "no matching license and source record"):
                    notices.install_macos(app, allow_signed_xray=True, signed_provenance_verifier=lambda _v, _b: None)

            # 4. Sealing manifest binds post-sign binarySha256 and sourceArtifactSha256,
            #    but still rejects pre-sign mode and unauthenticated default codesign check.
            manifest_path = notices.seal_framework_xray_manifest(version_dir, source_sha)
            manifest = json.loads(manifest_path.read_text("utf-8"))
            self.assertEqual(manifest["binaryRelativePath"], "Helpers/xray")
            self.assertEqual(manifest["binarySha256"], hashlib.sha256(signed_bytes).hexdigest())
            self.assertEqual(manifest["sourceArtifactSha256"], source_sha)
            with self.assertRaisesRegex(ValueError, "no matching license and source record"):
                notices.verify_framework_xray_helper(version_dir, binary, manifest_path, source_sha, allow_signed=False)
            with patch.object(notices, "read", side_effect=read_fixture):
                with self.assertRaisesRegex(ValueError, "no matching license and source record"):
                    notices.install_macos(app)
                # Default codesign provenance rejects unauthenticated signed Mach-O payload.
                with self.assertRaisesRegex(ValueError, "no authenticated signing provenance"):
                    notices.install_macos(app, allow_signed_xray=True)

            # 5. Authenticated signed Mach-O + sealed manifest succeeds when provenance verifies.
            provenance_calls = []
            with patch.object(notices, "read", side_effect=read_fixture):
                notices.install_macos(
                    app,
                    allow_signed_xray=True,
                    signed_provenance_verifier=lambda vd, b: provenance_calls.append((vd, b)),
                )
            self.assertEqual(provenance_calls, [(version_dir.resolve(), binary.resolve())])

            # 6. verify_framework_xray_codesign checks both Helpers/xray and enclosing .framework
            #    against a single pinned requirement (reusing macos-developer-id.py plus legacy pin).
            dev_id_policy = runpy.run_path(str(notices.ROOT / "scripts/release/macos-developer-id.py"))
            dev_id_req = dev_id_policy["DEVELOPER_ID_REQUIREMENT"]
            legacy_req = notices.MAC_CORE_DEFAULT_BUILD_REQUIREMENT
            self.assertEqual(notices.default_build_signing_requirements(), (dev_id_req, legacy_req))
            self.assertIn(f'H"{dev_id_policy["DEVELOPER_ID_SHA1"]}"', dev_id_req)
            self.assertIn(f'subject.OU] = "{dev_id_policy["DEVELOPER_ID_TEAM"]}"', dev_id_req)
            self.assertIn("certificate leaf[field.1.2.840.113635.100.6.1.13] exists", dev_id_req)
            with patch.object(notices.subprocess, "run") as mock_run:
                mock_run.return_value = subprocess.CompletedProcess([], 0, b"", b"")
                notices.verify_framework_xray_codesign(version_dir, binary, codesign_bin=str(binary))
                self.assertEqual(mock_run.call_count, 2)
                verified_targets = [call.args[0][-1] for call in mock_run.call_args_list]
                self.assertEqual(verified_targets, [str(binary), str(version_dir.parent.parent)])
                self.assertEqual(
                    [call.args[0][call.args[0].index("--test-requirement") + 1] for call in mock_run.call_args_list],
                    [dev_id_req, dev_id_req],
                )
            with patch.object(notices.subprocess, "run") as mock_run:
                def accept_only(allowed_req):
                    def _runner(cmd, **_kwargs):
                        req = cmd[cmd.index("--test-requirement") + 1]
                        return subprocess.CompletedProcess(cmd, 0 if req == allowed_req else 1, b"", b"")
                    return _runner

                # Legacy pinned build certificate remains accepted when Developer ID check fails.
                mock_run.side_effect = accept_only(legacy_req)
                notices.verify_framework_xray_codesign(version_dir, binary, codesign_bin=str(binary))
                self.assertEqual(
                    [(c.args[0][c.args[0].index("--test-requirement") + 1], c.args[0][-1])
                     for c in mock_run.call_args_list],
                    [(dev_id_req, str(binary)), (legacy_req, str(binary)), (legacy_req, str(version_dir.parent.parent))],
                )

                # Explicit custom requirement must not fall back to either pinned default.
                custom_req = notices.build_signing_requirement("b" * 40, "LOCALDEV01")
                for pinned_req in (dev_id_req, legacy_req):
                    with self.subTest(rejected_pinned_under_custom=pinned_req):
                        mock_run.reset_mock()
                        mock_run.side_effect = accept_only(pinned_req)
                        with self.assertRaisesRegex(ValueError, "no authenticated signing provenance"):
                            notices.verify_framework_xray_codesign(
                                version_dir, binary, (custom_req,), codesign_bin=str(binary),
                            )
                        self.assertEqual(mock_run.call_count, 1)
                        self.assertEqual(
                            mock_run.call_args.args[0][mock_run.call_args.args[0].index("--test-requirement") + 1],
                            custom_req,
                        )

                # Empty/string requirements fail closed instead of falling back to defaults.
                for empty_reqs in ((), [], ("",), dev_id_req):
                    with self.subTest(empty_reqs=empty_reqs):
                        mock_run.reset_mock()
                        mock_run.side_effect = None
                        mock_run.return_value = subprocess.CompletedProcess([], 0, b"", b"")
                        with self.assertRaisesRegex(ValueError, "no authenticated signing provenance"):
                            notices.verify_framework_xray_codesign(
                                version_dir, binary, empty_reqs, codesign_bin=str(binary),
                            )
                        mock_run.assert_not_called()

                # Split signatures (binary matches one pin, framework matches the other) are rejected.
                def split_pins(cmd, **_kwargs):
                    req = cmd[cmd.index("--test-requirement") + 1]
                    target = cmd[-1]
                    ok = (req == dev_id_req and target == str(binary)) or (
                        req == legacy_req and target == str(version_dir.parent.parent)
                    )
                    return subprocess.CompletedProcess(cmd, 0 if ok else 1, b"", b"")

                mock_run.reset_mock()
                mock_run.side_effect = split_pins
                with self.assertRaisesRegex(ValueError, "no authenticated signing provenance"):
                    notices.verify_framework_xray_codesign(version_dir, binary, codesign_bin=str(binary))
            with patch.object(notices.subprocess, "run") as mock_run:
                mock_run.side_effect = [
                    subprocess.CompletedProcess([], 0, b"", b""),
                    subprocess.CompletedProcess([], 1, b"", b"sealed resource modified"),
                    subprocess.CompletedProcess([], 0, b"", b""),
                    subprocess.CompletedProcess([], 1, b"", b"sealed resource modified"),
                ]
                with self.assertRaisesRegex(ValueError, "no authenticated signing provenance"):
                    notices.verify_framework_xray_codesign(version_dir, binary, codesign_bin=str(binary))

            # 7. Misplaced Helpers/xray outside Versions/<version>/Helpers is rejected.
            stray = app / "Contents/Helpers/xray"
            stray.parent.mkdir(parents=True)
            stray.write_bytes(unsigned_bytes)
            with patch.object(notices, "read", side_effect=read_fixture):
                with self.assertRaisesRegex(ValueError, "Invalid bundled macOS Xray path"):
                    notices.install_macos(app)

    @unittest.skipUnless(
        sys.platform == "darwin" and Path("/usr/bin/codesign").is_file() and Path("/usr/bin/true").is_file(),
        "Real macOS codesign provenance check requires macOS",
    )
    def test_real_adhoc_signed_unrelated_macho_is_rejected_with_handwritten_manifest(self):
        with tempfile.TemporaryDirectory() as temp:
            app = Path(temp) / "Aegis Browser.app"
            version_dir = app / "Contents/Frameworks/Aegis Browser Framework.framework/Versions/158.0.8127.89"
            (version_dir / "Helpers").mkdir(parents=True)
            (version_dir / "Resources/AegisAccessCore").mkdir(parents=True)
            binary = version_dir / "Helpers/xray"
            shutil.copyfile("/usr/bin/true", binary)
            binary.chmod(0o755)
            subprocess.run(
                ["/usr/bin/codesign", "--force", "--sign", "-", "--timestamp=none", str(binary)],
                check=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            payload = binary.read_bytes()
            self.assertTrue(notices.has_macho_code_signature(payload))
            locked_sha = hashlib.sha256(b"real-locked-xray-artifact").hexdigest()
            manifest_path = version_dir / "Resources/AegisAccessCore/core-manifest.json"
            manifest_path.write_text(json.dumps({
                "schemaVersion": 2,
                "binaryRelativePath": "Helpers/xray",
                "binarySha256": hashlib.sha256(payload).hexdigest(),
                "sourceArtifactSha256": locked_sha,
                **{flag: True for flag in notices.MAC_CORE_REQUIRED_FLAGS},
            }), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "no matching license and source record"):
                notices.verify_framework_xray_helper(version_dir, binary, manifest_path, locked_sha, allow_signed=False)
            with self.assertRaisesRegex(ValueError, "no authenticated signing provenance"):
                notices.verify_framework_xray_helper(version_dir, binary, manifest_path, locked_sha, allow_signed=True)

    def test_install_macos_cli_requires_opt_in_and_authenticates_signed_xray(self):
        with tempfile.TemporaryDirectory() as temp:
            app = Path(temp) / "Aegis Browser.app"
            version_dir = app / "Contents/Frameworks/Aegis Browser Framework.framework/Versions/158.0.8127.89"
            (version_dir / "Helpers").mkdir(parents=True)
            (version_dir / "Resources").mkdir(parents=True)
            binary = version_dir / "Helpers/xray"
            unsigned_bytes = b"\xcf\xfa\xed\xfe" + bytes(28) + b"cli-unsigned-xray"
            source_sha = hashlib.sha256(unsigned_bytes).hexdigest()
            signed_bytes = self._build_signed_macho64(b"cli-signed-xray")
            binary.write_bytes(signed_bytes)
            notices.seal_framework_xray_manifest(version_dir, source_sha)

            real_read = notices.read
            lock_path = f"{notices.MAC_CORE}/owned-core-lock.json"
            inventory_path = f"{notices.ACCESS}/go-runtime.json"
            lock = json.loads(real_read(notices.ROOT, lock_path))
            lock["artifact"]["sha256"] = source_sha
            fixture_lock = json.dumps(lock).encode()

            def read_fixture(root, path):
                if path == lock_path:
                    return fixture_lock
                if path == inventory_path:
                    inventory = json.loads(real_read(root, path))
                    inventory["macosLockSha256"] = hashlib.sha256(fixture_lock).hexdigest()
                    return json.dumps(inventory).encode()
                return real_read(root, path)

            # Without --allow-signed-xray, CLI stays fail-closed on a signed helper.
            with patch.object(notices, "read", side_effect=read_fixture):
                with self.assertRaisesRegex(ValueError, "no matching license and source record"):
                    notices.main(["install-macos", str(app)])

            # With --allow-signed-xray, CLI authenticates using default build requirement.
            captured = []

            def fake_codesign(vd, b, requirements=None, **_kwargs):
                captured.append((vd, b, requirements))

            with patch.object(notices, "read", side_effect=read_fixture), \
                    patch.object(notices, "verify_framework_xray_codesign", side_effect=fake_codesign):
                notices.main(["install-macos", "--allow-signed-xray", str(app)])
                notices.main(["install-macos", str(app), "--allow-signed-xray"])
            self.assertEqual(len(captured), 2)
            self.assertEqual(captured[0][:2], (version_dir.resolve(), binary.resolve()))
            self.assertEqual(captured[1][:2], (version_dir.resolve(), binary.resolve()))
            self.assertIsNone(captured[0][2])
            self.assertIsNone(captured[1][2])

            # With explicit local identity + team, CLI constructs anchored Apple requirement.
            captured.clear()
            identity = "a" * 40
            team = "LOCALDEV01"
            with patch.object(notices, "read", side_effect=read_fixture), \
                    patch.object(notices, "verify_framework_xray_codesign", side_effect=fake_codesign):
                notices.main([
                    "install-macos", "--allow-signed-xray",
                    "--signing-identity", identity, "--signing-team", team,
                    str(app),
                ])
            self.assertEqual(
                captured[0][2],
                (f'=anchor apple generic and certificate leaf = H"{"A" * 40}" '
                 f'and certificate leaf[subject.OU] = "{team}"',),
            )

            # Invalid CLI flag combinations and malformed signing parameters are rejected.
            for bad_argv in (
                ["check", "--allow-signed-xray"],
                ["install-macos", "--signing-identity", identity, "--signing-team", team, str(app)],
                ["install-macos", "--allow-signed-xray", "--signing-identity", identity, str(app)],
            ):
                with self.subTest(argv=bad_argv), self.assertRaises(SystemExit):
                    notices.main(bad_argv)
            with self.assertRaisesRegex(ValueError, "signing identity"):
                notices.build_signing_requirement("not-hex", team)
            with self.assertRaisesRegex(ValueError, "signing team"):
                notices.build_signing_requirement(identity, "bad-team")

            # CLI explicit --signing-identity/--signing-team must reject default pinned identities,
            # while default CLI mode accepts both pinned Developer ID and legacy build cert.
            dev_id_req, legacy_req = notices.default_build_signing_requirements()
            real_verify = notices.verify_framework_xray_codesign
            for allowed_req in (dev_id_req, legacy_req):
                with self.subTest(cli_default_accepts=allowed_req), \
                        patch.object(notices, "read", side_effect=read_fixture), \
                        patch.object(notices, "verify_framework_xray_codesign",
                                     side_effect=lambda vd, b, reqs=None: real_verify(vd, b, reqs, codesign_bin=str(binary))), \
                        patch.object(notices.subprocess, "run",
                                     side_effect=lambda cmd, **_kw: subprocess.CompletedProcess(
                                         cmd, 0 if cmd[cmd.index("--test-requirement") + 1] == allowed_req else 1, b"", b"")):
                    notices.main(["install-macos", "--allow-signed-xray", str(app)])
                    with self.assertRaisesRegex(ValueError, "no authenticated signing provenance"):
                        notices.main([
                            "install-macos", "--allow-signed-xray",
                            "--signing-identity", identity, "--signing-team", team,
                            str(app),
                        ])
                    # Tampered/incomplete manifest must still be rejected even with matching pinned cert.
                    manifest_path = version_dir / "Resources/AegisAccessCore/core-manifest.json"
                    original_manifest = manifest_path.read_bytes()
                    try:
                        bad_manifest = json.loads(original_manifest)
                        bad_manifest.pop("sourceArtifactSha256")
                        manifest_path.write_text(json.dumps(bad_manifest), encoding="utf-8")
                        with self.assertRaisesRegex(ValueError, "no matching license and source record"):
                            notices.main(["install-macos", "--allow-signed-xray", str(app)])
                    finally:
                        manifest_path.write_bytes(original_manifest)

    def test_default_build_signing_requirements_rejects_missing_or_weakened_developer_id_policy(self):
        with tempfile.TemporaryDirectory() as temp:
            fake_root = Path(temp)
            with self.assertRaisesRegex(ValueError, "Missing pinned macOS Developer ID"):
                notices.default_build_signing_requirements(fake_root)
            release_dir = fake_root / "scripts/release"
            release_dir.mkdir(parents=True)
            policy = release_dir / "macos-developer-id.py"
            real_policy = (notices.ROOT / "scripts/release/macos-developer-id.py").read_text("utf-8")
            # Symlinked policy script is rejected.
            target = fake_root / "outside.py"
            target.write_text(real_policy, encoding="utf-8")
            policy.symlink_to(target)
            with self.assertRaisesRegex(ValueError, "Missing pinned macOS Developer ID"):
                notices.default_build_signing_requirements(fake_root)
            policy.unlink()
            # Missing Developer ID OID, wrong team, lowercase SHA-1, mismatched SHA-1, or syntax error fail closed.
            sha = "1" * 40
            team = "TEAM123456"
            for label, content, err in (
                ("missing-oid",
                 f'DEVELOPER_ID_SHA1 = "{sha}"\nDEVELOPER_ID_TEAM = "{team}"\n'
                 f'DEVELOPER_ID_REQUIREMENT = \'=anchor apple generic and certificate leaf = H"{sha}" and certificate leaf[subject.OU] = "{team}"\'\n',
                 "Invalid pinned macOS Developer ID"),
                ("wrong-sha-in-req",
                 f'DEVELOPER_ID_SHA1 = "{sha}"\nDEVELOPER_ID_TEAM = "{team}"\n'
                 f'DEVELOPER_ID_REQUIREMENT = \'=anchor apple generic and certificate leaf = H"{"2" * 40}" and certificate leaf[subject.OU] = "{team}" and certificate leaf[field.1.2.840.113635.100.6.1.13] exists\'\n',
                 "Invalid pinned macOS Developer ID"),
                ("wrong-team-in-req",
                 f'DEVELOPER_ID_SHA1 = "{sha}"\nDEVELOPER_ID_TEAM = "{team}"\n'
                 f'DEVELOPER_ID_REQUIREMENT = \'=anchor apple generic and certificate leaf = H"{sha}" and certificate leaf[subject.OU] = "OTHER00000" and certificate leaf[field.1.2.840.113635.100.6.1.13] exists\'\n',
                 "Invalid pinned macOS Developer ID"),
                ("lowercase-sha",
                 f'DEVELOPER_ID_SHA1 = "{"a" * 40}"\nDEVELOPER_ID_TEAM = "{team}"\nDEVELOPER_ID_REQUIREMENT = ""\n',
                 "Invalid pinned macOS Developer ID"),
                ("bad-sha",
                 f'DEVELOPER_ID_SHA1 = "NOTHEX"\nDEVELOPER_ID_TEAM = "{team}"\nDEVELOPER_ID_REQUIREMENT = ""\n',
                 "Invalid signing identity"),
                ("bad-team",
                 f'DEVELOPER_ID_SHA1 = "{sha}"\nDEVELOPER_ID_TEAM = "bad"\nDEVELOPER_ID_REQUIREMENT = ""\n',
                 "Invalid signing team"),
                ("syntax-error", "def broken(:\n", "Invalid pinned macOS Developer ID"),
            ):
                with self.subTest(case=label):
                    policy.write_text(content, encoding="utf-8")
                    with self.assertRaisesRegex(ValueError, err):
                        notices.default_build_signing_requirements(fake_root)


    def test_macos_notices_include_ffmpeg_lgpl_terms_and_match_current_gn_profiles(self):
        mac_generated = notices.render("macos").decode("utf-8")
        ios_generated = notices.render("ios").decode("utf-8")
        delimiter = "\n" + "=" * 72 + "\n"
        ffmpeg_section = next(
            part for part in mac_generated.split(delimiter)
            if part.startswith("FFmpeg (Chromium media library) — LGPL-2.1-or-later")
        )
        for expected in (
            "GNU LESSER GENERAL PUBLIC LICENSE",
            "Version 2.1, February 1999",
            "proprietary_codecs = true",
            'ffmpeg_branding = "Chromium"',
            "aegis_prefer_platform_decoders = true",
            "media_use_openh264 = false",
            "enable_ffmpeg_video_decoders = false",
            "H.264 and AAC",
            "The LGPL grants no patent license",
            "Developer-only component builds (is_component_build = true)",
            "sample_credits.html",
            "at a charge no more than the cost of performing the distribution",
            "modify the combined work containing the Library for your own use",
            "reverse engineer it to\nthe extent required for debugging such modifications",
            "Independent JPEG Group (IJG)",
            "Source file: scripts/licenses/media/ffmpeg-lgpl-2.1.txt",
        ):
            with self.subTest(expected=expected):
                self.assertIn(expected, ffmpeg_section)
        for forbidden in (
            "proprietary_codecs = false",
            "does not enable proprietary codecs",
            "decoded by the operating system",
            "github.com/gcsagroup/aegis-browser",
            "openh264-LICENSE",
            "Cisco Systems",
        ):
            with self.subTest(forbidden=forbidden):
                self.assertNotIn(forbidden, ffmpeg_section)
        self.assertNotIn("FFmpeg (Chromium media library)", ios_generated)

    def test_ffmpeg_profile_routing(self):
        args = notices.ROOT / "apps/browser/args"
        host = re.compile(
            r'^if \(path_exists\("/System/Library/Frameworks/VideoToolbox\.framework"\)\) \{'
            r'([^{}]*)\} else \{([^{}]*)\}', re.MULTILINE,
        )

        def check(path, platform):
            self.assertEqual(notices.read_gn_string_state(path, "ffmpeg_branding"),
                             ("value", "Chromium" if platform else "Chrome"))
            self.assertIs(notices.read_gn_bool_state(path, "proprietary_codecs"), True)
            for key, value in (("aegis_prefer_platform_decoders", True),
                               ("media_use_openh264", False),
                               ("enable_ffmpeg_video_decoders", False)):
                self.assertEqual(notices.read_gn_bool_state(path, key), value if platform else "unset", key)

        for name in ("aegis-windows.gn", "aegis-android.gn", "aegis-mac-local-media.gn"):
            with self.subTest(profile=name):
                check(args / name, True)

        # Replace only the known host switch. Keep surrounding assignments in scope.
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "args.gn"
            for name in ("aegis.gn", "aegis-release.gn"):
                source = (args / name).read_text(encoding="utf-8")
                for system, branch in (("macOS", 1), ("Linux", 2)):
                    with self.subTest(profile=name, system=system):
                        effective, count = host.subn(lambda m: m[branch], source)
                        self.assertEqual(count, 1)
                        path.write_text(effective, encoding="utf-8")
                        check(path, system == "macOS")

    @staticmethod
    def _make_source_binding(checkout_root, commit_sha, repository="quinn521/aegis-browser", *, explicit="", workflow=None):
        resolved = Path(checkout_root).resolve()

        def fake_runner(command, **_kwargs):
            if "--show-toplevel" in command:
                return subprocess.CompletedProcess(command, 0, str(resolved) + "\n", "")
            if "rev-parse" in command:
                return subprocess.CompletedProcess(command, 0, commit_sha + "\n", "")
            if "remote.origin.url" in command:
                return subprocess.CompletedProcess(command, 0, f"https://github.com/{repository}.git\n", "")
            if "status" in command:
                return subprocess.CompletedProcess(command, 0, "", "")
            raise AssertionError(f"Unexpected git command: {command}")

        env = {
            "MACOS_PRODUCT_CHECKOUT": explicit,
            "GITHUB_ACTIONS": "true",
            "GITHUB_RUN_ID": "42",
            "GITHUB_RUN_ATTEMPT": "1",
            "GITHUB_REPOSITORY": repository,
            "GITHUB_SHA": commit_sha,
        }
        return notices.verify_github_actions_checkout_repository(
            resolved, commit_sha, repository, env, expected_root=workflow or resolved, runner=fake_runner,
        )

    def test_explicit_workflow_checkout(self):
        root = Path.cwd().resolve()
        sha = "a" * 40
        for path in (".", str(root)):
            with self.subTest(path=path):
                self._make_source_binding(root, sha, explicit=path)
        with tempfile.TemporaryDirectory() as other:
            with self.assertRaises(ValueError):
                self._make_source_binding(root, sha, explicit=other)
            with self.assertRaises(ValueError):
                self._make_source_binding(other, sha, explicit=other, workflow=root)
            with self.assertRaises(ValueError):
                self._make_source_binding(other, sha, explicit=str(root), workflow=root)

    def test_install_macos_appends_verified_provenance_and_validates_cli_flags(self):
        fork_sha = "c" * 40
        dirty_sha = "d" * 40
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            app = root / "Aegis.app"
            app.mkdir()
            binding = self._make_source_binding(notices.ROOT, fork_sha, "quinn521/aegis-browser")
            notices.install_macos(
                app,
                source_binding=binding,
                source_commit=fork_sha,
                component_build=False,
                component_ffmpeg="unset",
                official_build=True,
                generate_about_credits="unset",
            )
            provenance_header = "\n" + "=" * 72 + f"\n{notices.PROVENANCE_HEADER_LINE}\n"
            installed = (app / "Contents/Resources/AegisThirdPartyNotices.txt").read_text("utf-8")
            self.assertEqual(installed.count(provenance_header), 1)
            provenance = installed.split(provenance_header, 1)[1]
            self.assertIn("Product repository: quinn521/aegis-browser", provenance)
            self.assertIn(f"Product commit: {fork_sha}", provenance)
            self.assertIn(f"https://github.com/quinn521/aegis-browser/tree/{fork_sha}", provenance)
            self.assertIn("https://github.com/quinn521/aegis-browser/issues", provenance)
            self.assertIn("at a charge no more than the cost of performing the distribution", provenance)
            self.assertIn("non-component build (is_component_build = false", provenance)
            self.assertIn("configured to generate full Chromium third-party credits", provenance)
            self.assertNotIn("gcsagroup/aegis-browser", provenance)

            dev_args = root / "args.gn"
            dev_args.write_text(
                "is_component_build = true\nis_official_build = false # dev\n",
                encoding="utf-8",
            )
            dev_app = root / "AegisDev.app"
            dev_app.mkdir()
            notices.main([
                "install-macos",
                "--source-commit", dirty_sha,
                "--source-dirty",
                "--component-build",
                "--gn-args", str(dev_args),
                str(dev_app),
            ])
            dev_installed = (dev_app / "Contents/Resources/AegisThirdPartyNotices.txt").read_text("utf-8")
            self.assertEqual(dev_installed.count(provenance_header), 1)
            dev_provenance = dev_installed.split(provenance_header, 1)[1]
            self.assertIn("not verified at packaging time", dev_provenance)
            self.assertIn(f"Base product commit: {dirty_sha} (dirty working tree)", dev_provenance)
            self.assertIn("component build (is_component_build = true", dev_provenance)
            self.assertIn("NOT guaranteed to contain full file-level credits", dev_provenance)
            self.assertNotIn("gcsagroup/aegis-browser", dev_provenance)

            args_link = root / "args-link.gn"
            args_link.symlink_to(dev_args)
            for bad_argv in (
                ["check", "--source-commit", fork_sha],
                ["install-macos", "--component-build", "--non-component-build", str(dev_app)],
            ):
                with self.subTest(argv=bad_argv), self.assertRaises(SystemExit):
                    notices.main(bad_argv)
            with self.assertRaisesRegex(ValueError, "Invalid GN args file"):
                notices.main(["install-macos", "--gn-args", str(args_link), str(dev_app)])
            with self.assertRaisesRegex(ValueError, "Conflicting component-build"):
                notices.main(["install-macos", "--non-component-build", "--gn-args", str(dev_args), str(dev_app)])
            for bad_repo in ("../bad", "not-a-slug", "owner/a..b", "owner/repo with space"):
                with self.subTest(repo=bad_repo), self.assertRaisesRegex(ValueError, "source repository"):
                    notices.validate_source_repository(bad_repo)
                with self.subTest(verify_repo=bad_repo), self.assertRaisesRegex(ValueError, "source repository"):
                    notices.verify_github_actions_checkout_repository(notices.ROOT, fork_sha, bad_repo, {})
            for bad_sha in ("1234", "A" * 40, "z" * 40):
                with self.subTest(sha=bad_sha), self.assertRaisesRegex(ValueError, "source commit"):
                    notices.install_macos(dev_app, source_commit=bad_sha)

            # VerifiedSourceBinding cannot be forged directly, substituted with a raw string,
            # or reused across a mismatched commit or checkout root.
            with self.assertRaisesRegex(ValueError, "verify_github_actions_checkout_repository"):
                notices.VerifiedSourceBinding("quinn521/aegis-browser", fork_sha, notices.ROOT)
            with self.assertRaises(AttributeError):
                binding.repository = "gcsagroup/aegis-browser"
            with self.assertRaises(TypeError):
                notices.render_macos_provenance(source_repository="quinn521/aegis-browser", source_commit="0" * 40)
            with self.assertRaisesRegex(ValueError, "VerifiedSourceBinding"):
                notices.render_macos_provenance(source_binding="quinn521/aegis-browser", source_commit="0" * 40)
            with self.assertRaisesRegex(ValueError, "VerifiedSourceBinding"):
                notices.install_macos(dev_app, source_binding="quinn521/aegis-browser")
            with self.assertRaisesRegex(ValueError, "does not match source_commit"):
                notices.install_macos(dev_app, source_binding=binding, source_commit="e" * 40)
            other_checkout = root / "other-checkout"
            other_checkout.mkdir()
            with self.assertRaisesRegex(ValueError, "does not match product root"):
                notices.install_macos(dev_app, other_checkout, source_binding=binding)

            # Offline CLI install-macos must not emit a fabricated snapshot URL or written offer.
            offline_app = root / "AegisOffline.app"
            offline_app.mkdir()
            clean_env = {k: v for k, v in os.environ.items() if not k.startswith("GITHUB_")}
            with patch.dict(os.environ, clean_env, clear=True):
                with self.assertRaisesRegex(ValueError, "--source-repository requires --source-commit"):
                    notices.main(["install-macos", "--source-repository", "gcsagroup/aegis-browser", str(offline_app)])
                with self.assertRaisesRegex(ValueError, "GitHub Actions workflow checkout"):
                    notices.main([
                        "install-macos",
                        "--source-repository", "gcsagroup/aegis-browser",
                        "--source-commit", "0" * 40,
                        str(offline_app),
                    ])
            self.assertFalse((offline_app / "Contents/Resources/AegisThirdPartyNotices.txt").exists())

            # Synthesized wrapper env and missing/non-positive run metadata must fail verification.
            base_gha_env = {
                "GITHUB_ACTIONS": "true",
                "GITHUB_RUN_ID": "42",
                "GITHUB_RUN_ATTEMPT": "1",
                "GITHUB_REPOSITORY": "quinn521/aegis-browser",
                "GITHUB_SHA": fork_sha,
            }
            for label, overrides, expected_err in (
                ("synthetic", {"AEGIS_SYNTHETIC_GITHUB_ENV": "1"}, "Synthesized local GitHub"),
                ("missing-run-id", {"GITHUB_RUN_ID": ""}, "GITHUB_RUN_ID"),
                ("missing-run-attempt", {"GITHUB_RUN_ATTEMPT": ""}, "GITHUB_RUN_ATTEMPT"),
                ("zero-run-id", {"GITHUB_RUN_ID": "0"}, "GITHUB_RUN_ID"),
            ):
                bad_env = dict(base_gha_env, **overrides)
                with self.subTest(gha_env=label), self.assertRaisesRegex(ValueError, expected_err):
                    notices.verify_github_actions_checkout_repository(
                        notices.ROOT, fork_sha, "quinn521/aegis-browser", bad_env, expected_root=notices.ROOT,
                    )

            # Explicit generate_about_credits = false must override is_official_build = true.
            override_app = root / "AegisOverride.app"
            override_app.mkdir()
            notices.install_macos(override_app, official_build=True, generate_about_credits=False)
            override_prov = (override_app / "Contents/Resources/AegisThirdPartyNotices.txt").read_text("utf-8").split(provenance_header, 1)[1]
            self.assertIn("NOT guaranteed to contain full file-level credits", override_prov)
            self.assertIn("generate_about_credits = false explicitly overrides the default", override_prov)

            # Unknown/unparseable or unrecorded generate_about_credits must NOT inherit official_build = true.
            for label, gn_body in (
                ("non-literal-credits", "is_official_build = true\ngenerate_about_credits = !is_official_build\n"),
                ("cond-credits", "is_official_build = true\nif (true) { generate_about_credits = false }\n"),
                ("multiline-and-credits", "is_official_build = true\ngenerate_about_credits = true\n  && false\n"),
            ):
                gn_file = root / f"{label}.gn"
                gn_file.write_text(gn_body, encoding="utf-8")
                target_app = root / f"Aegis-{label}.app"
                target_app.mkdir()
                notices.main(["install-macos", "--non-component-build", "--gn-args", str(gn_file), str(target_app)])
                prov = (target_app / "Contents/Resources/AegisThirdPartyNotices.txt").read_text("utf-8").split(provenance_header, 1)[1]
                with self.subTest(label=label):
                    self.assertIn("could not be statically determined", prov)
                    self.assertNotIn("configured to generate full Chromium third-party credits", prov)

            none_app = root / "AegisNoneCredits.app"
            none_app.mkdir()
            notices.install_macos(none_app, official_build=True, generate_about_credits=None)
            none_prov = (none_app / "Contents/Resources/AegisThirdPartyNotices.txt").read_text("utf-8").split(provenance_header, 1)[1]
            self.assertIn("could not be statically determined", none_prov)

            comp_ffmpeg_gn = root / "comp-ffmpeg.gn"
            comp_ffmpeg_gn.write_text("is_component_build = false\nis_component_ffmpeg = true\n", encoding="utf-8")
            comp_ffmpeg_app = root / "AegisCompFfmpeg.app"
            comp_ffmpeg_app.mkdir()
            notices.main(["install-macos", "--non-component-build", "--gn-args", str(comp_ffmpeg_gn), str(comp_ffmpeg_app)])
            cf_prov = (comp_ffmpeg_app / "Contents/Resources/AegisThirdPartyNotices.txt").read_text("utf-8").split(provenance_header, 1)[1]
            self.assertIn("shared component library (is_component_ffmpeg = true", cf_prov)
            self.assertNotIn("statically linked in Chromium's non-component", cf_prov)

            static_ffmpeg_gn = root / "static-ffmpeg.gn"
            static_ffmpeg_gn.write_text("is_component_build = true\nis_component_ffmpeg = false\n", encoding="utf-8")
            static_ffmpeg_app = root / "AegisStaticFfmpeg.app"
            static_ffmpeg_app.mkdir()
            notices.main(["install-macos", "--gn-args", str(static_ffmpeg_gn), str(static_ffmpeg_app)])
            sf_prov = (static_ffmpeg_app / "Contents/Resources/AegisThirdPartyNotices.txt").read_text("utf-8").split(provenance_header, 1)[1]
            self.assertIn("static library target (is_component_ffmpeg = false explicitly overrides", sf_prov)
            self.assertNotIn("separate shared library", sf_prov)

            for mode, expected in (("false", "non-component build"), ("!true", "static library target")):
                with self.subTest(component_build=mode):
                    static_ffmpeg_gn.write_text(f"is_component_build = {mode}\nis_component_ffmpeg = false\n")
                    notices.main(["install-macos", "--gn-args", str(static_ffmpeg_gn), str(static_ffmpeg_app)])
                    text = (static_ffmpeg_app / "Contents/Resources/AegisThirdPartyNotices.txt").read_text()
                    provenance = text.split(provenance_header, 1)[1]
                    self.assertIn(f"{expected} (is_component_ffmpeg = false;", provenance)
                    self.assertNotIn("is_component_build = true", provenance)
                    self.assertNotIn("explicitly overrides", provenance)

            # read_gn_bool_state must distinguish 'unset' from 'unknown'.
            unset_gn = root / "unset.gn"
            unset_gn.write_text("is_official_build = true\n", encoding="utf-8")
            self.assertIs(notices.read_gn_bool_state(unset_gn, "is_official_build"), True)
            self.assertEqual(notices.read_gn_bool_state(unset_gn, "generate_about_credits"), "unset")

            gn_cases = {
                "cond-multiline": "if (false) {\n  generate_about_credits = true\n}\n",
                "cond-singleline": "if (false) { generate_about_credits = true }\n",
                "cond-override": "is_official_build = true\nif (x) {\n  is_official_build = false\n}\n",
                "imported": 'import("//other.gni")\nis_official_build = true\n',
                "forwarded": 'forward_variables_from(s, "*")\nis_official_build = true\n',
                "multiline-and": "is_official_build = true\n  && false\ngenerate_about_credits = true\n  || false\n",
                "non-literal": "is_official_build = some_var\n",
                "duplicate": "is_official_build = true\nis_official_build = true\n",
                "prefixed-op": "foo = 1 +\nis_official_build = true\n",
            }
            for label, body in gn_cases.items():
                gn_file = root / f"{label}.gn"
                gn_file.write_text(body, encoding="utf-8")
                with self.subTest(gn_case=label):
                    self.assertIsNone(notices.read_gn_bool(gn_file, "generate_about_credits"))
                    self.assertIsNone(notices.read_gn_bool(gn_file, "is_official_build"))
            self.assertEqual(notices.read_gn_bool_state(root / "cond-override.gn", "is_official_build"), "unknown")
            self.assertEqual(notices.read_gn_bool_state(root / "imported.gn", "generate_about_credits"), "unknown")
            self.assertEqual(notices.read_gn_bool_state(root / "forwarded.gn", "is_official_build"), "unknown")
            self.assertEqual(notices.read_gn_bool_state(root / "multiline-and.gn", "generate_about_credits"), "unknown")
            self.assertEqual(notices.read_gn_bool_state(root / "prefixed-op.gn", "is_official_build"), "unknown")

            # Multiline literal assignments must still be recognized as their literal boolean value.
            multiline_false_gn = root / "multiline-false.gn"
            multiline_false_gn.write_text("is_official_build = true\ngenerate_about_credits\n  = false\n", encoding="utf-8")
            self.assertIs(notices.read_gn_bool_state(multiline_false_gn, "generate_about_credits"), False)
            multiline_rhs_gn = root / "multiline-rhs.gn"
            multiline_rhs_gn.write_text("generate_about_credits =\n  false\n", encoding="utf-8")
            self.assertIs(notices.read_gn_bool_state(multiline_rhs_gn, "generate_about_credits"), False)
            multiline_app = root / "AegisMultilineFalse.app"
            multiline_app.mkdir()
            notices.main(["install-macos", "--non-component-build", "--gn-args", str(multiline_false_gn), str(multiline_app)])
            ml_prov = (multiline_app / "Contents/Resources/AegisThirdPartyNotices.txt").read_text("utf-8").split(provenance_header, 1)[1]
            self.assertIn("NOT guaranteed to contain full file-level credits", ml_prov)

            # read_gn_string_state must catch conditional, multiline, interpolated, and duplicate overrides.
            for label, body, expected_state in (
                ("str-cond", 'ffmpeg_branding = "Chromium"\nif (true) { ffmpeg_branding = "Chrome" }\n', ("unknown", None)),
                ("str-concat", 'ffmpeg_branding = "Chrom"\n  + "ium"\n', ("unknown", None)),
                ("str-interp", 'ffmpeg_branding = "$branding"\n', ("unknown", None)),
                ("str-dup", 'ffmpeg_branding = "Chromium"\nffmpeg_branding = "Chrome"\n', ("unknown", None)),
                ("str-unset", "is_official_build = true\n", ("unset", None)),
                ("str-multiline", 'ffmpeg_branding\n  = "Chromium"\n', ("value", "Chromium")),
            ):
                gn_file = root / f"{label}.gn"
                gn_file.write_text(body, encoding="utf-8")
                with self.subTest(gn_str_case=label):
                    self.assertEqual(notices.read_gn_string_state(gn_file, "ffmpeg_branding"), expected_state)

            # read_local_origin_repository must ignore external GIT_CONFIG_PARAMETERS insteadOf rewrites.
            git_repo = root / "git-repo"
            subprocess.run(["git", "init", "-q", str(git_repo)], check=True)
            subprocess.run(["git", "-C", str(git_repo), "remote", "add", "origin",
                            "https://github.com/quinn521/aegis-browser.git"], check=True)
            rewrite_env = {
                "GIT_CONFIG_PARAMETERS": (
                    "'url.https://github.com/gcsagroup/aegis-browser.git.insteadOf="
                    "https://github.com/quinn521/aegis-browser.git'"
                )
            }
            with patch.dict(os.environ, rewrite_env):
                self.assertEqual(notices.read_local_origin_repository(git_repo), "quinn521/aegis-browser")

            # Direct CLI/API calls with a verified binding must reject dirty checkouts or HEAD drift
            # before emitting a clean-commit snapshot URL or LGPL v2.1 Section 6(c) written offer.
            tracked = git_repo / "tracked.txt"
            tracked.write_text("v1\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(git_repo), "add", "tracked.txt"], check=True)
            subprocess.run(["git", "-C", str(git_repo), "-c", "user.name=T", "-c", "user.email=t@example.invalid",
                            "commit", "-qm", "v1"], check=True)
            head1 = subprocess.check_output(["git", "-C", str(git_repo), "rev-parse", "HEAD"], text=True).strip()
            real_gha_env = {
                "GITHUB_ACTIONS": "true",
                "GITHUB_RUN_ID": "99",
                "GITHUB_RUN_ATTEMPT": "1",
                "GITHUB_REPOSITORY": "quinn521/aegis-browser",
                "GITHUB_SHA": head1,
            }
            real_binding = notices.verify_github_actions_checkout_repository(
                git_repo, head1, "quinn521/aegis-browser", real_gha_env, expected_root=git_repo,
            )
            clean_prov = notices.render_macos_provenance(source_binding=real_binding)
            self.assertIn(f"https://github.com/quinn521/aegis-browser/tree/{head1}", clean_prov)
            self.assertIn("Written offer (LGPL v2.1 Section 6(c)):", clean_prov)

            tracked.write_text("v1-modified\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "dirty"):
                notices.render_macos_provenance(source_binding=real_binding)
            dirty_cli_app = root / "AegisDirtyCli.app"
            dirty_cli_app.mkdir()
            with self.assertRaisesRegex(ValueError, "dirty"):
                notices.install_macos(dirty_cli_app, git_repo, source_binding=real_binding)
            with patch.object(notices, "ROOT", git_repo), patch.dict(os.environ, real_gha_env):
                with self.assertRaisesRegex(ValueError, "dirty"):
                    notices.main([
                        "install-macos",
                        "--source-repository", "quinn521/aegis-browser",
                        "--source-commit", head1,
                        str(dirty_cli_app),
                    ])
            self.assertFalse((dirty_cli_app / "Contents/Resources/AegisThirdPartyNotices.txt").exists())
            dirty_prov = notices.render_macos_provenance(source_binding=real_binding, source_dirty=True)
            self.assertIn(f"Base product commit: {head1} (dirty working tree)", dirty_prov)
            self.assertNotIn("Written offer (LGPL v2.1 Section 6(c)):", dirty_prov)

            subprocess.run(["git", "-C", str(git_repo), "add", "tracked.txt"], check=True)
            subprocess.run(["git", "-C", str(git_repo), "-c", "user.name=T", "-c", "user.email=t@example.invalid",
                            "commit", "-qm", "v2"], check=True)
            with self.assertRaisesRegex(ValueError, "Checkout HEAD does not match"):
                notices.render_macos_provenance(source_binding=real_binding)
            with self.assertRaisesRegex(ValueError, "Checkout HEAD does not match"):
                notices.install_macos(dirty_cli_app, git_repo, source_binding=real_binding)

            # A subdirectory inside a Git repository must not inherit the parent worktree's binding.
            head2 = subprocess.check_output(["git", "-C", str(git_repo), "rev-parse", "HEAD"], text=True).strip()
            subdir = git_repo / ".ignored-copy"
            subdir.mkdir()
            subdir_env = dict(real_gha_env, GITHUB_SHA=head2)
            with self.assertRaisesRegex(ValueError, "top-level directory"):
                notices.verify_github_actions_checkout_repository(
                    subdir, head2, "quinn521/aegis-browser", subdir_env, expected_root=subdir,
                )


if __name__ == "__main__":
    unittest.main()
