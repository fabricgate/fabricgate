# Platform Manifest Schema

Version: 1.0.0-draft
Date: 2026-03-17
Parent: [README.md](./README.md)

> **Machine-readable schema:** [`docs/contracts/schemas/platform-manifest.schema.json`](../contracts/schemas/platform-manifest.schema.json) (generated SoT; this page is the human explanation).

---

## 1. Purpose

A Platform Manifest describes everything needed to apply a design on a specific platform. It is self-contained: given the manifest and its referenced artifacts, a runtime can operate without registry access.

Each runtime defines its own schema. The common envelope is minimal. This document defines:
1. Common envelope (all runtimes)
2. `pynq` runtime schema (MVP)
3. `linux-fpgamgr` runtime schema (MVP)
4. `nanopynq` runtime schema (Phase 3, included for forward reference)
5. `programmer` runtime schema

### 1.1 対象 runtime とスコープ（ADR-010）

対象 runtime は `pynq` / `linux-fpgamgr` / `nanopynq` / `programmer` の 4 つ。
**XRT/Alveo（`.xclbin`）は対象外**とする（ADR-010、再開条件付き）。

- `runtime` discriminated union への将来の `xrt` runtime 追加は**加算的**に可能（新 runtime 追加は既存 manifest を壊さない）。実装は行わない。
- **再開条件**（いずれかを満たしたら XRT/Alveo 対応の Issue を再オープン。詳細は ADR-010 参照）:
  1. Alveo/XRT ユーザーからの具体的な配布需要、またはスポンサー候補からの要望が観測される。
  2. `.xclbin` の取り扱い実態（PYNQ-on-XRT が無改変で consume するか、変換・付随ファイルが要るか）の追加調査が完了する。

## 2. Common Envelope

All Platform Manifests share this outer structure:

```yaml
schema: fabricgate-platform/v1
runtime: <runtime-id>          # Which runtime this manifest targets
board: <board_id>              # Board DB canonical ID (e.g., "zcu104", "generic-xczu7ev")
device_family: <string>        # Derived from Board DB (e.g., "xczu7ev"). Informational. Board ID form (§2.10)
design_ref: <namespace>/<design>:<version>  # Back-reference to parent Design Index

# Runtime-specific content follows (varies by runtime)
artifacts: { ... }
interfaces: [ ... ]            # Optional: declared IP interfaces
dependencies: [ ... ]          # Optional: required companion designs

# Shell lifecycle (applicable only when bitstream_type: shell)
status: deprecated | yanked    # Optional: set by Shell namespace owner
```

### 2.1 `design_ref`

Back-reference to the Design Index that contains this Platform Manifest. Used for provenance tracking and cache key generation.

Format: `{namespace}/{design}:{version}`

### 2.2 `artifacts`

Each runtime defines its own artifact schema. The common requirement:
- Every artifact file MUST have a `sha256` digest
- Filenames are relative to the manifest directory

### 2.3 `interfaces` (optional)

Declared IP interfaces, for documentation and cross-platform consistency linting.

```yaml
interfaces:
  - name: <string>             # IP instance name (e.g., "dsp0", "dma0")
    type: <string>             # Interface type (e.g., "axi-lite", "axi-stream", "gpio")
    base: <hex-string>         # Base address (optional, runtime-dependent)
    description: <string>      # Human-readable (optional)
```

This field is informational. Runtimes MAY ignore it. Tools MAY use it to warn when two Platform Manifests in the same Design Index declare different interface sets.

### 2.4 `dependencies` (optional)

Platform レベルの依存関係。このビットストリームの動作に必要な伴走 Design（ソフトウェアドライバ、帄原となるオーバーレイ、追加ビットストリーム等）を定義する。

```yaml
dependencies:
  - name: xilinx/axi-dma              # namespace/design
    version: "^1.0.0"                 # バージョンコンストレイント
    platform: xczu7ev/pynq            # Optional: デフォルトは親と同じ platform
    optional: false                   # Optional: デフォルト false
```

#### `name`

Format: `{namespace}/{design}` — `DesignName` 形式と共通

#### `version`

SemVer コンストレイント文字列。次の 4 形式のいずれか 1 つを書く（数字は ASCII の `0-9`）。

| 記法 | 意味 | 例 |
|---|---|---|
| `1.2.0` | 完全一致（先頭に `=` を付けない） | `1.2.0` のみ |
| `^1.2.0` | MAJOR 一致 (caret) | `>=1.2.0 <2.0.0` 相当 |
| `~1.2.0` | MINOR 一致 (tilde) | `>=1.2.0 <1.3.0` 相当 |
| `*` | 任意バージョン | — |

registry は条件を満たすバージョンのうち最新のもの（yank 済みを除く）を選ぶ。`^0.2.0` は `0.2.0` 以上の
`0.Y.Z` すべてに一致する（npm / Cargo の `^0.x` より広い）。

範囲指定や比較演算子は使えない。先頭に演算子を付けた形（`=1.2.0`、`>=1.0.0 <2.0.0` など）はスキーマ検証で
拒否される。`1.0.0 <2.0.0` のように後ろに述語を続けた形は現在のスキーマ検証を通るが、registry の依存解決では
解釈されず `409 DEPENDENCY_UNRESOLVABLE` になる。

