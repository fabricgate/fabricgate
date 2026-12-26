# CLI Specification

Version: 1.1.0-draft
Date: 2026-04-13
Parent: [README.md](./README.md)

---

## 1. Overview

`fabricgate` is the FabricGate command-line tool. It provides a unified interface for pulling, pushing, searching, and verifying FPGA designs across all platforms. The short alias `fgate` is installed as an equivalent entry point.

> **Note — why not `fg`?** `fg` is a POSIX shell builtin (job-control "foreground") present in every interactive bash/zsh session, and shell builtins shadow `PATH` executables. A command named `fg` would therefore be intercepted by the shell and never reach the installed binary. The canonical command is `fabricgate`; `fgate` is provided as a short, non-conflicting alias.

**Installation:**
```bash
pip install fabricgate
```

**Design Principle:** Same command, same UX, any platform. The `--platform` flag is the only differentiator.

## 2. Global Options

```
fabricgate [--registry <url>] [--platform <board_id/runtime>] [--cache-dir <path>] [--verbose] <command>
```

| Option | Env Var | Default | Description |
|--------|---------|---------|-------------|
| `--registry` | `FG_REGISTRY` | `https://registry.fabricgate.dev/api/v1` | Registry API base URL, including the `/api/v1` prefix (a host alone such as `https://registry.example` is not enough) |
| `--platform` | `FG_PLATFORM` | (none) | Default platform for pull (format: `board_id/runtime`) |
| `--cache-dir` | `FG_CACHE_DIR` | `~/.fabricgate/cache` | Local cache directory |
| `--verbose` | — | false | Verbose output |
| `--json` | — | false | JSON output (machine-readable) |

## 2.1 Exit Code Conventions

Exit codes are a machine-readable contract for scripting (`$?`). They follow a
**semantic standard** shared by every command (see ADR-008).
A given kind of failure produces the same code in every subcommand.

| Code | Meaning | Examples |
|------|---------|----------|
| 0 | Success | — |
| 1 | Not found / generic | named resource absent (design / version / namespace / key); unclassified error |
| 2 | Permission | not authenticated (run `fabricgate login`), 401/403, scope not allowed |
| 3 | Invalid / conflict | digest mismatch, attestation failure, insecure webhook URL, invalid Board DB, rate-limited (429), limit exceeded, version conflict |
| 4 | Infrastructure | network error, server 5xx, local write failure, Board DB I/O failure, cosign not installed |
| 5 | Unresolvable selection | platform not found, dependency unresolvable |
| 6 | Shell not found | partial bitstream shell unresolvable |

The per-command **Exit codes** sections below list the subset each command can
emit (with command-specific phrasing), but the code values always conform to
this table. New commands MUST follow it. Commands without an **Exit codes**
section (e.g. `info` / `search`) emit only the standard codes above.

> **Permission (2) on read commands**: read コマンド（`pull` / `diff` / `info` /
> `stats` / `quota` / `watch` / `license-check`）が叩くレジストリのリードエンドポイントは
> 現状すべて public で 401/403 を返さない。終了コードは全コマンド共通のマッピングを通るため、
> private namespace/design へのアクセス制御が有効化された際は 401/403 が一律 exit 2 にマップされる
> （前方互換契約）。書き込み系（`push` / `yank` / `deprecate` / `token` / `webhook`）は現時点で認可必須のため 2 は到達可能。

## 3. Commands

### 3.1 `fabricgate pull`

Download a design for a specific platform.

```
fabricgate pull <design-ref> [--platform <board_id/runtime>] [--output <dir>] [--verify] [--no-deps] [--deps-only] [--no-cache]
```

**Arguments:**
- `<design-ref>`: `namespace/design:version` (e.g., `fabricgate/blink:1.0.0`)

**Options:**
- `--platform`: Target platform (format: `board_id/runtime`). If omitted, uses `FG_PLATFORM` env var. If neither is set and multiple platforms exist, shows selection prompt. Resolution is two-stage: exact match first; on miss, if `board_id` is a Board DB-registered real board (not `generic-*`), falls back to `generic-{device_family}/{runtime}` (family fallback, see below).
- `--output`: Output directory (default: `./<design>-<version>/`)
- `--verify`: Verify all artifact checksums after download (default: true). `--no-verify` also skips checking each manifest's `design_ref` / `runtime` against the request and the root manifest against the registry's `digest`
- `--verify-attestation`: 各マニフェスト（ルート・依存・shell）の cosign 署名を検証する（cosign CLI が必要）。マニフェストの `attestation.bundle` を取得し、`cosign verify-blob --bundle <bundle> <署名者> -- manifest.yaml` で検証してからアーティファクトをダウンロードする。アーティファクトはマニフェストの sha256 で検証されるため、マニフェストの署名でプラットフォーム全体が保証される。`attestation` を宣言していないマニフェスト、および `design_ref` / `runtime` が要求と一致しないマニフェストは失敗とする。依存と shell は、署名済みマニフェストの宣言とも照合する: shell はルートの `shell_dependency` と名前・バージョンが一致し、固定された sha256 のアーティファクトを持たねばならない。依存は、ルートから宣言をたどって届くマニフェスト(ルートと、受け入れた依存)が宣言し、その制約と platform(省略時はルートの platform)を満たすものだけを受け入れ、同じ design が複数返されたら失敗とし、宣言された必須の依存が欠けていても失敗とする(いずれも exit 3、アーティファクトは 1 つも書かない)。`--deps-only` でもルートマニフェストを取得して署名を検証する(ルートは書き出さない)。下の署名者指定（鍵、または証明書 ID と OIDC issuer の組）が必須。`--no-verify` とは併用できない（exit 3）
- `--attestation-key`: マニフェストの署名に使われた公開鍵（ファイルパスまたは KMS URI）。cosign の `--key` に渡す
- `--certificate-identity` / `--certificate-oidc-issuer`: keyless 署名の署名者 ID と OIDC issuer。2 つとも指定する。`--attestation-key` とは併用できない。これら 3 つを `--verify-attestation` なしで指定すると exit 3
- `--no-deps`: 依存記述を無視してルート Design のみ取得する
- `--deps-only`: 依存 Design のみ取得し、ルートはスキップする（事前にディレクトリを用意する場合等）
- `--include-optional-deps`: optional 依存も取得する（default: 無効）
- `--no-shell`: `bitstream_type: partial` のデザインにおいて Shell の自動取得をスキップする（Shell が既にローカルにある場合等）
- `--no-cache`: ローカルキャッシュ（§4）を読みも書きもしない。すべてのアーティファクトをダウンロードし、`fabricgate list` の記録も残さない

**キャッシュ:** アーティファクト（ルート・依存・shell）は、マニフェストが固定する sha256 でローカルキャッシュを引く。キャッシュにあり、取り出す前にハッシュを取り直して一致したものだけを使い、ダウンロードは省く。一致しないものは捨ててダウンロードし直す。マニフェストは毎回 registry から取得し、`--verify-attestation` の署名検証もキャッシュの有無にかかわらず毎回行う。ルートのアーティファクトがすべてキャッシュから来た場合、`PullResult.cached` は `true` になり、テキスト出力は `Saved to <dir> (from cache)` になる。blob の読み書きに失敗しても pull は失敗させず、警告を出してダウンロードに戻る。

**Behavior:**

stderr が端末のとき、アーティファクトごとに 1 行の進捗バーを stderr に出す(列はラベル `<ns>/<design>:<version> <ファイル名>`、バー、受信量 / 合計、転送速度。サイズは 1000 単位)。ルート、依存(トポロジカル順)、shell の順に並ぶ。キャッシュから取り出したアーティファクトは、最初から完了したバーになる。サイズが分からない(`Content-Length` が無い)ときは、受信量だけを出す。終わったバーは消さずに残す。stderr が端末でなければバーは出さない。stdout には `Saved to <出力先>` 以降を出す(`--json` では `PullResult` の JSON だけ)。`--output` を省略すると、出力先はカレントディレクトリの `<design>-<version>` になる(以下の例は `/home/user/work` で実行した場合)。

```
$ fabricgate pull fabricgate/blink:1.0.0 --platform zcu104/pynq
fabricgate/blink:1.0.0 blink.bit                   ━━━━━━━━━━━━━━━━━━━━━━━ 262.1/262.1 kB 2.1 MB/s
fabricgate/blink:1.0.0 blink.hwh                   ━━━━━━━━━━━━━━━━━━━━━━━ 12.3/12.3 kB   900.1 kB/s
xilinx/axi-dma:1.5.2 axi-dma.bit                   ━━━━━━━━━━━━━━━━━━━━━━━ 131.1/131.1 kB 1.8 MB/s
xilinx/axi-dma:1.5.2 axi-dma.hwh                   ━━━━━━━━━━━━━━━━━━━━━━━ 8.2/8.2 kB     700.0 kB/s
xilinx/axi-interconnect:2.0.0 axi-interconnect.bit ━━━━━━━━━━━━━━━━━━━━━━━ 65.5/65.5 kB   1.5 MB/s
xilinx/axi-interconnect:2.0.0 axi-interconnect.hwh ━━━━━━━━━━━━━━━━━━━━━━━ 6.1/6.1 kB     600.0 kB/s
Saved to /home/user/work/blink-1.0.0
  blink.bit
  blink.hwh
Dependencies:
  xilinx/axi-dma:1.5.2
  xilinx/axi-interconnect:2.0.0
```

出力先のディレクトリには、アーティファクトのほかに `manifest.yaml` と、依存の `deps/<ns>/<design>/<version>/<board_id>/<runtime>/`(shell があれば `shell/<ns>/<design>/<version>/`)ができる。

**Partial Reconfiguration (PR) デザインの取得:**

`bitstream_type: partial` の Platform Manifest を含むデザインを pull する場合、依存 Static Shell も自動的に取得する(ルートと依存の後)。shell は `shell/<ns>/<design>/<version>/` に、その `manifest.yaml` と一緒に置く。

```
$ fabricgate pull community/fft-accel:1.0.0 --platform zcu104/pynq
community/fft-accel:1.0.0 fft_accel.bit       ━━━━━━━━━━━━━━━━━━━━━━━━━━━━ 524.3/524.3 kB 2.4 MB/s
community/fft-accel:1.0.0 fft_accel.hwh       ━━━━━━━━━━━━━━━━━━━━━━━━━━━━ 14.3/14.3 kB   900.0 kB/s
community/zcu104-shell:1.2.0 zcu104_shell.bit ━━━━━━━━━━━━━━━━━━━━━━━━━━━━ 8.4/8.4 MB     3.2 MB/s
Saved to /home/user/work/fft-accel-1.0.0
  fft_accel.bit
  fft_accel.hwh
Shell: community/zcu104-shell:1.2.0
```

Shell が既にローカルに存在する場合、またはユーザーが手動管理する場合は `--no-shell` を指定する。警告は取得の前に stderr に出す(以下、進捗バーは省略):

```
$ fabricgate pull community/fft-accel:1.0.0 --platform zcu104/pynq --no-shell
⚠  Shell dependency skipped. Ensure shell bitstream is present before loading.
Saved to /home/user/work/fft-accel-1.0.0
  fft_accel.bit
  fft_accel.hwh
```

**Family fallback（実ボード id → generic platform）:**

`--platform` の完全一致が無い場合、`board_id` を Board DB で `device_family` に解決し、
`generic-{device_family}/{runtime}` の entry を再探索する（2 段解決。契約は
`client-behavior.md` §6 が正）。フォールバックで選択した場合は**由来を明示**する:

```
$ fabricgate pull fabricgate/hello:1.0.0 --platform pynq-z2/pynq

Selected: generic-xc7z020/pynq (family fallback from pynq-z2/pynq)
Saved to /home/user/work/hello-1.0.0
  hello.bit
  hello.hwh
```

- 完全一致が存在する場合はフォールバックしない（従来挙動不変）。
- Board DB に無い board_id はフォールバックせず従来どおりエラー（exit code 5）。
- フォールバック先の entry も無ければ従来どおりエラー（exit code 5、利用可能 platform 一覧付き）。

**When platform is ambiguous:**

`--platform`(または `FG_PLATFORM` / config の `platform`)が無く、Design に platform が複数あるときは、何も取得せずに exit 5 で終わる(メッセージは stderr):

```
$ fabricgate pull fabricgate/blink:1.0.0
Multiple platforms available (zcu104/pynq, zcu104/linux-fpgamgr); specify --platform
```

**Deprecated バージョン指定時の警告:**

