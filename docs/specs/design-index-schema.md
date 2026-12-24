# Design Index Schema

Version: 1.0.0-draft
Date: 2026-03-17
Parent: [README.md](./README.md)

> **Machine-readable schema:** [`docs/contracts/schemas/design-index.schema.json`](../contracts/schemas/design-index.schema.json) (generated SoT; this page is the human explanation).

---

## 1. Purpose

The Design Index is the top-level descriptor for a versioned FPGA design. It lists all available platform-specific builds and provides the metadata needed for platform resolution.

Analogous to an [OCI Image Index](https://github.com/opencontainers/image-spec/blob/main/image-index.md).

## 2. Schema

```yaml
# Required
schema: fabricgate-index/v1    # Fixed schema identifier (treated as this value when omitted)
name: <namespace>/<design>     # Lowercase, [a-z0-9-]+/[a-z0-9-]+
version: <semver>              # Semantic versioning (X.Y.Z)

# Optional metadata
summary: <string>              # One-line description (max 200 chars)
license: <SPDX-identifier>    # e.g., MIT, Apache-2.0, BSD-3-Clause
author: <string>               # Author or organization name
repository: <url>              # Source repository URL (http/https only)
docs: <url>                    # Documentation URL (http/https only)
tags: [<string>, ...]          # Searchable tags (max 10)

# Required: at least one platform
platforms:
  - platform: <board_id>/<runtime> # Platform ID (Board DB canonical board_id)
    digest: <algo>:<hex>           # Content-addressable digest of Platform Manifest
    size: <int>                    # Total artifact size in bytes (optional)
    speed_grade:                   # Optional: speed grade compatibility
      min: <string>                # Minimum required speed grade
      tested: [<string>, ...]      # Actually tested speed grades
    shell_dependency:              # Optional: partial bitstream only — static shell dependency
      name: <namespace>/<design>
      version: =<X.Y.Z>            # Exact match only
      sha256: <64-hex>             # Required: shell bitstream hex digest (ADR-009 pin)
```

## 3. Field Specifications

### 3.1 `schema`

Fixed value: `fabricgate-index/v1`. When omitted, the index is read as `fabricgate-index/v1`; any other value is an error.

Must be the first field. Used for schema detection and forward compatibility.

### 3.2 `name`

Format: `{namespace}/{design}`

```
Regex: ^[a-z0-9]([a-z0-9-]*[a-z0-9])?/[a-z0-9]([a-z0-9-]*[a-z0-9])?$
Max length: 128 characters total
```

- `namespace`: Organization or user (e.g., `xilinx`, `univ-tokyo`, `community`)
- `design`: Design name (e.g., `axi-dma-demo`, `blink`, `fft-accelerator`)

### 3.3 `version`

Semantic versioning: `MAJOR.MINOR.PATCH`

```
Regex: ^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$
```

Pre-release labels (`-alpha`, `-rc.1`) are NOT supported in v1.

### 3.5 `license`

Optional. SPDX license expression.

```
Pattern: ^([A-Za-z0-9\-.+]+)(\s+(AND|OR|WITH)\s+[A-Za-z0-9\-.+]+)*$
Max length: 512 characters
```

Examples of valid values:

| Value | Notes |
|---|---|
| `MIT` | Single SPDX identifier |
| `Apache-2.0` | Single SPDX identifier |
| `GPL-2.0-only` | Version-qualified identifier |
| `MIT AND Apache-2.0` | Compound expression (components under different licenses) |
| `MIT OR GPL-2.0-only` | User choice expression |
| `GPL-2.0-only WITH Classpath-exception-2.0` | Exception expression |
| `LicenseRef-custom` | User-defined license reference |

> **Note:** The registry validates the **format** of the expression (regex match) but does NOT enforce that the identifier exists in the SPDX license list. Non-standard identifiers are accepted with a `WARNING` in server logs.

### 3.4 `platforms[]`

At least one entry required.

#### `platform`

Format: `{board_id}/{runtime}`

```
board_id: ^[a-z0-9]([a-z0-9-]*[a-z0-9])?$
runtime:  ^[a-z0-9]([a-z0-9-]*[a-z0-9])?$
```

`board_id` は FabricGate Board DB のカノニカル識別子（小文字）。CLI が HWH の `BOARDPART` 属性を Board DB で引き当てて自動解決する。

**仮想 board_id**（登録ボードが見つからない場合に CLI が自動生成）：

| 種別 | パターン | 例 | 用途 |
|------|----------|-----|------|
| generic | `generic-{device_family}` | `generic-xczu7ev` | AXI-only デザイン、デバイス互換 |
| custom  | `custom-{device}-{package}` | `custom-xczu7ev-ffvc1156` | 未登録カスタムボード |

`generic-*` は同一 device_family を持つすべてのボードで自動マッチする。`custom-*` は同一 ID の完全一致のみマッチ。

Known board_id values (the bundled `official.yaml`, see `board-db-schema.md`):

| board_id | Board | device |
|----------|-------|--------|
| `zcu104` | ZCU104 | xczu7ev-ffvc1156-2-e |
| `zcu106` | ZCU106 | xczu7ev-ffvc1156-2-e |
| `zcu102` | ZCU102 | xczu9eg-ffvb1156-2-e |
| `ultra96-v2` | Ultra96-V2 | xczu3eg-sbva484-1-i |
| `pynq-zu` | PYNQ-ZU | xczu5eg-sfvc784-1-e |
| `kv260` | Kria KV260 | xck26-sfvc784-2LV-c |
| `kr260` | Kria KR260 | xck26-sfvc784-2LV-c |
| `zcu111` | ZCU111 RFSoC | xczu28dr-ffvg1517-2-e |
| `rfsoc2x2` | RFSoC 2x2 | xczu28dr-ffvg1517-2-e |
| `rfsoc4x2` | RFSoC 4x2 | xczu48dr-ffvg1517-2-e |
| `zcu208` | ZCU208 RFSoC | xczu48dr-fsvg1517-2-e |
| `zcu216` | ZCU216 RFSoC | xczu49dr-ffvf1760-2-e |
| `pynq-z2` | PYNQ-Z2 | xc7z020clg400-1 |
| `pynq-z1` | PYNQ-Z1 | xc7z020clg400-1 |
| `ebaz4205` | EBAZ4205 | xc7z010clg400-1 |
| `te0802-2cg` | Trenz Electronic TE0802 (XCZU2CG) | xczu2cg-sbva484-1-e |
| `tangnano9k` | Sipeed Tang Nano 9K | GW1NR-LV9QN88PC6/I5 |
| `tangnano4k` | Sipeed Tang Nano 4K | GW1NSR-LV4CQN48PC6/I5 |
| `tangnano20k` | Sipeed Tang Nano 20K | GW2AR-LV18QN88C8/I7 |
| `tangmega138kpro` | Sipeed Tang Mega 138K Pro | GW5AST-LV138FPG676AC1/I0 |
| `shrike-lite` | Vicharak Shrike-Lite | SLG47910V |
| `pico-ice` | pico-ice | ice40up5k-sg48 |
| `generic-xczu7ev` | (virtual) | xczu7ev（任意パッケージ）|
| `generic-xc7z020` | (virtual) | xc7z020（任意パッケージ）|

Known runtime values: `pynq`, `linux-fpgamgr`, `nanopynq`, `programmer`

Registry MAY reject unknown board_id/runtime values in strict mode, or accept them in permissive mode.

#### `digest`

Content-addressable digest of the Platform Manifest file.

Format: `sha256:<64-hex-chars>`

```
Regex: ^sha256:[0-9a-f]{64}$
```

Used for integrity verification and Platform Manifest retrieval.

The registry rejects a publish whose `digest` is not the SHA-256 of the Platform Manifest it receives (`400 DIGEST_MISMATCH`). `fabricgate push` computes it from the manifest it uploads, so the placeholder that `fabricgate build` writes can stay in the file.

#### `speed_grade`

Optional. Declares speed grade compatibility.

- `min`: The speed grade the design was synthesized for. Faster grades (higher absolute number for Xilinx) are compatible.
- `tested`: List of speed grades with confirmed hardware test results.

Xilinx speed grade ordering (slowest → fastest): `-1` < `-2` < `-3`

Compatibility rule: if design targets `min: "-2"`, it runs on `-2` and `-3`, NOT on `-1`.

#### `shell_dependency`

Optional. Declares the static Shell this partial bitstream was built against.
Required when the corresponding Platform Manifest has `bitstream_type: partial`.

| Field | Description |
|-------|-------------|
| `name` | Shell design reference (`namespace/design`) |
| `version` | Exact shell version (`=X.Y.Z`) — no ranges allowed |
| `sha256` | Required. SHA-256 hex digest of the shell's bitstream artifact on the same platform (ADR-009 pin, as in platform-manifest-schema §2.6) |

## 4. Examples

### 4.1 Minimal (single platform)

```yaml
schema: fabricgate-index/v1
name: univ-lab/fft-demo
version: 0.1.0
platforms:
  - platform: zcu104/pynq
    digest: sha256:a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2
```

### 4.1b AXI-only design (generic virtual board)

```yaml
schema: fabricgate-index/v1
name: univ-lab/fft-demo
version: 0.1.0
summary: "FFT demo — AXI-only, device-portable"
platforms:
  - platform: generic-xczu7ev/pynq   # AXI-only: xczu7ev を持つ全ボードで自動マッチ
    digest: sha256:a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2
    speed_grade:
      min: "-2"
      tested: ["-2"]
```

### 4.2 Multi-platform with metadata

```yaml
schema: fabricgate-index/v1
name: fabricgate/blink
version: 1.0.0
summary: "LED blink reference design — multi-platform demo"
license: Apache-2.0
author: FabricGate Project
repository: https://github.com/fabricgate/blink
tags: [reference, blink, led, getting-started]

platforms:
  - platform: zcu104/pynq
    digest: sha256:aabbccddaabbccddaabbccddaabbccddaabbccddaabbccddaabbccddaabbccdd
    size: 256000
    speed_grade:
      min: "-2"
      tested: ["-2"]

  - platform: zcu104/linux-fpgamgr
    digest: sha256:eeff0011eeff0011eeff0011eeff0011eeff0011eeff0011eeff0011eeff0011
    size: 258000
    speed_grade:
      min: "-2"
      tested: ["-2"]

  - platform: pico-ice/nanopynq
    digest: sha256:22334455223344552233445522334455223344552233445522334455223344556
    size: 32000
```

### 4.3 Zynq-7000 dual-runtime

```yaml
schema: fabricgate-index/v1
name: xilinx/axi-dma-demo
version: 2.0.1
summary: "AXI DMA streaming demo with loopback test"
license: MIT
tags: [dma, axi-stream, zynq]

platforms:
  - platform: pynq-z2/pynq
    digest: sha256:11112222111122221111222211112222111122221111222211112222111122223
    speed_grade:
      min: "-1"
      tested: ["-1"]

  - platform: pynq-z2/linux-fpgamgr
    digest: sha256:33334444333344443333444433334444333344443333444433334444333344445
    speed_grade:
      min: "-1"
      tested: ["-1"]
```

## 5. Validation Rules

| Rule | Severity |
|------|----------|
| `schema`, if present, must be `fabricgate-index/v1` (omitted → `fabricgate-index/v1`) | Error |
| `name` must match regex | Error |
| `version` must be valid semver | Error |
| `platforms` must have ≥1 entry | Error |
| Each `platform` must match `board_id/runtime` format | Error |
| Each `digest` must be valid sha256 | Error |
| No duplicate `(platform, shell_dependency)` combination within one index | Error |
| `license`, if present, must match SPDX expression pattern (§3.5) | Error |
| `license` empty string is not permitted; use `null` / omit for "no license" | Error |
| `license` identifier not in the published SPDX license list | Warning |
| `repository` / `docs`, if present, must be `http://` or `https://` URLs without whitespace, control characters, or a user name or password before the host (they are shown as links) | Error |
| `summary` and each of `tags` must not contain HTML markup or JavaScript (`<tag`, `on…=`, `javascript:`, `vbscript:`) | Error |
| `summary`, `author`, `license`, each of `tags`, `repository`, `docs` and `speed_grade` must not contain control characters (Unicode `Cc`, line feeds and tabs included), invisible or bidirectional format characters (`Cf`), lone surrogates (`Cs`), U+2028 or U+2029. U+200C and U+200D are accepted, except in `repository` and `docs` | Error (not checked by `pull`) |
| `summary` max 200 chars | Error |
| `tags` max 10 items | Error |
| `speed_grade.tested` should include `speed_grade.min` | Warning |

## 6. Registry Storage

The Design Index is stored in the registry database and returned by the API. It is NOT stored as a raw YAML file in S3. The YAML representation shown here is the canonical serialization format for `fabricgate push` and human authoring.

The registry stores:
- Parsed fields in PostgreSQL (searchable, indexable)
- Platform Manifest files in S3 (content-addressed by digest)
- Artifact files in S3 (content-addressed by digest)
