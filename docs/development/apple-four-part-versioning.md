# Apple four-part version mapping (iOS / macOS)

English · [简体中文](apple-four-part-versioning.zh-CN.md) · [繁體中文](apple-four-part-versioning.zh-TW.md)

This document describes how the Aegis four-part product version `A.B.C.N` is written into Apple `Info.plist` keys, tags and update feeds. iOS and macOS map it differently because they ship through different channels: iOS through App Store Connect, macOS through Sparkle self-update.

## 1. Meaning of the four parts

| Part | Meaning | Rule |
| --- | --- | --- |
| `A.B.C` | Product version (major.minor.patch) | Each part is a decimal integer without leading zeros; changes land through a PR |
| `N` | Build sequence number | Positive integer that increases globally within one platform and does not reset when `A.B.C` changes; never reused once allocated |

Example: `8.0.0.362` means product version `8.0.0`, build sequence `362`.

Each platform has its own `N` sequence. The iOS allocation key is `(application, 'IOS', A.B.C, N)` (`scripts/release/product_delivery.py` `allocation()`); the `macos-stable` release line keeps the macOS `N` increasing on its own. The two platforms do not need to share `N`.

## 2. Apple key constraints

| Key | Apple documentation |
| --- | --- |
| `CFBundleShortVersionString` | User-visible version; the required format is three period-separated integers, such as `10.14.1`; only digits and periods |
| `CFBundleVersion` | Build version; one to three period-separated integers; more integers are allowed but the system ignores them; missing integers are treated as zero |

Sources:

- https://developer.apple.com/documentation/bundleresources/information-property-list/cfbundleshortversionstring
- https://developer.apple.com/documentation/bundleresources/information-property-list/cfbundleversion

Conclusion: a four-part number cannot be written as-is into either key. It must be split or converted.

## 3. iOS

### 3.1 Mapping

| Location | Value | Example (`1.1.0.201`) |
| --- | --- | --- |
| `MARKETING_VERSION` → `CFBundleShortVersionString` | `A.B.C` | `1.1.0` |
| `CURRENT_PROJECT_VERSION` → `CFBundleVersion` | `N` (single integer) | `201` |
| Candidate tag (proposed, see `docs/plans/ios-tag-delivery/SDD.zh-CN.md`) | `candidate/ios/vA.B.C.N-<alpha\|beta\|release>` | `candidate/ios/v1.1.0.201-beta` |
| Public tag (existing, created by the GitHub Release workflow) | `ios/<version>-<beta\|release>.<build>` | `ios/1.1.0-release.201` |

### 3.2 Source of truth and checks

- At packaging time fastlane passes `MARKETING_VERSION` and `CURRENT_PROJECT_VERSION` as xcargs (`fastlane/lib/release.rb:398`). `Info.plist` contains `$(MARKETING_VERSION)` and `$(CURRENT_PROJECT_VERSION)`.
- Tag delivery treats the tag as authoritative. `MARKETING_VERSION` in `apps/ios/project.yml` must equal `A.B.C`, otherwise the tag is rejected, so the marketing version can only change through a PR.
- `CURRENT_PROJECT_VERSION` in `project.yml` is only the local build default and is not checked.
- `N` must exceed the largest value already allocated: the maximum of the high-water record, historical iOS tags and the largest build in App Store Connect.

### 3.3 Required change first

On main, `apps/ios/project.yml` currently has `MARKETING_VERSION: "1.2"` and `CURRENT_PROJECT_VERSION: 172`. 1.1.0 is in internal TestFlight testing and has not been submitted for review, so main stays on 1.1: change `MARKETING_VERSION` to `"1.1.0"` in a separate PR first. The first `N` after migration must be greater than `200` (the largest 1.1.0 build in run history), `172`, and the largest build in App Store Connect; verify the App Store Connect maximum with a read-only Status run first.

