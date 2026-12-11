# Apple four-part version mapping (iOS / macOS)

English · [简体中文](apple-four-part-versioning.zh-CN.md) · [繁體中文](apple-four-part-versioning.zh-TW.md)

For each platform and three-part product version `A.B.C`, builds start at 1. The fourth number `N` increases within that version. The main app stores the full product version in `AegisProductVersion`.

| Field | iOS | macOS after the bridge |
| --- | --- | --- |
| Product version source | `apps/ios/project.yml` | `kProductVersion` in the desktop version header |
| `CFBundleShortVersionString` | `A.B.C` | `A.B.C` |
| `CFBundleVersion` | `N` | Encoded Mac install serial `S` |
| Public tag for a new package | `ios/vA.B.C.N-<channel>` | `vA.B.C.N` |

The iOS migration selects `1.1.0 (48)` in the project. The main app records `1.1.0.48`. A candidate tag such as `candidate/ios/v1.1.0.48-alpha` must match both project fields. The historical project values `1.2 / 172` came from engineering builds. Before an upload, check the exact iOS version in App Store Connect, including pending Build Uploads. Use Apple’s build and upload records to establish occupancy. [iOS delivery](ios-release.md)

macOS keeps the Chromium version in `AegisChromiumVersion`. The bridge plan uses `v10.1.0.395` followed by `v0.8.0.1`. For installation ordering, serial 395 maps to `9000.3.95`, and serial 396 maps to `9000.3.96`. The formula is `(9000 + S // 10000).(S // 100 % 100).(S % 100)`. The desktop updater retains the bare tag and repository Latest. The bridge retains Finder Short `0.8.0`. [macOS stable delivery](macos-stable.zh-CN.md)

Apple defines the two standard bundle keys separately. [Short version](https://developer.apple.com/documentation/bundleresources/information-property-list/cfbundleshortversionstring) · [Build version](https://developer.apple.com/documentation/bundleresources/information-property-list/cfbundleversion)