#### `platform`

省略時は親 Platform Manifest と同じ platform に解決する。別 platform のビットストリームを依存する場合に明示する。

#### `optional`

`true` の場合、依存先が存在しなくても pull は成功する。欠如機能のみ失われる採オプション依存用。

#### 制約

- 1 Platform Manifest 内の `dependencies` エントリは最大 20 件
- 依存深度の最大値は 10（resolve 時にサーバーが緻出）
- 循環依存は publish 時にサーバーのバリデーションで检知・拒否する

---

### 2.5 `bitstream_type` (optional)

ビットストリームの部分的再構成（Partial Reconfiguration, PR / DFX）における種別を宣言する。

```yaml
bitstream_type: partial          # "shell" | "partial" — 省略時はスタンドアロン
```

| 値 | 意味 |
|---|---|
| `"shell"` | Static Shell ビットストリーム。PR の基礎となる完全ビットストリームで、Partial Module を受け入れる Reconfigurable Region (PBlock) を含む |
| `"partial"` | Partial Module ビットストリーム。Static Shell 上の特定 PBlock を部分的に再構成する |
| 省略 | スタンドアロン設計（PR 非対応の通常ビットストリーム）|

**制約:**
- `bitstream_type: partial` を持つ Platform Manifest は `shell_dependency` を必須とする
- `bitstream_type: shell` は `shell_dependency` を持ってはならない（依存深度最大 1 段）
- `bitstream_type: shell` の Platform Manifest は publish 時にレジストリへの登録が必要（`shell_dependency` の解決に使用）
- 1 Design Index 内の全 Platform Manifest は同一の `bitstream_type` を共有すること（publish 時制約、不一致時は `BITSTREAM_TYPE_CONFLICT` エラー）

---

### 2.6 `shell_dependency` (`bitstream_type: partial` のみ)

Partial Module が依存する Static Shell デザインを指定する。バイナリレベルの互換性のため、バージョンは**完全一致のみ**有効。

```yaml
shell_dependency:
  name: xilinx/base-overlay        # namespace/design (DesignName 形式)
  version: "=1.2.3"               # EXACT match only — 範囲指定は無効
  sha256: aabbccdd...             # Required: シェルビットストリームの 64-hex SHA-256
```

#### `version`

`=X.Y.Z` 形式のみ受け付ける。ソフトウェア依存の `dependencies` フィールドとは異なり、範囲指定（`>=`、`^`、`~`）は**禁止**。

**理由**: Partial Module は、コンパイル時に参照した Static Shell と完全に同一のビットストリームに対してのみバイナリ互換性が保証される（PBlock ルーティング・クロック分岐・デカップリングロジックは固定）。

#### `sha256`

**必須**（省略時はスキーマバリデーションで 400 `SCHEMA_VALIDATION_FAILED`）。値の定義（ADR-009）:

> **参照する Shell design の、この partial と同一 platform（`board_id/runtime`）における配布 bitstream アーティファクトのバイト列の SHA-256**（= 当該アーティファクトの `ArtifactRef.sha256` と同一系の値）。

- 意味論は **「特定ビルドへの pin」** であり、実装互換性の証明ではない。同一の static 実装から再生成された別バイト列（タイムスタンプ差等）は非互換と判定される — false-incompatible（安全側）を許容する。
- publish 時および shell 解決時に、解決された shell platform の bitstream アーティファクトの `sha256` と**完全一致**しなければ失敗する（422 `DIGEST_MISMATCH`）。
- **検証不能な pin も失敗する**: 解決された shell platform に既知拡張子の bitstream アーティファクトが見つからない場合、照合スキップではなく 422 `DIGEST_MISMATCH` でリジェクトする（安全フロアに黙認の穴を作らない。ADR-009 追補）。「既知拡張子」は当該 runtime の allowlist で判定する（ADR-011 と同一セマンティクス）。

#### 制約

- `bitstream_type: partial` の場合は必須（省略時、publish は 422 `SHELL_DEPENDENCY_REQUIRED` でリジェクト）
- `bitstream_type: shell` または `bitstream_type` 省略の場合は指定禁止（指定時、422 `INVALID_BITSTREAM_TYPE_FOR_FIELD` でリジェクト）
- 指定した Shell デザインは publish 時点でレジストリに存在しなければならない（422 `SHELL_NOT_FOUND`）
- Shell デザインの `bitstream_type` は `"shell"` でなければならない（422 `INVALID_SHELL_BITSTREAM_TYPE`）
- Shell と Partial の `device_family`（Board DB から導出）は一致しなければならない（422 `DEVICE_MISMATCH`）

---

### 2.7 `status` (`bitstream_type: shell` のみ)

Shell ライフサイクルステータス。Shell ネームスペースオーナーが設定する。省略時は `null`（アクティブ）。

```yaml
status: deprecated             # "deprecated" | "yanked" | 適用外
```