取得は止めない。警告は取得が終わった後、`Saved to` の前に stderr に 1 行で出す(後継があれば `Use <successor> instead.`、非推奨メッセージがあればその後に続ける)。API の `successor` は同じ design の後継バージョン(`X.Y.Z`)なので、`<successor>` には design 名と後継バージョンから組んだ design-ref(`ns/design:X.Y.Z`)を出し、そのまま次の `pull` に渡せるようにする。`successor` がバージョンの形でなければ、受け取った値をそのまま出す。`--json` では `deprecated_warning` に同じ文字列が入る:

```
$ fabricgate pull community/fft-accel:1.0.0 --platform zcu104/pynq
⚠  community/fft-accel:1.0.0 is deprecated. Use community/fft-accel:2.0.0 instead.
Saved to /home/user/work/fft-accel-1.0.0
  ...
```

**Yanked バージョン指定時の警告:**

yank 済みの版も厳密な ref(`ns/design:X.Y.Z`)なら取得できる。取得は止めず、終了コードも変えない。警告は deprecated の警告と同じタイミングで、その前に stderr に 1 行で出す(理由が無ければ `: <reason>` は付けない)。`--json` では `yanked_warning` に同じ文字列が入る。yank 済みの shell と依存の警告(`Shell ... is yanked` / `Dependency ... is yanked`)はこの後に続く:

```
$ fabricgate pull community/fft-accel:1.0.0 --platform zcu104/pynq
⚠  community/fft-accel:1.0.0 is yanked: Known timing issue
Saved to /home/user/work/fft-accel-1.0.0
  ...
```

**認証と帰属（API-KPI-001）:**

pull は認証不要（public）だが、ログイン済み（保存済み認証情報あり）の場合は
Authorization ヘッダを自動付与し、ダウンロード統計の pull 主体帰属
（オーガニック pull 率 KPI、`docs/notes/kpi-organic-pulls.md`）に利用される。
未ログイン・認証情報ストア読込失敗・トークン無効のいずれでも pull は従来どおり
匿名で成功する（公開契約不変）。SDK の `pull(..., token=...)` で明示指定した場合は
保存済み認証情報を参照しない。

**Exit codes:**
- 0: Success（deprecated 版を pull した場合も 0）
- 1: Design / version not found
- 2: Permission（private/access-controlled な namespace・design への 401 / 403）
- 3: Digest mismatch / attestation failure (integrity failure) / 署名者指定の不足・矛盾
- 4: Network error / ローカル書込失敗 / cosign 未導入 (`--verify-attestation` 時)
- 5: Platform not found / dependency unresolvable (version constraint を満たすバージョンが存在しない)
- 6: Shell not found (`bitstream_type: partial` の shell_dependency が解決不能)

---

### 3.2 `fabricgate push`

Publish a design to the registry.

```
fabricgate push <directory> [--namespace <ns>] [--yes] [--artifact-url <filename>=<url>]...
                            [--add-platform <board_id>/<runtime>]...
```

**Arguments:**
- `<directory>`: Directory containing a Design Index (`fabricgate-index.yaml`) and platform subdirectories.

**Options:**

| Option | Description |
|---|---|
| `--namespace` | ネームスペースを上書きする |
| `--yes` | AXI-only の `custom-*` デザインを `generic-*` プラットフォームに自動昇格する（TTY プロンプトを省略） |
| `--skip-sha-check` | 効果なし。互換のために受け付けるだけで、`--help` には表示しない（下記「プレースホルダー SHA-256」） |
| `--artifact-url <filename>=<url>` | `<filename>` をアップロードせず、既存の公開 `https` URL への参照として公開する（繰り返し可） |
| `--add-platform <board_id>/<runtime>` | 新しいバージョンを公開せず、公開済みのバージョンにこのプラットフォームを足す（繰り返し可。下記「既存バージョンへのプラットフォーム追加」）。形式違反・重複・`--yes` との同時指定は usage error（exit 2） |

**Expected directory structure:**

```
my-design/
  fabricgate-index.yaml           # Design Index
  README.md                       # Optional: displayed on registry web UI
  zcu104/
    pynq/                         # Platform: zcu104/pynq
      manifest.yaml               # Platform Manifest
      design.bit
      design.hwh
    linux-fpgamgr/                # Platform: zcu104/linux-fpgamgr
      manifest.yaml
      design.bit
      design.dtbo
```

**Behavior:**

```
$ fabricgate push ./my-design/

Validating Design Index ...                          ✓
Validating platform zcu104/pynq ...                  ✓
  Checking artifact: design.bit (sha256:aabb...  ✓)
  Checking artifact: design.hwh (sha256:1122...  ✓)
Validating platform zcu104/linux-fpgamgr ...         ✓
  Checking artifact: design.bit (sha256:aabb...  ✓)
  Checking artifact: design.dtbo (sha256:5566... ✓)

Publishing fabricgate/blink:1.0.0 ...
  Uploading zcu104/pynq artifacts ...                ✓
  Uploading zcu104/linux-fpgamgr artifacts ...        ✓

Published: fabricgate/blink:1.0.0 (2 platforms)
```

**Validation before upload:**
- Design Index schema validation
- All Platform Manifests schema validation. A `device_family` that is not the family of any board in the Board DB prints a warning and is pushed as is (platform-manifest-schema.md §2.10)
- Size limits before uploading artifacts: the serialized Design Index (skipped by `--add-platform`, which does not send the index) and each Platform Manifest are at most 16 KiB (`16384` bytes), and `README.md` is at most 1 MB (exit 3; client-behavior.md §3.3)
- All artifact files exist and match declared SHA-256 digests
- Every file push reads from the project (the index, `README.md`, manifests, artifacts, the attestation bundle) is a regular file inside the project directory: a symbolic link, a path that resolves outside the project (through a symlinked directory) or a directory is refused (exit 3)
- `README.md`, when present, has no control characters (line feeds, tabs and CRLF line ends are accepted), no invisible or bidirectional format characters (U+200C and U+200D are accepted) and no U+2028 or U+2029 (exit 3). A single leading UTF-8 BOM (U+FEFF) is not an error: push sends the README without it and does not change the file on disk. A second one, or U+FEFF anywhere else, is refused
- Artifact and attestation bundle names are plain file names, none of them reserved (`manifest.yaml`, `manifest.yml`, `manifest.json`, `deps`, `shell`) and none used twice in one manifest (case-insensitive), so that `pull` can place them side by side (client-behavior.md §10.3)
- Each `platform` appears once in the Design Index: push sends one manifest per platform (`platform:{board_id}/{runtime}:manifest`), so one platform listed with two `shell_dependency` values is refused (exit 3)
- Design Index digests are computed from the Platform Manifests being uploaded and written into the uploaded index (the local file is not changed). A hand-written digest that differs prints a warning; the placeholder that `fabricgate build` writes does not
- `bitstream_type: partial` の場合、`shell_dependency` が指定されていること (`SHELL_DEPENDENCY_REQUIRED`)
- `shell_dependency` の参照先デザイン・バージョンがレジストリに存在すること (`SHELL_NOT_FOUND`)
- Design Index 内の全 Platform Manifest の `bitstream_type` が同一であること (`BITSTREAM_TYPE_CONFLICT`)

**custom-\* + axi-only デザインの汎用化プロンプト:**

`custom-*` ボードかつ `design_portability: axi-only` のプラットフォームが含まれる場合、アップロード前に以下の昇格プロンプトを表示する。

```
$ fabricgate push ./my-design/

Validating Design Index ...                          ✓
Validating platform custom-xczu7ev-ffvc1156/pynq ... ✓

  ℹ Board 'custom-xczu7ev-ffvc1156' is not in the Board DB.
    This design is AXI-only and can run on any xczu7ev board.
    Register as generic-xczu7ev/pynq instead? [y/N]: y

  ✓ Pushed as generic-xczu7ev/pynq

Published: myns/my-design:1.0.0 (1 platform)
```

N を選択した場合:

```
  ✓ Pushed as custom-xczu7ev-ffvc1156/pynq
  💡 You can expand visibility later from your design page.

Published: myns/my-design:1.0.0 (1 platform)
```

**プロンプト動作ルール:**

| 条件 | 動作 |
|---|---|
| TTY あり（対話セッション） | y/N プロンプトを表示（デフォルト N） |
| 非 TTY（CI/パイプライン） | 自動 N（プロンプトなし）、メッセージのみ出力 |
| `fabricgate push --yes` フラグ | 強制 y（AXI-only プラットフォームのみ適用） |
| `fabricgate push --yes` + board-specific デザイン | エラー：`--yes requires axi-only design` |
| `custom-*` の `nanopynq` プラットフォームを含む | 昇格を提案しない（`.npq` がボードの名前を持ち、書き換えないため）。`--yes` はエラー（exit 1）。SDK の `board_override` も exit 3 で断る。昇格先のボードの名前で `.npq` を作り直して push する |
| 複数の `custom-*` プラットフォーム | 全て axi-only かつ同じ device family のときだけ昇格を提案し、まとめて昇格する。`--yes` で family が異なる、または昇格先が他のプラットフォームと同じ ID になる場合はエラー |
| 昇格先の `generic-{device_family}` が board ID として不正（例: board ID `custom-a--b` から取った family が `a-`。manifest の `device_family` は board ID の形でなければ push 自体が exit 3） | 昇格を提案せず、そのまま push する。`--yes` はエラー（exit 1）で、何も送らない。SDK の `board_override` も exit 3 で断る |

`custom-*` でない通常ボード、`design_portability: board-specific`、または `io-constrained` の場合はプロンプト不要。

**nanopynq の `.npq`:** `nanopynq` のプラットフォームでは、`artifacts.metadata` の `.npq` が manifest とビットストリームに対応しているかを、送る前に確かめる（platform-manifest-schema.md §5.2: 1 MiB 以下の UTF-8 の JSON オブジェクトで、`format` が `nanopynq-design/` で始まり、`board` と `bitstream.file` / `bitstream.sha256` が manifest と一致する。先頭の BOM は許す。sha256 はプレースホルダーを置き換えた後の値と比べる）。それ以外の項目は見ない。合わなければ何も送らずに exit 3。`.npq` は `--artifact-url` で公開できない（exit 3）。

**上位のファイルの参照（`simulation`）:** manifest の上位の `simulation`（platform-manifest-schema.md §5.2、§8.1）のファイルは、`artifacts` のファイルと同じに扱う（名前の検査、sha256 の照合、プレースホルダーの置き換え、アップロード）。上位の参照を知らない registry は、そのファイルを黙って捨てて版を公開する。そのため push は、上位の参照を持つ manifest を送ったときだけ、公開の後に版の詳細（`GET .../versions/{version}`）を 1 回読み、そのファイルがプラットフォームの `artifacts` に載っているかを確かめる。

- 載っていなければ exit 4: `Published <ref>, but the registry did not store <file> for <platform>: it does not support top-level file references such as simulation. ...`。版はそのファイル無しで公開済みなので、`fabricgate yank` で取り下げる。
- 版の詳細を読めなければ、`Published <ref>, but could not check that the registry stored its top-level file references: <理由>` で、読めなかった理由の終了コード（ネットワークなら exit 4）にする。版は公開済み。
- 上位の参照を持たない push は、版の詳細を読まない。

**プレースホルダー SHA-256:**

`fabricgate build` が生成するマニフェストのアーティファクト sha256 は `aaaa...aaaa` (64字) のプレースホルダーになっている。`fabricgate push` は、プレースホルダー（1 文字の 64 回繰り返し）の sha256 をアップロードするローカルファイルの SHA-256 に置き換えたマニフェストを送る。Design Index の digest は置き換え後のマニフェストから計算する。ローカルのマニフェストは変更しない。手で書いた sha256 はこれまでどおりローカルファイルと照合し、一致しなければエラーにする。

次の場合は置き換えずにエラーにする（exit 3）:

- `--artifact-url` で指定したファイルの sha256 がプレースホルダー（ローカルで計算できず、サーバで必ず `DIGEST_MISMATCH` になるため。下記の表を参照）
- `attestation` 付き（署名済み）マニフェストの sha256 がプレースホルダー（置き換えると署名対象のバイトが変わるため）。署名する前に sha256 を埋めること

`--skip-sha-check` はプレースホルダーの警告を抑制するオプションだった。警告がなくなったため効果はなく、互換のために受け付けるだけ。

**URL 参照による公開（`--artifact-url`）:**

GitHub Release 等に既に公開されているアーティファクトは、コピーをアップロードせずに URL で参照できる。
レジストリは publish 時に URL を 1 回取得して manifest の `sha256` と照合し、以後の download は
その URL へ 307 リダイレクトする（再ホストしない）。`pull` 側の挙動は変わらない。