Comparisons pad to three parts (`allocation()` in `product_delivery.py` already normalizes this way), so `1.1` and `1.1.0` share one allocation key. New values always use three parts.

## 4. macOS

### 4.1 Mapping

| Location | Value | Example (`8.0.0.362`) |
| --- | --- | --- |
| Source constant `kProductVersion` | `A.B.C.N` | `8.0.0.362` (`apps/browser/overlay/chrome/browser/ui/webui/help/aegis_github_update.h`) |
| Display label `kProductVersionLabel` | `Ver A.B (N)` | `Ver 8.0 (362)` |
| Custom key `AegisProductVersion` | `A.B.C.N` | `8.0.0.362` |
| `CFBundleShortVersionString` | Chromium engine version, not the product version | Test sample `158.0.8127.89` |
| `CFBundleVersion` | Derived from `N`, see 4.2 | `9000.3.62` |
| appcast `sparkle:shortVersionString` | `A.B.C.N` | `8.0.0.362` |
| appcast `sparkle:version` | Same as `CFBundleVersion` | `9000.3.62` |
| Release tag | `vA.B.C.N` | `v8.0.0.362` |

### 4.2 `CFBundleVersion` conversion

`apps/browser/scripts/macos_sparkle.py` `bundle_version()`:

```text
CFBundleVersion = (9000 + N // 10000) . (N // 100 % 100) . (N % 100)
```

- The input must be four numeric parts without leading zeros, with `1 ≤ N ≤ 9999999`.
- The result is three integers, which meets Apple's `CFBundleVersion` requirement, and it increases monotonically with `N`. Sparkle compares `CFBundleVersion`, so its update order follows `N`.
- Examples: `N=349` → `9000.3.49`, `N=350` → `9000.3.50`, `N=362` → `9000.3.62`.
- Signing requires `CFBundleVersion == bundle_version(AegisProductVersion)` and rejects a mismatch (`macos_sparkle.py:133`).

### 4.3 Why macOS does not reuse the iOS split

- `CFBundleShortVersionString` already holds the Chromium engine version, so the product version can only live in a custom key.
- Sparkle uses `CFBundleVersion` to decide whether an update exists. It must increase monotonically with product builds and cannot mix with the Chromium build number.
- The legacy client Ver 7.5 (348) only recognizes strict four-part `v` tags on the repository's Latest release, so the tag keeps the full four-part number.

## 5. Platform comparison

| Item | iOS | macOS |
| --- | --- | --- |
| Where the four-part number lives | Tag; split into two keys in `Info.plist` | `AegisProductVersion`, tag, appcast |
| `CFBundleShortVersionString` | `A.B.C` | Chromium engine version |
| `CFBundleVersion` | `N` | `9000+N//10000 . N//100%100 . N%100` |
| Source of truth | Tag, checked against `MARKETING_VERSION` in `project.yml` | `kProductVersion` in `aegis_github_update.h` |
| Trigger | Pushing a candidate tag (proposed) | Version file change on `main` |
| Increase rule | `N` greater than the high-water record, historical tags and the largest ASC build | Product version and fourth part increase on every release |
| Who compares versions | App Store Connect / TestFlight (a build must be higher within the same marketing version) | Sparkle (compares `sparkle:version`) |

## 6. Common rules

1. No part has leading zeros, so each version has exactly one string form.
2. Once `N` is allocated, even if the build fails, it is retired and never reused.
3. Keys written to `Info.plist` must satisfy the Apple constraints in section 2. The full four-part number lives only in tags, custom keys or update feeds.
4. Changing `A.B.C` requires a PR. Tags and workflow inputs cannot invent a product version.

## 7. Not verified

- Whether App Store Connect requires builds to increase across marketing versions. This design increases `N` globally, so it does not depend on the answer.
- Whether a four-part Chromium version in `CFBundleShortVersionString` affects macOS distribution outside the App Store. Chromium-based browsers already do this; this document does not change it.