| 値 | 意味 | `fabricgate pull` 時の挙動 |
|-----|------|-------------------|
| 省略 / null | アクティブ | 経路なし |
| `deprecated` | 非推奨。代替シェルへの移行を推奨 | `⚠ Warning: shell dependency is deprecated` 表示。pull は成功 |
| `yanked` | 配布停止。新規 RM の push 不可 | 既存 pull: `⚠ yanked` 警告付きで成功。新規登録: `SHELL_YANKED` エラー |

**制約:**
- `status` は `bitstream_type: shell` の Manifest にのみ適用する。それ以外のデザインに設定しても無視される
- Shell の delete は禁止。yank を使用する（left-pad 問題回避 + 永続性保証）

---

### 2.8 `tool_requirements` (optional)

ビットストリーム生成に使用したツールチェーンを記述する情報メタデータ。ライセンス遵守はユーザーの責任。

```yaml
tool_requirements:
  - tool: vivado                   # 必須: ツール識別子（小文字英数字とハイフン）
    min_version: "2024.1"         # Optional: 最低バージョン
    edition: standard             # Optional: "standard" | "enterprise" | "pro" | "lite"
    required: true                # Optional: デフォルト true。false = 代替ツールあり
    note: "DFX feature required"  # Optional: 補足説明（256文字以内）
  - tool: f4pga
    required: false
    note: "open source alternative (PR support in progress)"
```

`bitstream_type: partial` の場合、少なくとも 1 件の `tool_requirements` エントリを推奨する（PR の再生成には同一ツール・バージョンが必要なため）。

#### 対応ツール識別子（参考）

| 識別子 | ツール | 備考 |
|--------|--------|------|
| `vivado` | AMD Xilinx Vivado | Standard/Enterprise。PR は Standard で利用可 |
| `vitis` | AMD Xilinx Vitis / Vitis HLS | HLS IP 生成用 |
| `quartus` | Intel Quartus Prime | PR（Partial Reconfiguration）は Pro Edition のみ |
| `lattice-diamond` | Lattice Diamond | ECP5 等 |
| `radiant` | Lattice Radiant | iCE40/ECP5 UltraPlus |
| `libero` | Microchip Libero | PolarFire |
| `f4pga` | F4PGA (OSS) | Xilinx/Lattice。PR サポートは開発中 |
| `icestorm` | Project IceStorm (OSS) | iCE40 |
| `trellis` | Project Trellis (OSS) | ECP5 |
| `gowin-eda` | GOWIN EDA | GW1N / GW2A 等 |

**ライセンス注記**: FabricGate はビットストリームのみを配布する。ツールチェーンのライセンス遵守はデザイン作成者の責任である。

---

### 2.9 bitstream コンテナ形式 — 拡張子を正とする（ADR-011）

bitstream のコンテナ形式に**型次元（enum フィールド）は存在しない**。`artifacts.bitstream.file`（`ArtifactRef.file`）の**ファイル拡張子を形式の正**とする（ADR-011）。

- FabricGate は形式変換をしない（Non-Goal）。manifest は具体ファイルを列挙し、pull はそのまま配布する。形式の整合責任は publisher（正しい形式でビルドする）と runtime（期待形式を知っている）にある。
- publish 時バリデーションは、runtime ごとの**既知拡張子 allowlist** を検査し、allowlist 外の拡張子は **WARNING のみ**とする（**エラーにしない・リジェクトしない**）。
- allowlist はサーバ側の**運用値**であり公開契約ではない。新形式（`.pdi` / `.rbf` 等）対応は allowlist と本ドキュメントの更新のみで済む（契約変更なし）。

#### runtime 別既知拡張子 allowlist（運用値）

| runtime | 既知拡張子 |
|---------|-----------|
| `pynq` | `.bit` |
| `linux-fpgamgr` | `.bit`, `.bin` |
| `nanopynq` | `.bin`, `.fs` |
| `programmer` | `.bit`, `.bin`, `.fs`, `.rbf` |

実装: `fabricgate.models.platform_manifest.KNOWN_BITSTREAM_EXTENSIONS`

> **注**: ADR-011 の allowlist 例では `nanopynq` → `.bit` としているが、本スキーマ §5.2 の通り nanopynq の形式は iCE40 の raw bitstream `.bin` と Gowin（Tang Nano）の `.fs` であり `.bit` ではない。運用値の allowlist は §5.2 に従い `.bin` と `.fs` とし、`.bit` のアップロードには ADR-011 の warning を出す（warning のみ・リジェクトしない）。

#### デバイスファミリ × runtime × 期待形式マトリクス（知識。契約ではない）

| デバイスファミリ | runtime | 期待形式 | 備考 |
|------------------|---------|----------|------|
| Zynq-7000 / Zynq UltraScale+ | `pynq` | `.bit` | PYNQ Overlay は `.bit` + `.hwh` |
| Zynq-7000 | `linux-fpgamgr` | `.bin` | fpga_manager は Bootgen 変換した `.bin` が典型 |
| Zynq UltraScale+ | `linux-fpgamgr` | `.bit` / `.bin` | カーネル・ボード構成に依存 |
| iCE40（pico-ice 等） | `nanopynq` | `.bin` | raw bitstream（§5.2） |
| Gowin（Tang Nano 等） | `nanopynq` | `.fs` | openFPGALoader 等で書き込む（§5.2） |
| Xilinx（7 シリーズ、Linux を使わない Zynq 等） | `programmer` | `.bit` / `.bin` | Vivado Hardware Manager / openFPGALoader 等で書き込む |
| iCE40 / ECP5 | `programmer` | `.bin`（ECP5 は `.bit` も） | iceprog / openFPGALoader 等 |
| Gowin（GW1N / GW1NSR 等） | `programmer` | `.fs` | Gowin Programmer / openFPGALoader 等 |
| Intel | `programmer` | `.rbf` | Quartus Programmer / openFPGALoader 等 |
| Versal | —（将来） | `.pdi` | 対応時に allowlist 更新（契約変更なし） |
| Alveo（XRT） | —（対象外） | `.xclbin` | ADR-010 により対象外 |

