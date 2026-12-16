# Apple four-part version mapping (iOS / macOS)

English · [简体中文](apple-four-part-versioning.zh-CN.md) · [繁體中文](apple-four-part-versioning.zh-TW.md)

For each platform and three-part product version `A.B.C`, builds start at 1. The fourth number `N` increases within that version. The proposed iOS mapping stores the full product version in `AegisProductVersion`.

| Field | iOS | macOS after the bridge |
| --- | --- | --- |
| Product version source | `apps/ios/project.yml` | `kProductVersion` in the desktop version header |
| `CFBundleShortVersionString` | `A.B.C` | `A.B.C` |
| `CFBundleVersion` | `N` | Encoded Mac install serial `S` |
| Proposed public tag | `ios/vA.B.C.N-<channel>` | `vA.B.C.N` |

The fork uses `1.5 (194)` and upstream main uses `12.0 (450)`. Open proposal #374 suggests `1.1.0 (48)`. The baseline has not been promoted. New candidate tags must match the exact project version and build. Check ASC Builds and pending Build Uploads before allocation. [iOS delivery](ios-release.md)

macOS keeps the Chromium version in `AegisChromiumVersion`. The bridge plan uses `v10.1.0.395` followed by `v0.8.0.1`. For installation ordering, serial 395 maps to `9000.3.95`, and serial 396 maps to `9000.3.96`. The formula is `(9000 + S // 10000).(S // 100 % 100).(S % 100)`. The desktop updater retains the bare tag and repository Latest. The bridge retains Finder Short `0.8.0`. [macOS stable delivery](macos-stable.zh-CN.md)

Apple defines the two standard bundle keys separately. [Short version](https://developer.apple.com/documentation/bundleresources/information-property-list/cfbundleshortversionstring) · [Build version](https://developer.apple.com/documentation/bundleresources/information-property-list/cfbundleversion)