```
$ fabricgate push ./my-design/ \
    --artifact-url design.bit=https://github.com/acme/blink/releases/download/v1.0.0/design.bit
```

| ルール | 内容 |
|---|---|
| 値の形式 | `<filename>=<url>`。`<filename>` は manifest の `artifacts[].file`。形式違反・同一 filename の重複は usage error（exit 2） |
| URL | `https` のみ。`http` 等は送信前に拒否する（exit 3）。ホスト allow-list・リダイレクト検査はサーバ側で行い、クライアントは持たない |
| 適用範囲 | 同じ filename を宣言する**すべての** platform に同じ URL を適用する |
| 相互排他 | URL 指定した filename については upload ticket を要求せず `artifact:` パートも送らない（[client-behavior §3.1](./client-behavior.md)）。同一ファイルに inline と URL の両方が届いた場合サーバは `400 INVALID_REQUEST` を返す |
| digest | manifest の `sha256` は URL 指定でも必須。プレースホルダー（`a` × 64）のままの URL 指定はエラー（サーバで必ず `DIGEST_MISMATCH` になるため）。ローカルにファイルがあれば従来どおり digest を照合し、無ければ manifest の値を信頼する |
| 未宣言 filename | どの manifest にも無い filename を指定するとエラー（exit 3） |

**既存バージョンへのプラットフォーム追加（`--add-platform`）:**

公開済みのバージョンに、別のボードやランタイムのビルドを後から足す。index の `name` と `version` が指すバージョンに、指定したプラットフォームを Add Platform（`POST .../versions/{version}/platforms/{board_id}/{runtime}`、[client-behavior §3.1](./client-behavior.md)）で足す。

```
$ fabricgate push ./my-design/ --add-platform tangnano20k/nanopynq

Added to myns/my-design:1.0.0: tangnano20k/nanopynq
```

- プロジェクトの形は通常の push と同じ。指定したプラットフォームは index に載っていなければならない（無ければ exit 3）。指定しないプラットフォームのフォルダは読まないので、手元に無くてもよい。
- 指定したプラットフォームには、通常の push と同じ検査をする（上記「Validation before upload」。`--artifact-url` の未宣言 filename も、指定したプラットフォームの manifest だけで判定する）。アーティファクトはオブジェクトストレージへ直接アップロードし、そのあと 1 プラットフォームにつき 1 リクエストを、指定した順に送る。途中で失敗したら、そこで止めて、足し終えたプラットフォームをメッセージに出す: `Added <platforms> to <ref>, then adding <platform> failed: <理由>`。終了コードは失敗した理由のもの。
- index、`README.md`、index の項目の `speed_grade` は送らない（`README.md` は送らないが、通常の push と同じく検査はする）。index の項目に `speed_grade` があると、registry に届かず黙って消えるので、何も送らずに exit 3 にする（その項目から `speed_grade` を外すか、新しいバージョンを公開する）。
- registry が断ったとき（バージョンが無い、yank 済み、そのプラットフォームがすでにある `PLATFORM_EXISTS`、`bitstream_type` が既存のプラットフォームと違う `BITSTREAM_TYPE_CONFLICT` など）は、そのプラットフォームを足さずに、応答に応じた終了コード（§2.1）で終わる。
- 昇格（`custom-*` → `generic-*`）はしない。`--yes` は使えず（exit 2）、プロンプトも出さない。SDK の `board_override` との同時指定も exit 3。
- 上位の参照（`simulation` など）を持つ manifest を足したときは、通常の push と同じく版の詳細を読んで確かめる。保存されていなければ exit 4 で、文言は `Added platforms to <ref>, but the registry did not store <file> for <platform>: ...`。プラットフォームは取り除けないので、yank ではなく、参照を外した新しいバージョンの公開を案内する。
- `--json` は通常の push と同じ形を出す。`platforms` は足したプラットフォーム、`published_at` はバージョンの公開時刻。

**バージョンの上げ方:**

- 縦（機能・修正、レジスタや IP の変更）は、SemVer を上げて通常の push で新しいバージョンを公開する。
- 横（同じ版を別のボードやランタイムへ移す）は、`--add-platform` で同じバージョンに足す。
- 横の追加では、バージョンの一覧は変わらない。そのため `fabricgate watch`（§3.8b）は、`--platform` なしでは新着として報告しない。`--platform` 付きでそのプラットフォームを見ている場合は、`--since-version` より新しいバージョンにそのプラットフォームが足されたときに、新着として報告する。

---

### 3.2b `fabricgate build`

HWH ファイル（nanopynq では `.npq` ファイル）から Platform Manifest と Design Index を自動生成する。

```
fabricgate build <directory> [--namespace <ns>] [--version <semver>] [--tags <tag,...>]
                     [--hwh <path> | --npq <path> [--simulation <path>] [--notebook <path>] [--ui <path>]] [--output <dir>] [--dry-run]
fabricgate build <directory> --output <dir> --append
                     [--hwh <path> | --npq <path> [--simulation <path>] [--notebook <path>] [--ui <path>]] [--dry-run]
```

**Arguments:**
- `<directory>`: `.xsa` または HWH ファイルを含むディレクトリ。サブディレクトリも再帰検索する。`manifest.yaml` と同じディレクトリにある `.hwh` は、以前の build がコピーしたものとして検索対象から外す。`--hwh` を指定した場合は検索せず、指定したファイルをそのまま使う（`manifest.yaml` の隣にあってもよい）。

**Options:**

| Option | Description |
|---|---|
| `--namespace` | レジストリのネームスペース（省略時はインタラクティブに入力） |
| `--version` | SemVer バージョン（省略時はインタラクティブに入力） |
| `--tags` | カンマ区切りタグ（例: `dma,axi,zynq`） |
| `--hwh <path>` | `.hwh` ファイルを明示指定する（ディレクトリの検索はしない）。複数 HWH ファイルが見つかった場合は必須 |
| `--npq <path>` | nanopynq のプラットフォームを、指定した `.npq` ファイルから作る（HWH は読まず、ディレクトリの検索もしない）。下記「nanopynq（`--npq`）」。`--hwh` と同時には使えない |
| `--simulation <path>` | `--npq` と一緒に使う。デザインのシミュレーション（`.wasm`。`nanopynq build --sim` が作る）をプラットフォームに添える。下記「nanopynq（`--npq`）」。`--npq` なしでは exit 2 |
| `--notebook <path>` | `--npq` と一緒に使う。Jupyter ノートブック（`.ipynb`）をプラットフォームに添える。下記「nanopynq（`--npq`）」。`--npq` なしでは exit 2 |
| `--ui <path>` | `--npq` と一緒に使う。宣言的 UI 定義（`fabricgate-ui/v1`、`.fgui.json`、256 KiB 以下）をローカル検証してプラットフォームに添える。`--npq` なしでは exit 2 |
| `--output <dir>` | 出力先ディレクトリ（デフォルト: カレントディレクトリに `<design_slug>/`） |
| `--dry-run` | ファイルを書き出さずに生成内容をプレビューする |
| `--append` | `--output` にある既存の Design Index にプラットフォームを 1 つ足す。名前とバージョンは index から取る（下記「複数プラットフォームの package（`--append`）」）。`--output` なし、または `--namespace` / `--version` / `--tags` との同時指定は exit 2 |

**複数 HWH ファイルの挙動:**

| 条件 | 動作 |
|---|---|
| HWH が 1 件 | 自動選択 |
| HWH が複数 + TTY あり | 番号選択プロンプト |
| HWH が複数 + 非 TTY | exit 1 + エラーメッセージ（`--hwh` で指定するよう促す） |

**生成フロー:**

1. `.hwh` の XML をパースし、`BOARDPART` 属性と `EXTERNALINTERFACES` を取得
2. `BOARDPART` が Board DB に存在する場合 → そのボードの `board_id` を使用
3. `BOARDPART` が Board DB に存在しない場合:
   - `EXTERNALINTERFACES` が全て AXI の場合 → `generic-{device_family}` を提案
   - board-specific な IP が含まれる場合 → `custom-{device}-{package}` を生成（確認あり）
4. `design_portability` を自動判定（`axi-only` / `board-specific` / `io-constrained`）
   - `axi-only`: 全てのインターフェースが AXI バスのみ
   - `board-specific`: ボード固有 IP（MIPI、HDMI 等）を使用
   - `io-constrained`: AXI バスれだが特定ピンのインターフェース制約あり（`generic-*` 昇格の対象外）
5. AXI マスター/スレーブアドレスマップを `interfaces` として抽出
6. 名前・バージョン・説明などをインタラクティブに入力
   - デザイン名に `/` が無い場合は `--namespace` の値を前に付ける。`--namespace` も無ければ `Namespace` を追加で尋ねる
   - `<namespace>/<design>`（英小文字・数字・ハイフン）でない名前は、エラーを表示して再入力を求める
   - SemVer でないバージョン（`v1.0`、`1.0` など）も、エラーを表示して再入力を求める
   - Runtime は `pynq` と `linux-fpgamgr` から選ぶ。`nanopynq` は HWH からではなく `--npq` で作る（下記）。`programmer` も build では生成しない。HWH を出さないツールチェーン（Gowin など）のデザインが主な対象なので、platform-manifest-schema.md §6 に沿って手で書く
   - `--append` では、名前とバージョンは既存の index から取り、説明とタグは尋ねない。尋ねるのは Runtime だけ（`--npq` では何も尋ねない）
7. 生成した index と manifest を push と同じ検証（`DesignIndex` と Platform Manifest のスキーマ）に通す。通らなければ何も書かずに exit 3 で終わる（例: タグが 10 個を超える、説明が 200 文字を超える）。`--dry-run` でも同じ
8. `fabricgate-index.yaml` と `<board_id>/<runtime>/manifest.yaml` を出力する。`pynq` では manifest が hwh を宣言するので、パースした HWH を manifest と同じディレクトリに `design.hwh` としてコピーする（`linux-fpgamgr` の manifest には hwh が無いのでコピーしない）。manifest は bitstream を `design.bit` として宣言するので、push の前にそのパスへ bitstream を置く。アーティファクトの sha256 はプレースホルダーのままでよい（push が埋める。§3.2）。出力先に `fabricgate-index.yaml` が既にある場合（別のボードで build した後など）は、上書きすると先に書いたプラットフォームが index から消えるので、TTY では上書きするか確認し（既定は No。No なら exit 1）、非 TTY では何も書かずに exit 1 で終わる。`--dry-run` では確認しない
   - `--append` では、既存の index（`fabricgate-index.yaml` か `.yml`。push と同じ順で探す）の `platforms` の末尾に 1 項目（digest はプレースホルダー）を足して、同じファイルに書き戻す。ほかの項目と順序は残すが、YAML のコメントは残らない。index に同じプラットフォームがすでにあれば、何も書かずに exit 1

**nanopynq（`--npq`）:** `.npq` の `board` をボード、`bitstream.file`（`.npq` と同じディレクトリのファイル）をビットストリームとし、runtime は `nanopynq` に決まる（Runtime は尋ねない）。名前・バージョン・説明・タグは上と同じく尋ねる。書く前に push と同じ `.npq` の確認（platform-manifest-schema.md §5.2）をビットストリームの実際の sha256 で行い、通らなければ exit 3。manifest は bitstream と `metadata`（`.npq`）を宣言し、両方のファイルを manifest と同じディレクトリにコピーするので、そのまま push できる。Board DB に載っているボードなら `device_family` も埋める。`--simulation <path>` を付けると、そのファイルを manifest の上位の `simulation`（platform-manifest-schema.md §5.2）として宣言し、同じ名前で manifest と同じディレクトリにコピーする（`.npq` と同じディレクトリになくてよい）。名前が `.wasm` で終わらなければ exit 3。`--notebook <path>` を付けると、そのファイルを manifest の上位の `notebook`（platform-manifest-schema.md §5.2）として宣言し、同じ名前で manifest と同じディレクトリにコピーする（`.npq` と同じディレクトリになくてよい）。名前が `.ipynb` で終わらなければ exit 3。ファイルの中身は build も push も見ない。

**複数プラットフォームの package（`--append`）:** 1 回目は通常の build で index を作り、2 つ目以降のボードやランタイムは同じ `--output` に `--append` で足す。最後に `fabricgate push` で全プラットフォームを 1 つのバージョンとして公開する。公開済みのバージョンに後から足すときは、足した後に `fabricgate push --add-platform <board_id>/<runtime>` を使う（§3.2）。

```
$ fabricgate build ./gowin-9k  --npq ./gowin-9k/base.npq  --output ./blink
$ fabricgate build ./gowin-20k --npq ./gowin-20k/base.npq --output ./blink --append
$ fabricgate push ./blink/
```