### 2.10 `device_family` (optional)

デバイスファミリの名前（`xczu7ev`、`xc7z020`、`gw1n-9c`、`ice40up5k` など。決め方は board-db-schema.md §3.2）。情報用で、省略してよい。

- 形式は board ID と同じ `^[a-z0-9]([a-z0-9-]*[a-z0-9])?$`（小文字英数字とハイフン。先頭と末尾はハイフン不可）。`fabricgate push` が `custom-*` の昇格先にする `generic-{device_family}` を board ID にするため。合わない manifest はスキーマ違反で、`push` と `build` は exit 3 で断る。`pull` と `verify` はこの値を使わないので形式を確かめない（形式を確かめる前に publish された版も取得・検証できる）。
- Board DB のどのボードの `device_family` にも無い値は受け付ける。Board DB に無いデバイスの `custom-*` ボードがあるため。綴りの誤りかもしれないので、`fabricgate push` は警告を出してそのまま送る。Board DB（`custom.yaml` を含む）が読めないときは、その旨を警告して確かめない（board-db-schema.md §2）。

---

For PYNQ Overlay-based designs on Zynq / Zynq UltraScale+.

### 3.1 Schema

```yaml
schema: fabricgate-platform/v1
runtime: pynq
board: <board_id>               # Board DB canonical (e.g., "zcu104", "generic-xczu7ev")
device_family: <string>         # Derived from Board DB (e.g., "xczu7ev")
design_ref: <namespace>/<design>:<version>

artifacts:
  bitstream:
    file: <filename>.bit
    sha256: <64-hex>
  hwh:                           # Required for PYNQ
    file: <filename>.hwh
    sha256: <64-hex>
  dtbo:                          # Optional: device tree overlay
    file: <filename>.dtbo
    sha256: <64-hex>

# Optional
pynq_version: <version-range>   # PYNQ version range, informational (e.g., ">=3.0.1,<4"). Write an upper bound: PYNQ does not keep compatibility across majors (v4 moved to Python 3.12, removed pynq.lib.*, moved pynq.metadata). Not interpreted by the registry or the SDK
design_portability: <string>    # "axi-only" | "board-specific" | "io-constrained" (fabricgate build auto-detected)
status: deprecated | yanked     # Shell lifecycle. Shell manifests only (bitstream_type: shell)

# PR support (optional)
bitstream_type: <shell|partial>  # Omit for standalone
shell_dependency: { ... }       # Required when bitstream_type: partial
tool_requirements: [ ... ]      # Recommended when bitstream_type: partial

interfaces: [ ... ]              # Optional
```

### 3.2 Required Artifacts

| Artifact | Required | Purpose |
|----------|----------|---------|
| `bitstream` | Yes | FPGA configuration binary |
| `hwh` | Yes | Vivado hardware handoff — PYNQ uses this for IP discovery |
| `dtbo` | No | Device tree overlay for Linux driver binding |

### 3.3 Usage Pattern

```python
from fabricgate import pull
from pynq import Overlay

path = pull("xilinx/axi-dma-demo:1.2.0", platform="zcu104/pynq")
ol = Overlay(f"{path}/design.bit")
ol.download()
# IP is auto-discovered from .hwh
print(ol.ip_dict)
```

### 3.4 Example

```yaml
schema: fabricgate-platform/v1
runtime: pynq
board: zcu104
device_family: xczu7ev
design_ref: fabricgate/blink:1.0.0

artifacts:
  bitstream:
    file: blink.bit
    sha256: aabbccddaabbccddaabbccddaabbccddaabbccddaabbccddaabbccddaabbccdd
  hwh:
    file: blink.hwh
    sha256: "1122334411223344112233441122334411223344112233441122334411223344"

pynq_version: ">=3.0.1,<4"

tool_requirements:
  - tool: vivado
    min_version: "2023.2"
    edition: standard

interfaces:
  - name: axi_gpio_0
    type: axi-lite
    base: "0x41200000"
    description: "LED GPIO controller"
```

### 3.5 Example (Partial Module)