index が無い（`fabricgate-index.yaml` も `.yml` も無い）場合は、何も尋ねず何も書かずに exit 1（`Nothing to append to: ...`）。index が Design Index の検証を通らない、またはシンボリックリンクの場合は exit 3、読めない場合は exit 4。どちらも、HWH や `.npq` を読む前、何かを尋ねる前に終わる。

**シンボリックリンク:** コピー元（HWH・`.npq`・ビットストリーム・`--simulation`・`--notebook`）がシンボリックリンクか通常ファイルでない場合、また書き出し先（index・manifest・コピー先）がシンボリックリンクか、シンボリックリンクのディレクトリを通って出力先の外に解決される場合は、何も書かずに exit 3 で終わる。リンク先をコピーすると、push 自身が読まないファイルがプロジェクトに入るため。`--dry-run` でも同じ。

**Behavior:**

```
$ fabricgate build ./vivado-project/

Scanning for HWH files ...
  Found: vivado-project/design_1_wrapper.hwh

Parsing HWH ...
  BOARDPART: xilinx.com:zcu104:part0:1.1
  → Board DB match: zcu104 (Xilinx ZCU104)
  EXTERNALINTERFACES: 2 AXI-Lite slaves
  → design_portability: axi-only

Design name [myns/]: myns/my-design
Version [0.1.0]: 1.0.0
Runtime: pynq
Description: My first design
Tags: dma, axi

Generated:
  my-design/fabricgate-index.yaml  ✓
  my-design/zcu104/pynq/manifest.yaml  ✓
  my-design/zcu104/pynq/design.hwh  ✓

Note: Copy the bitstream to my-design/zcu104/pynq/design.bit before publishing.
Run `fabricgate push ./my-design/` to publish.
```

**BOARDPART が Board DB にない場合（AXI-only）:**

```
  BOARDPART: myvendor.com:myboard:part0:1.0
  → Board DB: not found
  EXTERNALINTERFACES: AXI-only
  → Suggest: generic-xczu7ev

  Board 'myvendor.com:myboard' is not in the Board DB.
  Treat as generic-xczu7ev (AXI-only, any xczu7ev board)? [Y/n]: Y

  → platform: generic-xczu7ev/pynq
```

**BOARDPART が Board DB にない場合（board-specific）:**

```
  BOARDPART: myvendor.com:myboard:part0:1.0  (xczu7ev, ffvc1156)
  → Board DB: not found
  EXTERNALINTERFACES: board-specific IP detected (MIPI CSI-2)
  → Suggest: custom-xczu7ev-ffvc1156

  Platform will be registered as: custom-xczu7ev-ffvc1156/pynq
  Continue? [Y/n]: Y

  → platform: custom-xczu7ev-ffvc1156/pynq
```

**Exit codes:**
- 0: 生成成功
- 1: HWH ファイルが見つからない / HWH パース失敗 / 非 TTY で複数 HWH が見つかり `--hwh` 未指定 / Board DB 未登録ボードの確認プロンプトを中断 / 正しいデザイン名か SemVer のバージョンが入力されないまま入力が終わった / `--append` で index が無い・index に同じプラットフォームがすでにある
- 3: Board DB のスキーマ・YAML 検証失敗 / 生成した index か manifest が push の検証を通らない / コピー元か書き出し先がシンボリックリンク（何も書かない） / `--append` で既存の index が push の検証を通らない・シンボリックリンク
- 4: Board DB のファイル I/O 失敗 / 生成先ディレクトリへの書き込み・HWH のコピー失敗（infrastructure） / `--append` で既存の index を読めない

---

### 3.3 `fabricgate search`

Search for designs in the registry.

```
fabricgate search [<query>] [--platform <board_id/runtime>] [--device <device_family>] [--runtime <runtime>] [--tag <tag>] [--board <board_id>] [--limit <n>]
```

**Options:**

| Option | Description |
|---|---|
| `--platform` | `board_id/runtime` 形式でプラットフォームを絞り込む（仮想ボード `generic-*`, `custom-*` も指定可） |
| `--device` | デバイスファミリー（`xczu7ev`, `xc7z020` など）で絞り込む |
| `--runtime` | ランタイム（`pynq`, `linux-fpgamgr`, `nanopynq`, `programmer`）で絞り込む |
| `--tag` | タグで絞り込む |
| `--board` | Board DB の `board_id` で絞り込む（`zcu104`, `pynq-z2` など） |
| `--limit` | 表示する件数の上限（1〜1000、既定 20）。結果は最近更新された順。100 件を超える上限は、レジストリの 1 ページ（最大 100 件）をまたいで取得する |

結果が上限で切れたとき（一致する件数が上限より多いとき）は、stderr に `Showing 20 of 45 designs. Use --limit (up to 1000) or narrow the search.` を出す。stdout の表と `--json` の配列は変わらない。範囲外の `--limit` は exit 3。

**Behavior:**

```
$ fabricgate search dma --platform zcu104/pynq

NAME                      VERSION   PLATFORMS              SUMMARY
xilinx/axi-dma-demo       2.0.1     pynq-z2/pynq +1       AXI DMA streaming demo
xilinx/axi-dma-sg         1.0.0     zcu104/pynq +1         AXI DMA scatter-gather
community/audio-stream    0.2.0     zcu104/pynq            Audio streaming via DMA
```

```
$ fabricgate search --device xczu7ev

NAME                      VERSION   PLATFORMS              SUMMARY
fabricgate/blink          1.0.0     zcu104/pynq +1         LED blink reference
xilinx/axi-dma-demo       2.0.1     zcu104/linux-fpgamgr   AXI DMA streaming demo
...
```

```
$ fabricgate search --board zcu104

NAME                      VERSION   PLATFORMS              SUMMARY
fabricgate/blink          1.0.0     zcu104/pynq +1         LED blink reference
community/zcu104-shell    1.2.0     zcu104/pynq            Official ZCU104 shell
...

---

### 3.3b `fabricgate diff`

2つのバージョン間のメタデータ差分を表示する。

```
fabricgate diff <design-ref> --base <base-version> [--platform <board_id/runtime>]
```

**Arguments:**
- `<design-ref>`: 比較先バージョン（`namespace/design:version`）

**Options:**

| Option | Description |
|---|---|
| `--base` | 比較元バージョン（必須）。`namespace/design:version` 形式 |
| `--platform` | 特定プラットフォームのみ比較（省略時は全プラットフォーム） |

**Behavior:**

```
$ fabricgate diff community/fft-accel:2.0.0 --base 1.0.0

Diff: community/fft-accel  1.0.0 → 2.0.0

 Platforms added:   pico-ice/nanopynq
 Platforms removed: (none)
 Platforms changed: zcu104/pynq

zcu104/pynq:
  bitstream_type      null → "partial"
  artifacts[0].sha256 aabb... → cafe...
  artifacts[0].size   256 KB → 512 KB
  tool_requirements   [] → [{tool: vivado, min_version: 2024.1}]

pico-ice/nanopynq:
  (added in 2.0.0)
```

**Exit codes:**
- 0: Success（差分あり・なし両方）
- 1: Design / version not found
- 2: Permission（private/access-controlled な namespace・design への 401 / 403）
- 3: Invalid design-ref / base-ref
- 4: Network error / server 5xx

---

### 3.4 `fabricgate verify`

Verify integrity of a pulled design.

```
fabricgate verify <directory> [--ref <design-ref>] [--platform <board_id/runtime>] [--offline]
```

まずマニフェスト自体をレジストリと照合し、続けて各アーティファクトをマニフェストの sha256 と照合する。pull が置いた依存(`deps/<namespace>/<design>/<version>/<board_id>/<runtime>/`)と shell(`shell/<namespace>/<design>/<version>/`)も同じ方法で照合する。

- 依存と shell の照合先の版はディレクトリのパスから取る。マニフェストの `design_ref` がパスと異なれば失敗(exit 3、`--offline` でも同じ)。依存はパスが示す `<board_id>/<runtime>` に対して照合し、マニフェストの `runtime` が異なれば失敗(exit 3、`--offline` でも同じ)。shell の platform は版のどの platform と一致してもよい(一致した platform を表示する)。`--ref` / `--platform` はルートにだけ効く
- ルートのマニフェストに `shell_dependency` があれば、shell のマニフェストはその `sha256` を持つアーティファクトを含まなければならない(exit 3)。同じ shell の版の別 platform の正規マニフェストへの差し替えを防ぐ。pull は `shell_dependency` が固定する版だけを置くので、`shell/` に別の版しか無い場合も失敗(exit 3)
- ルートと各依存のマニフェストが宣言する依存(`dependencies`)ごとに、宣言の platform(省略時はルートの platform。pull の解決と同じ)の `deps/` の版のディレクトリを確かめる。別の platform の版では満たせず、その platform に版が無ければ下の「Not pulled」になる(platform を明示した宣言は `<namespace>/<design> (<board_id>/<runtime>)` と表示する)。ルートの platform はレジストリと照合して一致した platform。`--offline` ではそれが分からない(マニフェストの `board` は platform ID の board と異なることがある)ため、platform を省略した宣言はルートの `runtime` と同じどの platform の版でもよい。版の制約(`1.2.0` / `^1.2.0` / `~1.2.0` / `*`。`^0.2.0` は `0.2.0` 以上の `0.Y.Z` すべて)を満たす版が 1 つも無ければ失敗(exit 3)。registry が解釈しない制約(`1.0.0 <2.0.0` のような後置の述語)は、その依存のディレクトリがあれば exit 3。shell のマニフェストが宣言する依存は対象外(pull はルートの依存しか解決しない)
- 必須の依存(`optional: false`)と `shell_dependency` のうち、版のディレクトリ(`deps/<namespace>/<design>/<version>/<board_id>/<runtime>/` や `shell/<namespace>/<design>/<version>/`)が無いもの(`--no-deps` / `--no-shell` で pull した場合など)は、失敗にせず「Not pulled, not checked」と表示する。任意の依存は表示しない

- マニフェストの照合: `GET .../versions/{version}` が返す `platforms[].digest` に、マニフェストファイルの SHA-256 と一致するものがあれば合格。pull はレジストリが配信したバイトをそのまま保存するので、pull 後にマニフェストを書き換えると一致しなくなる
- `--ref`: 照合先の版。省略時はマニフェストの `design_ref` を使い、その旨を表示する。書き換えたマニフェストは `design_ref` を別の版に向けられるため、照合した版を常に表示する
- `--platform`: 照合先の platform。省略時は版のどの platform と一致してもよく、一致した platform を表示する(同じ版の別 platform の正規マニフェストも一致するため)。マニフェストの `board` は使わない(generic フォールバックでは platform ID の board と異なる)。グローバルの `--platform` / `FG_PLATFORM` は使わない
- `--offline`: マニフェストの照合を行わず、アーティファクトだけを照合する(この変更より前の挙動)。マニフェストを照合していない旨を表示する。`--ref` / `--platform` とは併用できない(exit 3)
- レジストリに届かない場合は exit 4 で失敗し、`--offline` を案内する。アーティファクトだけの照合へ自動では切り替えない(ネットワークを遮断できる者が照合を弱められないように)
- 照合した版が yank 済みなら、理由とともに stderr に警告を出す。終了コードは変わらない
- レジストリが publish 時に index の `digest` をマニフェストと照合するようになる前に publish された版では、手書きの `digest` がマニフェストと一致しないことがある。その版は正規に pull したディレクトリでも exit 3 になるため、不一致のメッセージは「pull 後の変更」と「レジストリ側の digest が古い」の両方を挙げ、`--offline` を案内する
- この照合はレジストリを信頼する。pull 後の書き換えは検出するが、レジストリが整合したマニフェストとアーティファクトを差し替えた場合は検出しない。レジストリから独立した保証は `pull --verify-attestation`(署名)で得る

**Behavior:**

```
$ fabricgate verify ./blink-1.0.0/

Verifying fabricgate/blink:1.0.0 (zcu104/pynq) ...
  manifest matches fabricgate/blink:1.0.0 (zcu104/pynq) (version from the manifest's design_ref; pin it with --ref)
  blink.bit sha256:aabb... OK
  blink.hwh sha256:1122... OK
All artifacts verified.

$ fabricgate verify ./blink-1.0.0/ --ref fabricgate/blink:1.0.0 --platform zcu104/pynq

Verifying fabricgate/blink:1.0.0 (zcu104/pynq) ...
  manifest matches fabricgate/blink:1.0.0 (zcu104/pynq)
  blink.bit sha256:aabb... OK
  blink.hwh sha256:1122... OK
All artifacts verified.
```

**Exit codes:**

- 1: 照合先の版、または `--platform` の platform がレジストリに無い
- 3: マニフェストがレジストリの digest と一致しない / アーティファクトの不一致 / `--offline` と `--ref` / `--platform` の併用
- 4: レジストリに届かない

`--json` では `VerificationResult` を出力する。この変更で `manifest_verified`(マニフェストをレジストリと照合して一致したか。`--offline` では `false`)、`checked_ref` / `checked_platform`(照合した版と platform。`--offline` では `null`)、`yanked` / `yanked_reason` が加わった。依存と shell は `dependencies` / `shells`(それぞれ同じ形の結果のリスト)、pull されていない必須の依存と shell は `missing` に入る。

---

### 3.5 `fabricgate info`

Show detailed information about a design.

```
fabricgate info <design-ref>
```

**Behavior:**

```
$ fabricgate info fabricgate/blink:1.0.0

Name:       fabricgate/blink
Version:    1.0.0
Summary:    LED blink reference design — multi-platform demo
License:    Apache-2.0
Author:     FabricGate Project
Repository: https://github.com/fabricgate/blink
Tags:       reference, blink, led, getting-started

Platforms:
  zcu104/pynq
    Board:       zcu104  (Xilinx ZCU104 Evaluation Board)
    Speed grade: min -2, tested [-2]
    Size:        256 KB
    Artifacts:   blink.bit, blink.hwh

  zcu104/linux-fpgamgr
    Board:       zcu104  (Xilinx ZCU104 Evaluation Board)
    Speed grade: min -2, tested [-2]
    Size:        258 KB
    Artifacts:   blink.bit, blink.dtbo
```

Board の括弧内はローカルの Board DB（`official.yaml` / `custom.yaml`）にあるボードの表示名で、見つからない場合は省く。読めない場合も省き、その旨を stderr に警告する（board-db-schema.md §2）。
Speed grade・Size・Artifacts は値が無いプラットフォームでは行ごと省く。

`--json` では `platforms[].artifacts[]` にサーバ応答の `filename` / `sha256` / `size` / `source` をそのまま出力する。
`source` は `"registry"`（レジストリ保管）または `"external"`（`push --artifact-url` による URL 参照。download は
その URL へリダイレクト）。`source` を返さない旧サーバでは `null` になる（加算的フィールド、ADR-014 tolerant reader）。

---

### 3.6 `fabricgate login`

Authenticate with the registry.

```
fabricgate login [--registry <url>]
```

**Behavior (OAuth Device Authorization Flow):**

```
$ fabricgate login

Using registry: https://registry.fabricgate.dev/api/v1

To authenticate, visit:
  https://registry.fabricgate.dev/device
  and enter code: ABCD-EFGH

Waiting for authorization ... ✓

Logged in. Token saved to OS keychain (registry.fabricgate.dev).
```

With `--json`, stdout carries only the JSON result (no "Logged in." line). "Using registry", the URL
and code, and "Waiting for authorization ... ✓ / ✗" go to stderr so they stay visible.

Token is stored in the **OS keychain** (Windows Credential Manager /
macOS Keychain / Linux Secret Service). Plaintext fallback to
`~/.fabricgate/credentials.json` (mode `0600`) is used only when
no keychain is available.

> Implementation: use [`keyring`](https://pypi.org/project/keyring/) library.
> Service name: `fabricgate`, username: the registry API base URL used for the login
> (e.g. `https://registry.fabricgate.dev/api/v1`), not just its hostname. The hostname is only
> what the login message shows. A trailing `/` is removed from the URL first, here and as the key in
> `credentials.json`, so `.../api/v1/` and `.../api/v1` are the same login; an entry stored under the URL
> with a trailing `/` by an earlier version is still read, and is removed when the credentials are saved
> again or deleted.

Polling follows RFC 8628: `authorization_pending` keeps polling, `slow_down` adds 5 s to the
interval. A `429` (registry rate limit) waits for `Retry-After` (seconds or HTTP-date; never
less than the interval, the interval if the header is missing or invalid) and polls again. If
that wait would outlast the device code (`expires_in`), login fails with exit 3 and a
rate-limit message.

If the device authorization request returns `404` and the registry URL has no path (a host
alone, with or without a trailing `/`), the error also says that the URL must include the API
prefix and shows the URL with `/api/v1` appended. The exit code stays that of a 404 (1).

A plain `http://` registry URL whose host is not `localhost`, `127.0.0.0/8` or `::1` is refused
before any request is sent (exit 3), with the same message as the commands that send a token:
login would save a token that they all refuse to send to that registry.

To remove the saved credentials, run `fabricgate logout` (§3.6b).

---

### 3.6b `fabricgate logout`

Remove the credentials saved for a registry.

```
fabricgate logout [--registry <url>]
```

**Behavior:**

```
$ fabricgate logout

Logged out of https://registry.fabricgate.dev/api/v1: removed the saved credentials from the OS keychain.
Revoked the refresh token at the registry.
```

The credentials saved under the registry URL (§3.6; with or without a trailing `/`) are removed from
both the OS keychain and `~/.fabricgate/credentials.json`, and the message names where they were
removed from. If none were saved for that URL, it prints `No saved credentials for <url>.` and exits 0.
With `--json`, stdout carries `{"registry": "<url>", "removed_from": ["keyring", "file"]}`;
`removed_from` lists where credentials were removed from and is empty when none were saved.

When a login may be left behind, logout exits 4 instead of reporting success: the file cannot be
rewritten, the keychain did not remove its entry, or the keychain cannot be read (it is locked, or access is denied).
The message still says if the entry in `credentials.json` was removed. While the keychain stays
locked, every logout exits 4 this way; unlock it and run logout again.

When the saved credentials have a refresh token, logout then revokes it with
`POST /api/v1/oauth/revoke` (body `{"token": "<refresh token>", "token_type_hint": "refresh_token"}`,
no authentication) and prints `Revoked the refresh token at the registry.` Revoking is best effort:
the credentials are removed first, and when the registry does not answer 200 (a network error, a
redirect, another 2xx, any 4xx or 5xx from the registry or from the auth broker behind it, a proxy
setting the client cannot use) logout prints a warning on stderr and keeps its exit code. Only 200
confirms the revocation (RFC 7009 §2.2; the broker answers 200 also for a token it does not know):

```
⚠ Warning: the registry did not confirm that the refresh token was revoked (<reason>). It may stay valid until it expires.
```

The warning says "may": a 500 can mean the token was revoked but the registry could not record it,
and a request that timed out may have reached the registry. `<reason>` leaves out the text the
registry or the auth broker wrote, which is passed through as is and could quote the token:

| Failure | `<reason>` |
|---|---|
| 4xx / 5xx | `HTTP <status>`, followed by the error code when it is one the client knows: a registry error code, or an OAuth error of RFC 6749 §5.2 or RFC 7009 §2.2.1 in capitals (`HTTP 503 AUTH_PROVIDER_UNAVAILABLE`, `HTTP 500 SERVER_ERROR`). Any other code, and the error description, are not shown. |
| Redirect, another 2xx | `an unexpected response from the registry, such as a redirect`, without the `Location` or other headers |
| Network error | The client's message: the error type, the host and the system's cause (`Network error: ConnectError (127.0.0.1): [Errno 111] Connection refused`) |
| Other | The message, such as the plain-http refusal below or a proxy setting the client cannot use |

`--verbose` does not log them either. Revoking is also tried when the removal fails (exit 4), since
the entry in `credentials.json` may already be gone.
`--json` output is unchanged; the warning goes to stderr.

Removing the credentials sends no request, so logout also removes a login for a registry URL that
the other commands refuse (plain `http://` to a host that is not the local machine, §3.6). The
refresh token of such a login is not sent; the warning says so.

Only the refresh token is revoked. The access token is a JWT that the registry accepts until it
expires, revoked or not. Credentials saved without a refresh token are only removed, without a
request. `FABRICGATE_TOKEN` (§3.8) is neither revoked nor affected: commands keep sending it until
it is unset.

From Python, `fabricgate.client.delete_credentials(registry)` removes the saved credentials the same
way and returns the `removed_from` list; it does not revoke anything.
`RegistryClient(registry).revoke_token(refresh_token)` sends the revocation and raises `RegistryError`
for any answer other than 200. It refuses plain http to a host that is not the local machine
(`InvalidRegistryURLError`, before anything is sent), also on a client built without
`credentials=True`. httpx2 and httpcore2 log nothing of this request, whatever logging the program
turns on: the status line and the response headers come from the server and could echo the token.

**Exit codes:**

| Code | Condition |
|------|-----------|
| 0 | Success, also when no credentials were saved for the registry or the registry did not confirm revoking the refresh token |
| 3 | `credentials.json` is damaged and no keychain entry was removed (fix or delete the file) |
| 4 | `credentials.json` cannot be read and no keychain entry was removed; it cannot be rewritten; or the OS keychain did not remove its entry or cannot be read (locked, access denied) |

---

### 3.7 `fabricgate list`

List cached designs.

```
fabricgate list [--remote] [--namespace <ns>]
```

**Behavior (local cache):**

```
$ fabricgate list

DESIGN                     VERSION   PLATFORM              PULLED
fabricgate/blink           1.0.0     zcu104/pynq            2026-03-17
xilinx/axi-dma-demo        2.0.1     zcu104/linux-fpgamgr   2026-03-16
```

**Behavior (remote, own namespace):**

```
$ fabricgate list --remote --namespace fabricgate

DESIGN                     VERSION   PLATFORMS              PUBLISHED
fabricgate/blink           1.0.0     zcu104/pynq +1         2026-03-17
```

`--namespace` defaults to the authenticated user's namespace (derived from the stored credentials). `--namespace` without `--remote` is a usage error.

Paging stops at a page that brings no new design, or after 1000 pages. If it stops before the registry's `total`, the designs collected so far are shown and stderr says `Showing 100 of 250 designs: paging stopped early (a page with no new design, or the page limit), so the list is incomplete.` The table and the `--json` array on stdout are unchanged, and the exit code stays 0.

**Exit codes:**

| Code | Condition |
|------|-----------|
| 0 | Success |
| 1 | Namespace could not be determined from the credentials (specify `--namespace`) |
| 2 | `--remote` without `--namespace` and not logged in (run `fabricgate login`); 401/403 from the registry |
| 3 | Invalid namespace name |
| 4 | Network error / server 5xx |

---

### 3.8 `fabricgate token`
> The registry implements these endpoints (they need an
> interactive `fabricgate login`; an API key cannot manage keys). A registry that predates them
> answers 404. The commands that use credentials (`push` / `yank` / `list --remote` / `quota` and so on)
> use a key passed in `FABRICGATE_TOKEN` (below); the `--token` flag is not implemented yet.


API キー（machine token）の管理コマンド。CI/CD や自動化スクリプト向けの長期資格情報を作成・一覧・失効できる。

```
fabricgate token <subcommand>
```

#### サブコマンド一覧

| Subcommand | Description |
|---|---|
| `fabricgate token create` | 新しい API キーを作成する |
| `fabricgate token list` | API キーの一覧を表示する |
| `fabricgate token revoke` | API キーを失効させる |

---

#### `fabricgate token create`

```
fabricgate token create --name <name> [--scopes <scope,...>] [--expires <date>]
```

**Options:**

| Option | Required | Description |
|---|:---:|---|
| `--name` | ✓ | API キーの識別名（例: `ci-pipeline`） |
| `--scopes` | — | カンマ区切りスコープ（デフォルト: `public:read`） |
| `--expires` | — | 有効期限 ISO 8601 の日付・日時、または相対表記（例: `90d`, `2027-01-01`）。オフセットの無い値は UTC として送る |

**Behavior:**

```
$ fabricgate token create --name ci-pipeline --scopes public:read,ns:alice:write --expires 90d

Creating API key "ci-pipeline" ...

  Name:    ci-pipeline
  Scopes:  public:read, ns:alice:write
  Expires: 2026-06-25T00:00:00Z

  Token: fgk_Abc123XYZ...

  ⚠  このトークンは一度だけ表示されます。安全な場所に保管してください。
     CI/CD 環境変数: FABRICGATE_TOKEN=fgk_Abc123XYZ...
```

**Exit codes:**
- 0: Success
- 2: Authentication required (未認証=要 `fabricgate login`) / scope not allowed (401 / 403)
- 3: Key limit exceeded (20 keys per user) / 不正な有効期限 (`--expires` が 3650 日超)
- 4: Network error / server 5xx

---

#### `fabricgate token list`

```
fabricgate token list [--json]
```

**Behavior:**

```
$ fabricgate token list

ID   NAME              SCOPES                          STATUS   EXPIRES        LAST USED
1    ci-pipeline       public:read, ns:alice:write     active   2026-06-25     2026-03-27
2    deploy-script     public:read                     revoked  (never)        2026-03-20
```

---

#### `fabricgate token revoke`

```
fabricgate token revoke <id>
```

**Behavior:**

```
$ fabricgate token revoke 1

Revoke API key "ci-pipeline" (id: 1)? [y/N] y
Revoked.
```

**Options:**
- `--force`: 確認プロンプトをスキップ
- `--json` 指定時も確認プロンプトを出さない(`--force` と同じ)。`--json` はスクリプトからの非対話利用を想定しており、プロンプトは stdin 待ちで止まるうえ stdout の JSON を壊すため

**Exit codes:**
- 0: Success
- 1: Key not found
- 2: Authentication required (未認証=要 `fabricgate login`) / permission (401 / 403)
- 4: Network error / server 5xx

---

#### 環境変数による API キー認証

`fabricgate` コマンドへの API キーの渡し方:

```bash
# 環境変数（CI/CD 推奨）
export FABRICGATE_TOKEN=fgk_Abc123...
fabricgate push ./my-design/

# フラグ（未実装。予定している形）
fabricgate push ./my-design/ --token fgk_Abc123...
```

| Method | Env Var | Flag |
|---|---|---|
| API キー / OAuth トークン共通 | `FABRICGATE_TOKEN` | `--token`（未実装） |

> **Note:** `FABRICGATE_TOKEN` が空でない値で設定されている場合、資格情報を使うコマンド（`push` / `yank` /
> `list --remote` / `quota` など）は、`fabricgate login` で OS キーチェーン /
> `~/.fabricgate/credentials.json` に保存した資格情報より優先して `Authorization: Bearer` に使う
> （空文字は未設定と同じ扱い）。値はログ・`--json` 出力・エラーメッセージに出さない。
> `search` / `info` / `stats` / `diff` / `watch` / `license-check` は資格情報を使わない。
> `pull` はこの変数を送らず、その registry 用に `fabricgate login` で保存した資格情報があればそれだけを送る。
>
> キーのスコープは CLI からは分からないため、`list --remote` / `quota` で `--namespace` を省略すると
> namespace を決められず失敗する（exit 1）。`--namespace` を指定する。
>
> キー管理・namespace 作成・メンバー管理と、`ns:<namespace>:admin` が必要な `webhook` は API キーでは使えない
> （`webhook` は registry が未提供のため現状は 404）。
> `FABRICGATE_TOKEN` を設定したまま `fabricgate token ...` を実行するとキーが使われ、registry が
> 403 `API_KEY_NOT_ALLOWED` を返す（exit 2）。キー管理は変数を外して `fabricgate login` の資格情報で行う。

---

### 3.8b `fabricgate watch`

CI パイプライン向け: 指定デザインに新しいバージョン（またはシェル）が公開されたか確認する。

```
fabricgate watch <design-ref> [--shell <ns/design>] [--since-version <X.Y.Z>] [--platform <board_id/runtime>]
```

**Arguments:**
- `<design-ref>`: 監視対象デザイン（`namespace/design` 形式）。`namespace/design:1.0.0` のようにバージョンを付けると exit 3（バージョンは `--since-version` で渡す）

**Options:**

| Option | Description |
|---|---|
| `--shell` | シェルデザインの新バージョンを監視（`ns/design` 形式。バージョン付きは exit 3） |
| `--since-version` | このバージョンより新しいものを検索（省略時: 最新バージョン存在確認。空文字は exit 3） |
| `--platform` | 特定プラットフォームのバージョンのみ確認（省略時: 任意のプラットフォームで判定）。そのプラットフォームが無いバージョンでも、pull がフォールバックする `generic-{device_family}/<runtime>`（client-behavior.md §6）があれば対象にする。`latest` もこの条件を満たすバージョンの中の最新 |

**Behavior:**

新バージョンが存在する場合（exit 0）:

```
$ fabricgate watch fabricgate/blink --since-version 1.0.0

New version found: fabricgate/blink:1.1.0  (platforms: zcu104/pynq, zcu104/linux-fpgamgr)
```

新バージョンがない場合（exit 1）:

```
$ fabricgate watch fabricgate/blink --since-version 1.1.0

No new version found for fabricgate/blink (latest: 1.1.0)
```

シェル更新の監視:

```
$ fabricgate watch --shell community/zcu104-shell --since-version 1.2.0

New shell version found: community/zcu104-shell:1.3.0
```

**CI パイプライン使用例（GitHub Actions）:**

```yaml
- name: Check for new shell
  run: fabricgate watch --shell community/zcu104-shell --since-version $CURRENT_SHELL_VERSION
  continue-on-error: true
  id: check_shell

- name: Rebuild if new shell available
  if: steps.check_shell.outcome == 'success'
  run: make build
```

**Exit codes:**
- 0: 新バージョンが存在する（条件を満たす更新あり）
- 1: 新バージョンが存在しない / デザインが見つからない
- 2: Permission（private/access-controlled な namespace・design への 401 / 403）
- 3: 不正な design-ref / `--since-version`（または `<design-ref>` と `--shell` の同時・無指定）
- 4: ネットワークエラー

> V1 実装: Read API のポーリングのみ。WebSocket / Server-Sent Events は V2 以降で検討。

---

### 3.9 `fabricgate webhook`
> **Not available yet.** The hosted registry does not implement these endpoints, so this
> command group is hidden from `--help` and any call returns 404. Tracked in
> [issue #6](https://github.com/fabricgate/fabricgate/issues/6).


Webhook（HTTP 通知）の管理コマンド。ネームスペース管理者が利用する。

```
fabricgate webhook <subcommand>
```

#### サブコマンド一覧

| Subcommand | Description |
|---|---|
| `fabricgate webhook create` | Webhook を作成する |
| `fabricgate webhook list` | Webhook 一覧を表示する |
| `fabricgate webhook delete` | Webhook を削除する |
| `fabricgate webhook test` | テスト配信を送信する |
| `fabricgate webhook deliveries` | デリバリーログを表示する |

---

#### `fabricgate webhook create`

```
fabricgate webhook create --namespace <ns> --url <url> --events <event,...> [--design <design>]
```

**Options:**

| Option | Required | Description |
|---|:---:|---|
| `--namespace` | ✓ | 対象ネームスペース |
| `--url` | ✓ | 通知先 URL（HTTPS 必須。ユーザー名・パスワード、空白、制御文字は含められない） |
| `--events` | ✓ | カンマ区切りイベント種別 |
| `--design` | — | 特定 design のみ購読する場合に指定 |

**Behavior:**

```
$ fabricgate webhook create --namespace alice --url https://ci.example.com/hooks/fg \
    --events design.version.published,design.version.yanked

Webhook created (id: 1)
  URL:     https://ci.example.com/hooks/fg
  Events:  design.version.published, design.version.yanked
  Design:  (all designs in namespace alice)

  Secret: whsec_Abc123...

  ⚠  この secret は一度だけ表示されます。安全な場所に保管してください。
     受信側で X-FabricGate-Signature-256 ヘッダーを検証してください。
```

**Exit codes:**
- 0: Success
- 2: Authentication / permission error (未認証 / 401 / 403)
- 3: Invalid URL (not HTTPS) / webhook limit exceeded
- 4: Network error / server 5xx

---

#### `fabricgate webhook list`

```
fabricgate webhook list --namespace <ns> [--json]
```

**Behavior:**

```
$ fabricgate webhook list --namespace alice

ID   URL                                  EVENTS                        STATUS   LAST DELIVERED
1    https://ci.example.com/hooks/fg      design.version.published +1   active   2026-03-27
2    https://hooks.slack.com/...          design.version.published      failing  2026-03-25
```

---

#### `fabricgate webhook delete`

```
fabricgate webhook delete --namespace <ns> <id>
```

**Behavior:**

```
$ fabricgate webhook delete --namespace alice 1

Delete webhook 1 (https://ci.example.com/hooks/fg)? [y/N] y
Deleted.
```

**Options:**
- `--force`: 確認プロンプトをスキップ
- `--json` 指定時も確認プロンプトを出さない(`--force` と同じ)。`--json` はスクリプトからの非対話利用を想定しており、プロンプトは stdin 待ちで止まるうえ stdout の JSON を壊すため

---

#### `fabricgate webhook test`

```
fabricgate webhook test --namespace <ns> <id>
```

**Behavior:**

```
$ fabricgate webhook test --namespace alice 1

Sending test delivery to https://ci.example.com/hooks/fg ...
  Status: 200 OK  (142ms)  ✓
```

---

#### `fabricgate webhook deliveries`

```
fabricgate webhook deliveries --namespace <ns> <id> [--limit <n>]
```

**Behavior:**

```
$ fabricgate webhook deliveries --namespace alice 1

DELIVERY ID       EVENT                          STATUS   DURATION   DELIVERED AT
evt_01HZ9X...     design.version.published       200      142ms      2026-03-27 10:00
evt_01HZ8Y...     design.version.yanked          200       98ms      2026-03-26 15:30
evt_01HZ7Z...     design.version.published       500      ---        2026-03-25 09:12  (retry pending)
```

---

### 3.10 `fabricgate stats`

Design / Namespace のダウンロード統計を表示するコマンド。

```
fabricgate stats <design-ref|--namespace <ns>> [options]
```

#### `fabricgate stats <design-ref>`

Design の統計を表示する。

```
fabricgate stats <design-ref> [--period <daily|weekly|monthly>] [--from <date>] [--to <date>] [--version <version>]
```

**Options:**

| Option | Default | Description |
|---|---|---|
| `--period` | `daily` | 集計粒度 (`daily` / `weekly` / `monthly`) |
| `--from` | 30 日前 | 集計開始日 (ISO 8601) |
| `--to` | today | 集計終了日 (ISO 8601) |
| `--version` | — | 特定バージョンに絞り込む |

**Behavior:**

```
$ fabricgate stats alice/fpga-uart

alice/fpga-uart  (total: 4,821 downloads)

Daily downloads — last 30 days
  2026-03-25  ████████████████████████████  42
  2026-03-26  ███████████████████████████████████████  67
  2026-03-27  ████████████████████████████████  55
  ...

  Last 7d:   384    Last 30d: 1,621
```

`Last 7d` / `Last 30d` は、`--to`(省略時は今日、UTC)を含む直近 7 日間・30 日間の日次ダウンロード数の合計である。系列の点の数ではなく日付で数えるので、ダウンロードの無い日が系列から省かれていても、過去の期間を指定しても意味は変わらない。`--period weekly` / `monthly` では 7 日・30 日で区切れないため表示しない(`--json` / SDK では `null`)。

```
$ fabricgate stats alice/fpga-uart --version 1.2.0

alice/fpga-uart:1.2.0  (total: 1,203 downloads)

Daily downloads — last 30 days
  2026-03-25  ████████████  15
  ...
```

#### `fabricgate stats --namespace <ns>`

Namespace の統計サマリーを表示する。

```
fabricgate stats --namespace <ns>
```

**Behavior:**

```
$ fabricgate stats --namespace alice

Namespace: alice  (total: 12,480 downloads)

Top designs:
  1. alice/fpga-uart    4,821
  2. alice/axi-bridge   3,902
  3. alice/blink        2,109

  Last 7d:   384    Last 30d: 1,621
```

**Exit codes:**
- 0: Success
- 1: Design / Namespace not found
- 2: Permission error (private namespace without auth)
- 3: Invalid date range (`--from` > `--to` 等の不正な引数)
- 4: Network error / server 5xx

> 注: `<design-ref>` と `--namespace` の同時指定・無指定など引数の使い方の誤りは Click の usage error（exit 2）になる。これは終了コード標準（意味論カテゴリ）とは別レイヤーの引数エラーである。

---

### 3.11 `fabricgate quota`

Namespace のストレージ使用状況を表示するコマンド。

```
fabricgate quota [--namespace <ns>]
```

**Options:**

| Option | Default | Description |
|---|---|---|
| `--namespace` | ログイン中ユーザーのデフォルト namespace | 対象 namespace |

**Behavior:**

```
$ fabricgate quota --namespace alice

Namespace: alice

  Storage    1 GB / 5 GB   [████████░░░░░░░░░░░░░░░░░░░░░░]  20%
  Designs        12 / 200
  Versions / design limit: 100
  Max file size: 500 MB
```

**警告表示（80% 超過時）:**

```
$ fabricgate quota --namespace alice

Namespace: alice

  Storage    4.4 GB / 5 GB   [████████████████████████████░░]  88%  ⚠ 上限に近づいています
  Designs        12 / 200
```

`fabricgate push` 実行時もクォータ上限の 80% を超えている場合は同様の警告を表示する（アップロードは継続）。

**Exit codes:**
- 0: Success
- 1: Namespace not found
- 2: Permission error（private namespace への 401 / 403）
- 3: Invalid namespace（不正な namespace 形式）
- 4: Network error / server 5xx

---

### 3.12 `fabricgate yank`

バージョンを yank（ソフト削除）する。`ns:{namespace}:admin` 権限が必要。

```
fabricgate yank <design-ref> [<version>...] [--reason <text>]
```

**Arguments:**
- `<design-ref>`: `namespace/design:version`（単一バージョン）または `namespace/design`（`<version>...` と組み合わせ）
- `<version>...`: yank するバージョンを複数指定（最大 50）

2 つ以上のバージョンは 1 回の要求（`POST .../designs/{design}/batch-yank`）でまとめて yank する。registry はこれを 1 つのトランザクションで処理するので、失敗したときはどのバージョンも変わらない。同じバージョンを 2 回書いても 1 つとして扱う。1 つだけのときは従来どおり `DELETE .../versions/{version}` を使う。

registry が `skipped` と返したバージョンは変更されていない。CLI はその状態を `GET .../versions/{version}` で読み直して結果に入れ、`- skipped` の行で示す（yank 済みなら `(already yanked)` を付ける）。読み直しが失敗したときは、エラーメッセージの末尾に yank されたバージョンを挙げる（例: `... (0.9.0 was yanked before this error)`）。終了コードは失敗した要求のもの。

1 つだけのときと結果が違うことがある。一括の要求では、すでに yank 済みのバージョンは `skipped` になり、理由は置き換わらない。1 つだけの要求では、yank 済みでも理由を新しい値に置き換える。`Reason:` の行は、yank したバージョンがあるときだけ出す。

`--json` は結果の配列を出す。各要素の `status` は `yanked` か `skipped`。

**Options:**

| Option | Description |
|---|---|
| `--reason` | yank の理由（任意） |

**Behavior:**

```
$ fabricgate yank community/fft-accel:1.0.0 --reason "Known timing issue"

Yanking community/fft-accel:1.0.0 ...
  ✓ yanked  community/fft-accel:1.0.0
  Reason: Known timing issue

$ fabricgate yank community/fft-accel 0.9.0 1.0.0 --reason "CVE-2026-0001"

Yanking 2 versions of community/fft-accel ...
  ✓ yanked  community/fft-accel:0.9.0
  - skipped  community/fft-accel:1.0.0 (already yanked)
  Reason: CVE-2026-0001
```

**Exit codes:**
- 0: Success
- 1: Design / version not found
- 2: Permission error（未認証 / 401 / 403）
- 3: Invalid（不正な design-ref / semver、バージョン未指定、50 バージョン超）
- 3: 2 つ以上のバージョンの一括の要求で、応答が送ったバージョンをちょうど 1 回ずつ挙げていない（要求は適用された可能性がある）
- 4: Network error / server 5xx

---

### 3.13 `fabricgate deprecate`

バージョンを deprecated（非推奨）状態に設定・解除する。

```
fabricgate deprecate <design-ref> [<version>...] --message <text> [--successor <version>]
fabricgate deprecate --undo <design-ref> [<version>...]
```

2 つ以上のバージョンの deprecate は、yank（§3.12）と同じく 1 回の要求（`POST .../designs/{design}/batch-deprecate`）でまとめる。skip されたバージョンの扱いも yank と同じで、yank 済みなら `(yanked)`、すでに deprecated なら `(already deprecated)`、両方なら `(yanked, already deprecated)` を付ける。一括の要求では、すでに deprecated のバージョンと yank 済みのバージョンは `skipped` になり、メッセージと後継は変わらず、コマンドも失敗しない。1 つだけの要求では、deprecated 済みならメッセージと後継を置き換え、yank 済みなら失敗する（終了コード 3）。`Message:` / `Successor:` の行は、deprecate したバージョンがあるときだけ出す。`--json` の `status` は `deprecated` か `skipped`（`--undo` では `undeprecated`）。`yanked` は skip されたバージョンでは読み直した値で、それ以外では `null`（deprecate / undeprecate の応答には含まれない）。

`--undo` には一括の要求が無い。指定順に 1 つずつ処理し、最初の失敗で止まる。それより前のバージョンは変更済みのまま残るので、エラーメッセージの末尾に `(... were undeprecated before this error)` と書く。終了コードは失敗した要求のもの。

`--successor` には同じ design の後継バージョン（`X.Y.Z`）を書く。API の `DeprecateRequest.successor` が SemVer のため、design-ref（`community/fft-accel:2.0.0`）は Invalid（3）になり、registry には何も送らない。

**Behavior:**

```
$ fabricgate deprecate community/fft-accel:1.0.0 \
    --message "Upgrade to 2.0.0" \
    --successor 2.0.0

Deprecating community/fft-accel:1.0.0 ...
  ✓ deprecated  community/fft-accel:1.0.0
  Message: Upgrade to 2.0.0
  Successor: 2.0.0

$ fabricgate deprecate --undo community/fft-accel:1.0.0

Undeprecating community/fft-accel:1.0.0 ...
  ✓ undeprecated  community/fft-accel:1.0.0
```

**Exit codes:**
- 0: Success
- 1: Design / version not found
- 2: Permission error（未認証 / 401 / 403）
- 3: Invalid（不正な design-ref / semver / `--successor`、50 バージョン超）
- 3: 2 つ以上のバージョンの一括の要求で、応答が送ったバージョンをちょうど 1 回ずつ挙げていない（要求は適用された可能性がある）
- 4: Network error / server 5xx

> 注: `--message` の省略（空白だけの値も含む）、`--undo` と `--message` / `--successor` の同時指定は Click の usage error（exit 2）になる。これは終了コード標準（意味論カテゴリ）とは別レイヤーの引数エラーである。SDK の `deprecate()` を空の `message` で呼んだ場合は Invalid（3）になる。

---

### 3.14 `fabricgate license-check`

Design の `tool_requirements` メタデータを表示し、指定ツール・エディションでの利用可否を確認する。

> **注意:** FabricGate はツール要件情報の表示のみを行う。実際のライセンス準拠はパブリッシャーおよびユーザーの責任。

```
fabricgate license-check <design-ref> [--tool <tool-id>] [--edition <edition>]
```

**Arguments:**
- `<design-ref>`: `namespace/design:version`

**Options:**

| Option | Description |
|---|---|
| `--tool` | チェック対象ツール識別子（例: `vivado`, `f4pga`）。複数回指定可能 |
| `--edition` | エディション（`standard`, `enterprise`, `pro`, `lite`）。`--tool` と組み合わせて使用 |
| `--json` | JSON 形式で出力 |

**Behavior (ツール指定なし — `tool_requirements` 一覧表示):**

```
$ fabricgate license-check community/fft-accel:1.0.0

Design:   community/fft-accel:1.0.0
Type:     partial (Partial Reconfiguration)

Tool Requirements:
  vivado (required)
    Min version: 2024.1
    Edition:     standard
    Note:        DFX flow (Partial Reconfiguration)

  f4pga (optional)
    Note:        open source alternative (PR support in progress)

Disclaimer: License compliance is the publisher's and user's responsibility.
```

**Behavior (ツール・エディション指定あり):**

```
$ fabricgate license-check community/fft-accel:1.0.0 --tool vivado --edition standard

Design:   community/fft-accel:1.0.0

check: vivado (standard)
  ✓  vivado standard >= 2024.1 satisfies required tool
  ✓  DFX feature available in Vivado Standard edition

Result: MEETS REQUIREMENTS

Disclaimer: License compliance is the publisher's and user's responsibility.
```

**`--json` 出力:**

```json
{
  "design": "community/fft-accel",
  "version": "1.0.0",
  "bitstream_type": "partial",
  "tool_requirements": [
    {
      "tool": "vivado",
      "min_version": "2024.1",
      "edition": "standard",
      "required": true,
      "note": "DFX flow (Partial Reconfiguration)"
    },
    {
      "tool": "f4pga",
      "required": false,
      "note": "open source alternative (PR support in progress)"
    }
  ],
  "check": {
    "tool": "vivado",
    "edition": "standard",
    "meets_requirements": true,
    "notes": [
      "vivado standard >= 2024.1 satisfies required tool",
      "DFX feature available in Vivado Standard edition"
    ]
  },
  "disclaimer": "FabricGate provides toolchain metadata only. License compliance is the publisher's and user's responsibility."
}
```

**Exit codes:**
- 0: Success (要件を満たす、または `--tool`/`--edition` 未指定で一覧表示のみ)
- 1: Design / version not found / `tool_requirements` が空（チェック対象なし）
- 2: Permission（private/access-controlled な namespace・design への 401 / 403）
- 3: DOES NOT MEET REQUIREMENTS (`--tool` / `--edition` 指定時のみ)
- 4: Network error / server 5xx

> 注: 「`tool_requirements` が空」は以前 exit 2 だったが、意味論標準で 2 は Permission に予約されたため 1（generic）へ正規化した（ADR-008）。

---

### 3.15 `fabricgate bridge`

ブラウザから LAN 上の Jupyter サーバー（PYNQ ボードなど）のカーネル API を使うための、ローカル中継サーバーを起動する。`127.0.0.1` だけで待ち受け、許可した Origin のページからの REST と WebSocket を `--target` へ中継する。Ctrl+C か SIGTERM まで動き続ける。レジストリには接続しない。

```
fabricgate bridge --target <url> [--token <token> | --password <password>] [--port <port>] [--allow-origin <origin>]... [--timeout <seconds>]
```

**Options:**

| Option | Env Var | Default | Description |
|---|---|---|---|
| `--target` | `FG_BRIDGE_TARGET` | （必須） | 中継先の Jupyter サーバー。`http://` か `https://` の URL で、ポートとベースパスを付けられる（例: `http://pynq.local:9090`）。URL 内の認証情報・クエリ・フラグメントは exit 3 |
| `--token` | `FG_BRIDGE_TOKEN` | （なし） | Jupyter のトークン。コマンドライン引数はプロセス一覧に出るため、環境変数を推奨 |
| `--password` | `FG_BRIDGE_PASSWORD` | （なし） | Jupyter のパスワード（パスワードログインのサーバー用）。環境変数を推奨。`--token` と同時に指定すると exit 3（環境変数で渡した値も含む） |
| `--port` | — | `0` | `127.0.0.1` の待ち受けポート。`0` は空いているポートを自動で選ぶ |
| `--allow-origin` | — | `https://fabricgate.dev` | 中継を許可するブラウザの Origin。複数回指定可能。指定すると既定値は含まれなくなる。`https://host[:port]` か、`http://localhost[:port]` / `http://127.0.0.1[:port]` だけを受け付ける。`*`・`null`・パス付き（末尾の `/` も）は exit 3 |
| `--timeout` | — | `30.0` | 中継先への接続と応答のタイムアウト（秒） |

**Behavior:**

待ち受けを始める前に、中継先へログイン（`--password` のとき）して `GET /api/kernels` が 200 を返すことを確かめる。

```
$ FG_BRIDGE_TOKEN=<token> fabricgate bridge --target http://pynq.local:9090

FabricGate bridge listening on http://127.0.0.1:43127
  Upstream:        http://pynq.local:9090
  Allowed origins: https://fabricgate.dev
  Pairing code:    ABCD-2345  (works once; enter it in the browser)
Press Ctrl+C to stop.
```

停止すると stderr に `Bridge stopped.` を出す。

**`--json` 出力（`fabricgate --json bridge ...`。起動時に 1 行）:**

```json
{"protocol": "fabricgate-bridge/v1", "url": "http://127.0.0.1:43127", "port": 43127, "target": "http://pynq.local:9090", "allowed_origins": ["https://fabricgate.dev"], "pairing_code": "ABCD-2345"}
```

**ローカルプロトコル（`fabricgate-bridge/v1`）:**

| Method | Path | 認証 | 説明 |
|---|---|---|---|
| GET | `/bridge/health` | なし | `{"ok": true, "protocol": "fabricgate-bridge/v1", "paired": <bool>}` |
| POST | `/bridge/pair` | ペアリングコード | `{"code": "ABCD-2345"}` を送ると `{"token": "..."}`（セッショントークン）を返す |
| POST | `/bridge/ws-ticket` | セッショントークン | `{"kernel_id": "<id>"}` を送ると `{"ticket": "...", "expires_in": 30}` を返す |
| GET, POST | `/api/kernels` | セッショントークン | カーネルの一覧と起動。POST の本文は無しか `{"name": "<kernel name>"}` だけ |
| GET, DELETE | `/api/kernels/<id>` | セッショントークン | カーネルの情報と終了 |
| POST | `/api/kernels/<id>/interrupt`, `/api/kernels/<id>/restart` | セッショントークン | カーネルの中断と再起動。本文は付けられない |
| GET（WebSocket） | `/api/kernels/<id>/channels?ticket=<ticket>[&session_id=<id>]` | チケット | カーネルのチャネル。ブラウザの WebSocket API は `Authorization` を付けられないため、チケットで認証する |

- `Host` と `Origin` の検査は、認証が「なし」のものも含めて全エンドポイントで行う
- セッショントークンは `Authorization: Bearer <token>` で送る
- 本文付きの要求には `Content-Type: application/json`、POST には `Content-Length` が要る（本文が無い場合は `0`）
- 1 接続で 1 要求だけを処理する（`Connection: close`）
- `/api/kernels` 以下の REST は中継先のステータスと本文をそのまま返す。ただし中継先の 401 / 403 / 3xx は 502 にする（ブラウザがセッショントークンの失効と取り違えないため）

ブリッジ自身のエラーは `{"error": "<code>", "message": "..."}` で返す:

| Status | `error` |
|---|---|
| 400 | `bad_request` |
| 401 | `unauthorized` |
| 403 | `forbidden_host`, `forbidden_origin`, `invalid_code`, `already_paired`, `pairing_locked`, `invalid_ticket` |
| 404 / 405 | `not_found` / `method_not_allowed` |
| 408 | `request_timeout` |
| 411 / 413 / 415 | `length_required` / `body_too_large` / `unsupported_media_type` |
| 426 | `upgrade_required`, `unsupported_websocket_version` |
| 431 | `headers_too_large` |
| 501 | `transfer_encoding_unsupported` |
| 502 | `upstream_unreachable`, `upstream_auth_failed` |
| 503 | `busy` |
| 504 | `upstream_timeout` |

**セキュリティモデル:**

- **待ち受け**: `127.0.0.1` 固定。変更するオプションは無い
- **Host**: `127.0.0.1:<port>` か `localhost:<port>` 以外は 403（DNS リバインディング対策）
- **Origin**: HTTP と WebSocket の両方で必須。許可リストと完全一致しなければ 403 で、CORS ヘッダーも返さない。`Access-Control-Allow-Origin` に `*` や `null` を返すことは無い
- **ペアリングコード**: 起動ごとに乱数で作り、1 回だけ使える。5 回間違えるとロックする。使用後やロック後にペアリングし直すには、ブリッジを再起動する。セッショントークンはブリッジの停止まで有効
- **チケット**: 1 回限りで、有効期間は 30 秒。発行時に指定したカーネル以外には使えない（別のカーネルに使っても消費される）
- **パス**: 上の表に無いパス（`/api/contents`・`/terminals`・`/files` など）は 404 で、中継先には送らない。パスはパーセントデコードせずに照合するため、`..` や `%2f` を含むものも 404 になる
- **上限**: ヘッダー 16 KiB、本文 64 KiB、同時接続 64、要求の受信 10 秒、中継先の REST 応答 4 MiB。WebSocket は 300 秒間どちらからも通信が無ければ閉じる。`Transfer-Encoding` は受け付けない
- **中継先の認証情報**: トークン・パスワード・Cookie は、ブラウザへの応答にもログ（`--verbose`）にも出さない。中継先のリダイレクトには従わず、環境変数のプロキシ設定も使わない。`https://` の証明書は検証する

> **注意:** ペアリングしたページは、中継先のカーネルで任意のコードを実行できる。パスの制限はブリッジが中継する API を絞るもので、カーネルの中で動くコードは制限しない。信頼するページの Origin だけを許可すること。`http://` の中継先とは平文で通信し、トークンやパスワードも平文で流れる。信頼できるネットワークで使うこと。

**Exit codes:**
- 0: Ctrl+C / SIGTERM による正常な停止
- 3: Invalid（不正な `--target` / `--port` / `--allow-origin` / `--timeout` / 認証情報の値、`--token` と `--password` の同時指定）
- 4: 中継先に接続できない / 中継先が認証情報を拒否した / 中継先が `/api/kernels` に 200 を返さない / ローカルポートで待ち受けできない

> 注: `--target` の省略や、数値でない `--port` / `--timeout` は Click の usage error（exit 2）になる。中継先による認証の拒否は、レジストリの権限エラーではないため 2 ではなく 4 になる。

---

## 4. Local Cache Structure

```
~/.fabricgate/
  credentials.json              # Auth token fallback (0600, no keychain env only)
  cache/                        # --cache-dir / FG_CACHE_DIR
    index.json                  # pull の記録（name / version / platform / 出力先 / digest）。`fabricgate list` が表示する
    blobs/
      sha256/
        <64-hex>                # アーティファクトの実体。ファイル名はその sha256
```

キャッシュはアーティファクトの内容（sha256）で引くので、同じ内容は版をまたいで 1 つだけ保存される。容量の上限や自動削除は無い。不要になったら `cache/blobs/` を消してよい（次の pull でダウンロードし直す）。

## 5. 3層アーキテクチャ

CLI / SDK は以下の3層で構成する。将来的にコアロジックの他言語実装、SDK 提供言語の追加、CLI 配布方式の変更に対応するための設計。

```
┌──────────────┐   ┌──────────────┐
│  CLI (Click) │   │  SDK (Python) │   ...将来: SDK (Rust), SDK (Go)
│  fabricgate pull ... │   │  fg.pull()    │
└──────┬───────┘   └──────┬────────┘
       │                  │
  ユーザー入力の解釈        Python API の型付け
  出力整形 (rich)          戻り値の構造化
       │                  │
       ▼                  ▼
┌─────────────────────────────┐
│         Client Logic        │   ...将来: Rust で再実装も可
│  fabricgate.client          │
│                             │
│  RegistryClient  (HTTP通信)  │
│  Cache           (ローカル)   │
│  Validator       (SHA256検証) │
│  Resolver        (platform解決)│
│  Publisher       (push組立)   │
└─────────────────────────────┘
```

### 5.1 境界ルール

| ルール | 詳細 |
|---|---|
| **Client は CLI/SDK を知らない** | Click, rich への依存なし。戻り値は Pydantic モデルまたはプリミティブ |
| **Client は models に依存する** | `fabricgate.models` は共通基盤 |
| **CLI は Client を呼ぶだけ** | ビジネスロジックを持たない。入力パース → Client 呼び出し → 出力整形 |
| **SDK は Client を呼ぶだけ** | 薄いラッパー。型付け + docstring が主な仕事 |
| **Client の進捗通知はコールバック** | `on_progress(label, bytes_received, total_bytes)` を Client(`puller.pull_design`)に渡す。CLI は stderr が端末のときだけ rich のプログレスバーを stderr に出す。SDK はユーザー定義 or None |

### 5.2 Client モジュール (`fabricgate.client`)

| モジュール | 責務 |
|---|---|
| `registry_client.py` | Registry API への HTTP 通信 (httpx2)。全 API エンドポイントのメソッド |
| `cache.py` | ローカルキャッシュの読み書き。pull の記録（index.json）と、sha256 で引くアーティファクトの実体（blobs/）。ヒット時もハッシュを取り直して照合する |
| `validator.py` | SHA-256 ダイジェスト検証。Design Index ↔ Platform Manifest ↔ Artifact の整合性チェック |
| `resolver.py` | プラットフォーム解決ロジック。Design Index から platform を選択 |
| `publisher.py` | push 用のパッケージ組立。ディレクトリ走査 → バリデーション → multipart 構築 |
| `auth.py` | 認証情報の読み書き (`~/.fabricgate/credentials.json`) |
| `config.py` | 設定ファイルの読み込み (`~/.fabricgate/config.yaml`) + 環境変数マージ |

**依存関係:** Client → models, httpx2, pyyaml, pydantic-settings
**依存しない:** Click, rich, FastAPI, SQLAlchemy

### 5.3 CLI ラッパー (`fabricgate.cli`)

```python
# cli/commands/pull.py の概要
import click
from rich.progress import Progress
from fabricgate.cli.exit_codes import sdk_errors
from fabricgate.sdk import api as sdk_api

@click.command()
@click.argument("design_ref")
@click.option("--platform", default=None)
@click.option("--no-cache", is_flag=True)
@click.pass_obj
def pull(obj, design_ref: str, platform: str | None, no_cache: bool) -> None:
    # SDK を呼ぶ。SDKError は sdk_errors() が終了コードに変える
    # 進捗表示は CLI の責務(成果物ごとに 1 本のバー。stderr が端末でなければ出さない)
    with sdk_errors(), Progress(...) as progress:
        tasks = {}

        def on_progress(label, received, total):
            if label not in tasks:
                tasks[label] = progress.add_task(label, total=total)
            progress.update(tasks[label], completed=received, total=total)

        result = sdk_api.pull(
            design_ref,
            platform=platform,
            registry=obj["registry"],
            cache_dir=None if no_cache else obj["cache_dir"],
            on_progress=on_progress,
        )
    click.echo(f"Saved to {result.path}" + (" (from cache)" if result.cached else ""))
```

**役割:** 入力パース (Click) → SDK 呼び出し → 出力整形。ロジックなし。

### 5.4 SDK ラッパー (`fabricgate.sdk`)

```python
# sdk/designs/pull.py の概要(fabricgate.sdk.api から再エクスポート)
from collections.abc import Callable
from pathlib import Path
from fabricgate.client import puller
from fabricgate.client.registry_client import RegistryClient
from fabricgate.models.cli import PullResult
from fabricgate.sdk._helpers import _parse_design_ref, _registry_errors

def pull(
    design_ref: str,
    *,
    platform: str | None = None,
    registry: str = "https://registry.fabricgate.dev/api/v1",
    cache_dir: str | Path | None = None,
    on_progress: Callable[[str, int, int | None], None] | None = None,
) -> PullResult:
    """Download a platform-specific build of a design.

    With *cache_dir*, artifacts are taken from that cache when their pinned
    sha256 is there. Without it, no cache is read or written.

    *on_progress* is called as ``on_progress(label, bytes_received, total_bytes)``
    while artifacts are fetched.
    """
    namespace, design, version = _parse_design_ref(design_ref)
    # Client の例外は _registry_errors() などで SDKError に変える
    with _registry_errors(), RegistryClient(base_url=registry) as client:
        # platform 解決・ダウンロード・digest 検証・キャッシュの読み書き・進捗通知は Client が行う
        outcome = puller.pull_design(
            client, namespace, design, version,
            platform=platform, cache_dir=cache_dir, on_progress=on_progress,
        )
    return PullResult(path=outcome.path, artifacts=outcome.artifacts, cached=outcome.cached, ...)
```

**役割:** デフォルト値設定 + 型保証 + docstring。Client と同じ引数構成だが、ユーザーフレンドリーなインターフェースを提供。

### 5.5 使用例

```python
import fabricgate

# Pull (returns PullResult with local path)
result = fabricgate.pull("fabricgate/blink:1.0.0", platform="zcu104/pynq")
print(result.path)       # ./blink-1.0.0/
print(result.artifacts)  # ['blink.bit', 'blink.hwh']

# Search
results = fabricgate.search("dma", platform="zcu104/pynq")
for r in results:
    print(f"{r.name}:{r.version} — {r.summary}")

# Info
info = fabricgate.info("fabricgate/blink:1.0.0")
print(info.platforms)  # ['zcu104/pynq', 'zcu104/linux-fpgamgr']

# Verify
ok = fabricgate.verify("./blink-1.0.0/")
assert ok

# PYNQ integration
from pynq import Overlay
result = fabricgate.pull("xilinx/axi-dma-demo:2.0.1", platform="zcu104/pynq")
ol = Overlay(f"{result.path}/design.bit")
```

## 6. Implementation Notes

### 6.1 Tech Stack

- **Language**: Python ≥ 3.11
- **CLI framework**: Click (CLI ラッパーのみ)
- **HTTP client**: httpx2 (Core 内 RegistryClient)
- **Progress/Output**: rich (CLI ラッパーのみ)
- **Package**: `fabricgate` on PyPI
- **Entry point**: `fabricgate` console script (alias: `fgate`)

### 6.2 Config File

`~/.fabricgate/config.yaml` (optional):

```yaml
registry: https://registry.fabricgate.dev/api/v1
platform: zcu104/pynq           # default platform
cache_dir: ~/.fabricgate/cache
```