```yaml
schema: fabricgate-platform/v1
runtime: pynq
board: zcu104
device_family: xczu7ev
design_ref: community/fft-accel:1.0.0

artifacts:
  bitstream:
    file: fft_accel.partial.bit
    sha256: 99aabb00112233445566778899aabb00112233445566778899aabb0011223344
  hwh:
    file: fft_accel.hwh
    sha256: aabb1122aabb1122aabb1122aabb1122aabb1122aabb1122aabb1122aabb1122

bitstream_type: partial
shell_dependency:
  name: community/zcu104-shell
  version: "=1.2.0"
  sha256: deadbeefdeadbeefdeadbeefdeadbeefdeadbeefdeadbeefdeadbeefdeadbeef

tool_requirements:
  - tool: vivado
    min_version: "2024.1"
    edition: standard
    note: "DFX flow (Partial Reconfiguration)"

pynq_version: ">=3.0.1,<4"

interfaces:
  - name: fft_ip_0
    type: axi-lite
    base: "0x43C00000"
    description: "FFT accelerator control registers"
```

For Linux FPGA Manager / FPGA Region based designs. Typically used for production/operational deployment on Zynq.

### 4.1 Schema

```yaml
schema: fabricgate-platform/v1
runtime: linux-fpgamgr
board: <board_id>               # Board DB canonical (e.g., "zcu104")
device_family: <string>         # Derived from Board DB (e.g., "xczu7ev")
design_ref: <namespace>/<design>:<version>

artifacts:
  bitstream:
    file: <filename>.bit
    sha256: <64-hex>
  dtbo:                          # Recommended for driver binding
    file: <filename>.dtbo
    sha256: <64-hex>
  modules:                       # Optional: kernel modules
    - file: <filename>.ko
      sha256: <64-hex>
      module_name: <string>      # modprobe name

# Optional
kernel_version: <version-spec>   # e.g., ">=5.15"
design_portability: <string>    # "axi-only" | "board-specific" | "io-constrained" (fabricgate build auto-detected)
status: deprecated | yanked     # Shell lifecycle. Shell manifests only (bitstream_type: shell)

# PR support (optional)
bitstream_type: <shell|partial>  # Omit for standalone
shell_dependency: { ... }       # Required when bitstream_type: partial
tool_requirements: [ ... ]      # Recommended when bitstream_type: partial

# Optional: post-load actions
post_load:
  services: [<string>, ...]      # systemd service names to start after FPGA load
  health_check:                  # Optional: verify design is operational
    type: <register-read|service-status>
    params: { ... }

interfaces: [ ... ]
```

### 4.2 Required Artifacts

| Artifact | Required | Purpose |
|----------|----------|---------|
| `bitstream` | Yes | FPGA configuration binary |
| `dtbo` | Recommended | Device tree overlay for bridge/driver setup |
| `modules[]` | No | Kernel modules (.ko) to load after FPGA programming |

### 4.3 Post-Load Actions

For operational use, the manifest can declare what happens after FPGA programming:

- `services`: systemd service units to (re)start
- `health_check`: verify the design is alive
  - `register-read`: Read a status register via `/dev/mem` or UIO
  - `service-status`: Check a systemd service reached `active` state

### 4.4 Usage Pattern

```bash
# Pull
fabricgate pull xilinx/axi-dma-demo:1.2.0 --platform zcu104/linux-fpgamgr

# Apply (manual)
sudo fpgautil -b design.bit -o design.dtbo
sudo modprobe gesture
sudo systemctl start gesture-daemon

# Or via Board Manager Daemon (Phase 2: web-framework)
board-mgr apply fabricgate/blink:1.0.0
```

### 4.5 Example

```yaml
schema: fabricgate-platform/v1
runtime: linux-fpgamgr
board: zcu104
device_family: xczu7ev
design_ref: fabricgate/blink:1.0.0

artifacts:
  bitstream:
    file: blink.bit
    sha256: eeff0011eeff0011eeff0011eeff0011eeff0011eeff0011eeff0011eeff0011
  dtbo:
    file: blink.dtbo
    sha256: "5566778855667788556677885566778855667788556677885566778855667788"

kernel_version: ">=5.15"

tool_requirements:
  - tool: vivado
    min_version: "2023.2"
    edition: standard

post_load:
  health_check:
    type: register-read
    params:
      address: "0x41200000"
      expected: "0x00000001"

interfaces:
  - name: axi_gpio_0
    type: axi-lite
    base: "0x41200000"
    description: "LED GPIO controller"
```


### 4.6 Example (Partial Module)

```yaml
schema: fabricgate-platform/v1
runtime: linux-fpgamgr
board: zcu104
device_family: xczu7ev
design_ref: community/fft-accel:1.0.0

artifacts:
  bitstream:
    file: fft_accel.partial.bit
    sha256: 99aabb00112233445566778899aabb00112233445566778899aabb0011223344
  dtbo:
    file: fft_accel.dtbo
    sha256: aabb1122aabb1122aabb1122aabb1122aabb1122aabb1122aabb1122aabb1122

bitstream_type: partial
shell_dependency:
  name: community/zcu104-shell
  version: "=1.2.0"
  sha256: deadbeefdeadbeefdeadbeefdeadbeefdeadbeefdeadbeefdeadbeefdeadbeef

tool_requirements:
  - tool: vivado
    min_version: "2024.1"
    edition: standard
    note: "DFX flow (Partial Reconfiguration)"

kernel_version: ">=5.15"

interfaces:
  - name: fft_ip_0
    type: axi-lite
    base: "0x43C00000"
    description: "FFT accelerator control registers"
```

---

## 5. Runtime: `nanopynq` (Phase 3 — Forward Reference)

For small FPGA boards (e.g. Tang Nano, pico-ice) that the nanopynq runtime drives from a host PC over USB, or from
an MCU.

> **Note — fabricgate's own convention**: the `nanopynq` artifact set (a bitstream plus the nanopynq design file
> `.npq`) is a convention defined by fabricgate and the nanopynq project. Unlike `pynq` (AMD/Xilinx PYNQ) and
> `linux-fpgamgr` (Linux FPGA Manager), it rests on no vendor or kernel documentation, and no external standard for
> MicroPython-style FPGA runtimes was found as of 2026-06.

### 5.1 Schema

```yaml
schema: fabricgate-platform/v1
runtime: nanopynq
board: <board_id>               # e.g. "tangnano9k", "pico-ice"
device_family: <string>         # Optional; derived from Board DB when the board is listed
design_ref: <namespace>/<design>:<version>

artifacts:
  bitstream:
    file: <filename>.<fs|bin>
    sha256: <64-hex>
  metadata:                     # nanopynq design file (.npq)
    file: <filename>.npq
    sha256: <64-hex>

# Optional: WebAssembly build of the design for a simulator in the browser (§5.2)
simulation:                     # top level, beside artifacts
  file: <filename>.wasm
  sha256: <64-hex>

# Optional: Jupyter notebook published with the design for trying it in the browser (§5.2)
notebook:                       # top level, beside artifacts
  file: <filename>.ipynb
  sha256: <64-hex>

# Optional: Declarative UI definition (fabricgate-ui/v1) for browser/Jupyter panels (§5.2)
ui:                             # top level, beside artifacts
  file: <filename>.fgui.json
  sha256: <64-hex>

# Optional (common fields)
design_portability: <string>
interfaces: [ ... ]
```

### 5.2 Required Artifacts

| Artifact | Required | Purpose |
|----------|----------|---------|
| `bitstream` | Yes | FPGA configuration binary: Gowin `.fs` (Tang Nano) or raw `.bin` (iCE40). Not `.bit` |
| `metadata` | Yes | nanopynq design file (`.npq`, JSON): IP and register definitions, host link settings, design ID |

- The `.npq` plays the role of `.hwh` for `pynq`: its format is defined by nanopynq (its `format` field, e.g.
  `nanopynq-design/1`, names the revision), and FabricGate does not interpret it. A `metadata` file name that does
  not end in `.npq` gets a warning, not an error.
- `fabricgate push` checks only that the `.npq` belongs to this manifest and bitstream: it is a UTF-8 JSON object
  (a leading BOM is allowed) of at most 1 MiB, `format` is a string starting with `nanopynq-design/`, `board`
  equals the manifest `board`, and `bitstream.file` / `bitstream.sha256` equal the manifest's
  `artifacts.bitstream`. Other fields (`link`, `design_id`, `ips`, ...) are not checked. The `.npq` cannot be
  published by URL (`--artifact-url`).
- No `.dtbo` and no kernel modules.
- Until 0.6.0 the manifest itself carried `ips`, `transport`, `mtu` and `mcu`. These are removed; a manifest that
  still has them and no `artifacts.metadata` is rejected with a message naming the migration.
- `simulation` (optional) is a WebAssembly build of the design that a simulator in the browser loads. It is a
  top-level file reference (§8): it sits beside `artifacts`, not inside it, so clients that predate it ignore it.
  - FabricGate does not interpret the module. The functions it exports are agreed between the module and the
    simulator that loads it.
  - Its file name ends in `.wasm` (case-insensitive), and no other file of the platform (`artifacts.bitstream`,
    `artifacts.metadata`, `attestation.bundle`, `notebook`, `ui`) may end in `.wasm`: a simulator finds the module by that
    extension in the version's file list.
  - Only `nanopynq` defines `simulation`. `fabricgate push` rejects it in a manifest of another runtime.
  - Push uploads it and pull downloads it as it does an artifact. After publishing a manifest with `simulation`,
    push reads the version back and fails when the registry did not store the file (cli-specification.md §3.2).
- `notebook` (optional) is a Jupyter notebook (`.ipynb`) published with the design for trying it in the browser. It
  is a top-level file reference (§8): it sits beside `artifacts`, not inside it, so clients that predate it ignore it.
  - FabricGate does not interpret the notebook at publish time (no size cap at publish time either; a browser loader
    may apply its own limits).
  - Its file name ends in `.ipynb` (case-insensitive), and no other file of the platform (`artifacts.bitstream`,
    `artifacts.metadata`, `attestation.bundle`, `simulation`, `ui`) may end in `.ipynb`: a client finds the notebook by that
    extension in the version's file list.
  - Only `nanopynq` defines `notebook`. `fabricgate push` rejects it in a manifest of another runtime.
  - Push uploads it and pull downloads it as it does an artifact. After publishing a manifest with `notebook`,
    push reads the version back and fails when the registry did not store the file (cli-specification.md §3.2).
- `ui` (optional) is a declarative UI definition (`fabricgate-ui/v1`, `.fgui.json`; see `declarative-ui-schema.md`)
  published with the design for browser and Jupyter control panels. It is a top-level file reference (§8): it sits
  beside `artifacts`, not inside it, so clients that predate it ignore it.
  - The registry server does not interpret the file at publish time; `fabricgate build --ui` validates the file locally
    against `fabricgate-ui/v1` (including the 256 KiB size limit).
  - Its file name ends in `.fgui.json` (lowercase), and no other file of the platform (`artifacts.bitstream`,
    `artifacts.metadata`, `attestation.bundle`, `simulation`, `notebook`) may end in `.fgui.json` (case-insensitive):
    a client finds the UI definition by that extension in the version's file list.
  - Only `nanopynq` defines `ui`. `fabricgate push` rejects it in a manifest of another runtime.
  - Push uploads it and pull downloads it as it does an artifact. After publishing a manifest with `ui`,
    push reads the version back and fails when the registry did not store the file (cli-specification.md §3.2).

### 5.3 Example

```yaml
schema: fabricgate-platform/v1
runtime: nanopynq
board: tangnano9k
design_ref: fabricgate/base:1.0.0

artifacts:
  bitstream:
    file: base.fs
    sha256: "0e15164811e398367ddab57c192050994d22d441b66fed5982290182d8e61ef8"
  metadata:
    file: base.npq
    sha256: "2233445522334455223344552233445522334455223344552233445522334455"
```

### 5.4 Usage Pattern

```bash
fabricgate pull fabricgate/base:1.0.0 --platform tangnano9k/nanopynq --output base
openFPGALoader -b tangnano9k base/base.fs    # then a nanopynq client reads base/base.npq
```

---

## 6. Runtime: `programmer`

For bitstreams that a host-side programming tool writes to the FPGA directly (openFPGALoader, Gowin Programmer,
Vivado Hardware Manager, iceprog, ...), not software on the target. This covers FPGAs without a processor running
Linux (e.g. Tang Nano 4K) and SoC FPGAs programmed from a host without Linux.

### 6.1 Schema

```yaml
schema: fabricgate-platform/v1
runtime: programmer
board: <board_id>
device_family: <string>         # Optional
design_ref: <namespace>/<design>:<version>

artifacts:
  bitstream:
    file: <filename>.<bit|bin|fs|rbf>
    sha256: <64-hex>

# Optional (common fields)
bitstream_type: <shell|partial>
tool_requirements: [ ... ]       # The toolchain that generated the bitstream (§2.8), not the programming tool
interfaces: [ ... ]
```

### 6.2 Required Artifacts

| Artifact | Required | Purpose |
|----------|----------|---------|
| `bitstream` | Yes | FPGA configuration binary |

No other artifact is accepted.

### 6.3 Scope

- **The design must work from the bitstream alone.** Designs that also need processor software (a Zynq FSBL or
  ELF, the Cortex-M3 firmware of a GW1NSR, ...) are out of scope for now. If they are supported later, it will be
  as optional artifacts, which does not break existing manifests.
- **The manifest does not say how to program the device.** The programming tool, the cable and whether to write
  SRAM or flash are chosen by the user at programming time; fabricgate does not program devices
  (`fabricgate pull` stops at the file system).
- When Linux on the target loads the bitstream through FPGA Manager, use `linux-fpgamgr` (§4) instead.

### 6.4 Usage Pattern

```bash
# Pull
fabricgate pull fabricgate/blink:1.0.0 --platform tang-nano-4k/programmer --output blink

# Program (manual; any tool that reads the format)
openFPGALoader -b tangnano4k blink/blink.fs       # SRAM (volatile)
openFPGALoader -b tangnano4k -f blink/blink.fs    # flash
```

### 6.5 Example

```yaml
schema: fabricgate-platform/v1
runtime: programmer
board: tang-nano-4k
design_ref: fabricgate/blink:1.0.0

artifacts:
  bitstream:
    file: blink.fs
    sha256: "3344556633445566334455663344556633445566334455663344556633445566"

tool_requirements:
  - tool: gowin-eda
```

---

## 7. Validation Rules (Common)

| Rule | Severity |
|------|----------|
| `schema`, if present, must be `fabricgate-platform/v1` (omitted → `fabricgate-platform/v1`) | Error |
| `runtime` must be a known runtime identifier | Error (strict) / Warning (permissive) |
| `board` must be non-empty, match Board DB canonical ID format (`^[a-z0-9]([a-z0-9-]*[a-z0-9])?$`) | Error |
| `device_family`, if present, must match the same format as `board` (§2.10; not checked by `pull` / `verify`) | Error |
| `device_family` is not the `device_family` of any board in the Board DB (§2.10, `fabricgate push`) | Warning |
| `design_ref` must match `namespace/design:version` format | Error |
| `artifacts.bitstream` must be present | Error |
| `artifacts.bitstream.sha256` must be valid 64-hex | Error |
| `bitstream_type` must be `"shell"` or `"partial"` if present | Error |
| `bitstream_type: partial` requires `shell_dependency` | Error |
| `bitstream_type: shell` or absent forbids `shell_dependency` | Error |
| `shell_dependency.version` must match `=X.Y.Z` (exact match only) | Error |
| Shell design referenced by `shell_dependency.name` must exist in registry (publish-time) | Error |
| Shell design must have `bitstream_type: shell` | Error |
| `device_family` of partial must match `device_family` of shell (resolved via Board DB) | Error |
| All platforms in a Design Index must share the same `bitstream_type` | Error (publish-time) |
| `tool_requirements[].tool` must match `^[a-z][a-z0-9-]*$` | Error |
| Free text and file names must not contain control characters (Unicode `Cc`), invisible or bidirectional format characters (`Cf`, except U+200C and U+200D), lone surrogates (`Cs`), U+2028 or U+2029. `interfaces[].description` and `tool_requirements[].note` may contain line feeds and tabs; `attestation.transparency_log_url` may not contain U+200C or U+200D | Error (not checked for a published manifest) |
| All artifact files must exist in the manifest directory | Error (local validation) |
| `interfaces` entries should have unique `name` | Warning |
| `artifacts.bitstream.file` の拡張子が runtime の既知拡張子 allowlist 外（§2.9, ADR-011） | Warning |
| `attestation.bundle` present → `attestation.transparency_log_url` must be non-empty | Error |
| `simulation` is set for a runtime other than `nanopynq` (§5.2) | Error (a published manifest is read without it) |
| `simulation.file` does not end in `.wasm`, or another file of a `nanopynq` platform (`artifacts.*`, `attestation.bundle`, `notebook`, `ui`) does (§5.2) | Error (not checked for a published manifest) |
| `notebook` is set for a runtime other than `nanopynq` (§5.2) | Error (a published manifest is read without it) |
| `notebook.file` does not end in `.ipynb`, or another file of a `nanopynq` platform (`artifacts.*`, `attestation.bundle`, `simulation`, `ui`) does (§5.2) | Error (not checked for a published manifest) |
| `ui` is set for a runtime other than `nanopynq` (§5.2) | Error (a published manifest is read without it) |
| `ui.file` does not end in `.fgui.json` (lowercase), or another file of a `nanopynq` platform (`artifacts.*`, `attestation.bundle`, `simulation`, `notebook`) ends in `.fgui.json` (case-insensitive) (§5.2) | Error (not checked for a published manifest) |

## 7.5 `attestation` (optional)

アーティファクトのサプライチェーン完全性を証明する Sigstore / cosign 署名バンドルフィールド。
publish 時はオプション。`fabricgate pull --verify-attestation` 指定時に CLI が検証する。

bundle は **この manifest.yaml 自体への署名** である。manifest は全アーティファクトを sha256 で固定しているので、
1 つの署名でプラットフォームの全アーティファクトを保証できる。作成例:

```bash
cosign sign-blob manifest.yaml --bundle cosign.bundle --yes
```

署名した後に manifest.yaml を変更してはならない（変更したら署名し直す）。`fabricgate push` は bundle ファイルを
publish の専用パート `platform:{board_id}/{runtime}:attestation:{bundle}` でインラインに送る（bundle は署名対象の
manifest に sha256 を書けないため、直接アップロードは使わない）。レジストリは `artifacts/{bundle}` で配信する。

```yaml
attestation:
  bundle: "cosign.bundle"       # アーティファクトと同ディレクトリに配置
  transparency_log_url: "https://rekor.sigstore.dev"
```

| フィールド | 型 | 説明 |
|---|---|---|
| `bundle` | string | manifest.yaml に対する Cosign バンドルのファイル名（アーティファクトと同ディレクトリ、単一のファイル名） |
| `transparency_log_url` | string | Rekor 互換 transparency log の URL |

> **注意:** FabricGate はバンドルファイルの内容をバリデーションしない。CLI の `--verify-attestation` フラグが cosign CLI を呼び出し、manifest.yaml に対して検証する。サーバーはバンドルファイルを他のアーティファクトと同様に保存し、`artifacts/{bundle}` で配信する（`client-behavior.md` §10.2）。

## 8. Extensibility

New runtimes are added by:

1. Choosing a `runtime` identifier (e.g., `my-custom-runtime`)
2. Defining the runtime-specific fields (artifacts, config)
3. Implementing a CLI plugin or runtime adapter that understands the schema
4. Registering the runtime with FabricGate (optional — permissive mode allows unknown runtimes)

The common envelope (`schema`, `runtime`, `device`, `design_ref`, `artifacts.bitstream`) is stable. Runtime-specific fields can evolve independently.

### 8.1 Top-level file references

A file that goes with a design but is not one of a runtime's artifacts is added as a top-level field of the
manifest, one `ArtifactRef` (`file`, `sha256`) per field, beside `artifacts`. So far these are `simulation`,
`notebook`, and `ui` (`nanopynq`, §5.2).

- Each runtime's `artifacts` rejects unknown keys, so a new entry there would make older clients reject every
  manifest that uses it. The top level ignores unknown fields: an older client reads such a manifest, and pulls and
  verifies the version without the file.
- Push, pull and verify treat a top-level reference as they do an artifact: the file is uploaded and downloaded,
  its digest is checked, and its name follows the same rules (client-behavior.md §10.3).
- A field is defined only for the runtimes that list it. Push rejects it for any other runtime; a published
  manifest of another runtime is read without it.
- `schema` stays `fabricgate-platform/v1`.
