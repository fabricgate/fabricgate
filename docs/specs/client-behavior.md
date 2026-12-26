# Client Behavior & Wire Conventions

Version: 1.0.0-draft
Date: 2026-06-28
Parent: [registry-api.md](./registry-api.md)

---

## 1. 概要

本書は、新しい言語の SDK が fabricgate クライアントを**忠実に再実装**するための、言語中立な仕様である。対象は 2 つ:

- **Wire 契約** — registry と相互運用するために守らねばならない規約（multipart 命名・content-type・digest 形式・push/pull のワイヤ）。
- **Client 挙動** — 一貫した UX のためにクライアントが行うべき処理（platform/version 解決・依存解決と順序・shell 自動取得・検証）。

データ形状は G1 の JSON Schema（[`docs/contracts/schemas/`](../contracts/schemas/)）を、HTTP endpoint は [registry-api.md](./registry-api.md) を正とする。本書はそれらに跨る規約と、従来コードにのみ存在した未文書アルゴリズムの **canonical**（正本）であり、挙動・規約が他文書と矛盾する場合は本書を優先する。

各規定には現実装のファイルと関数を参考として併記する（保守時の追跡用。`src/fabricgate/` 配下）。行番号はコードの変更ですぐにずれるため書かない。

### 1.1 規範レベル（RFC-2119）

キーワード **MUST / MUST NOT / SHOULD / SHOULD NOT / MAY** は [RFC 2119](https://www.rfc-editor.org/rfc/rfc2119) に従う。各節に規範レベルを付す:

| レベル | 対象 | 意味 |
|--------|------|------|
| **MUST（wire 契約）** | §2 識別子, §3 push wire, §7.1 semver 構文 | registry が強制。相互運用に必須 |
| **SHOULD（client 挙動）** | §6 platform 解決, §7.2 version 選択, §8 依存, §9 shell, §10 検証 | cross-SDK 一貫性。等価 UX に必要 |
| **参考（非規範）** | §5 サーバ内部, §11 cache, §12 出力 | SDK は独自実装してよい |

---

## 2. アドレッシングと識別子（MUST）

### 2.1 Design 参照

デザインは `namespace/design:version` で参照する（例: `fabricgate/blink:1.0.0`）。`:version` は**厳密な semver** であり、エイリアス（`latest` 等）は wire レベルでは定義しない（「最新」選択は §7.2 を参照）。

### 2.2 識別子フォーマット

| 識別子 | 正規表現 / 形式 | 出典 |
|--------|----------------|------|
| `SemVer` | `^(0\|[1-9][0-9]*)\.(0\|[1-9][0-9]*)\.(0\|[1-9][0-9]*)$` | `models/common.py` |
| `DesignName` | `namespace/design`（各セグメントは小文字英数とハイフン等） | `models/common.py` |
| `PlatformId` | `{board_id}/{runtime}`（例 `zcu104/pynq`） | `models/common.py` |
| `NamespaceName` | 小文字英数で始まり、英数・ハイフン | `models/common.py` |

各識別子の厳密な制約は G1 schema（`design-index.schema.json` 等）の `$defs` を正とする。

### 2.3 Digest 形式

コンテンツダイジェストは **`sha256:<64 桁小文字 hex>`**（正規表現 `^sha256:[0-9a-f]{64}$`、`models/common.py` `SHA256Digest`）。

> **注意**: multipart のアーティファクト検証フィールド（§3）およびクライアント/サーバの digest 照合（§10）では、`sha256:` プレフィックスを除いた **hex 部分のみ**を用いる場面がある。Design Index / Manifest 内の `digest` フィールドは `sha256:` 付きの完全形を用いる。

---

## 3. Push Wire（multipart/form-data）（MUST）

`fabricgate push` は 1 バージョンを 1 つの `multipart/form-data` リクエストでアップロードする。フィールド名は以下の規約に従わねばならない（パートの組み立ては `client/publisher.py` の `collect_artifacts`、サーバ分類は `registry/upload_validation.py` の `classify_part`）。

### 3.1 フィールド命名

| フィールド名 | 内容 | 必須 |
|--------------|------|------|
| `index` | Design Index（YAML または JSON） | 必須 |
| `readme` | README（Markdown） | 任意 |
| `platform:{board_id}/{runtime}:manifest` | その platform の Platform Manifest | platform ごとに必須 |
| `platform:{board_id}/{runtime}:artifact:{filename}` | manifest が参照するアーティファクト本体 | アーティファクトごと |
| `platform:{board_id}/{runtime}:artifact-url:{filename}` | アーティファクトの取得元 `https` URL（text part、UTF-8、前後空白は trim） | `push --artifact-url` 指定分 |
| `platform:{board_id}/{runtime}:attestation:{bundle}` | その platform の manifest に署名した cosign bundle（inline で送る。サーバは `artifacts/{bundle}` で配信） | 任意（manifest に `attestation` があり bundle ファイルがあるとき `fabricgate push` が送る） |

`{board_id}/{runtime}` は `PlatformId`、`{filename}` は manifest の `artifacts[].file`、`{bundle}` は manifest の `attestation.bundle`（[platform-manifest-schema.md](./platform-manifest-schema.md) §7.5）。

分類規則: `index` / `readme` は完全一致。`platform:` で始まるパートは、`platform:{board_id}/{runtime}:` の**直後の kind** で分類する（`PlatformId` は `:` を含まないので、kind は `:` で区切った 3 つ目の要素）:

- platform ID の後ろが `manifest` だけ → manifest
- `artifact:` に続く残り全体が `{filename}` → artifact
- `artifact-url:` に続く残り全体が `{filename}` → artifact-url
- `attestation:` に続く残り全体が `{bundle}` → attestation

kind より後ろ（ファイル名の部分）は分類に使わず、名前の末尾（`:manifest`）や部分文字列（`:artifact:`）でも判定しない。たとえば `platform:{board_id}/{runtime}:artifact:manifest` は `manifest` という名前のアーティファクトであり、manifest ではない。ファイル名の部分が `:artifact:` などを含んでいても kind は変わらない（`fabricgate` クライアントは `:` を含むファイル名を送らない。§10.3）。どれにも当たらないパートは `unknown` であり、サーバはそれを含むリクエストを `400` で拒否する（そのパートを無視して処理を続けることはしない）。

Add Platform（`POST .../versions/{version}/platforms/{board_id}/{runtime}`）は platform を path で受けるので、パート名から `platform:{board_id}/{runtime}:` を除いた形を使う: `manifest`、`artifact:{filename}`、`artifact-url:{filename}`、`attestation:{bundle}`。kind の読み方と、どれにも当たらないパートを含むリクエストを `400` で拒否することは上と同じ（エンドポイントは [OpenAPI](../contracts/openapi.yaml) の Add Platform を参照）。`fabricgate push --add-platform`（SDK は `push(add_platforms=...)`）がこのエンドポイントを使い、1 プラットフォームにつき 1 リクエストを送る（[cli-specification §3.2](./cli-specification.md)）。

同一 `{filename}` について `artifact:` と `artifact-url:` を**両方送ってはならない（MUST NOT）**（サーバは `400 INVALID_REQUEST`）。
URL 指定分は `/uploads` の ticket も要求しない。1 つの manifest 内で file ごとに upload / URL を混在させてよい
（例: `.bit` は URL、`.hwh` はアップロード）。クライアントは `https` スキームのみ事前検証し、ホスト allow-list
（既定: `github.com`, `raw.githubusercontent.com`, `release-assets.githubusercontent.com`, `objects.githubusercontent.com`,
`files.pythonhosted.org`）・userinfo 禁止・2048 文字上限・リダイレクト先/private アドレス検査・取得サイズ上限
（既定 512 MiB → `413 PAYLOAD_TOO_LARGE`）はサーバに委ねる。外部参照バイトは namespace ストレージ quota に計上されない。

### 3.2 Content-Type 許可リスト（`registry/upload_validation.py`）

| カテゴリ | 許可 content-type |
|----------|-------------------|
| index / manifest | `application/x-yaml`, `application/json`, `text/yaml` |
| readme | `text/markdown`, `text/plain` |
| artifact | `application/octet-stream`（欠落時は octet-stream 扱い） |
| attestation | `application/octet-stream`, `application/json`（欠落時は octet-stream 扱い。`fabricgate push` は `application/octet-stream` で送る: `client/registry_client.py` の `_part_content_type`） |

> index と manifest は別定数（`ALLOWED_INDEX_TYPES` / `ALLOWED_MANIFEST_TYPES`）だが現在は同値。

### 3.3 サイズ上限（`registry/upload_validation.py`）

| 制限 | 値 |
|------|----|
| アーティファクト 1 件 | 256 MB |
| attestation bundle 1 件 | 1 MB |
| README | 1 MB |
| Design Index（`index`） | 16 KiB |
| Platform Manifest 1 件（`manifest`） | 16 KiB |
| リクエスト総量 | 512 MB |
| パート数 | 64 |

`fabricgate push`（および SDK の `push()`）はアーティファクトをオブジェクトストレージへアップロードする前に、送信する README（1 MB）、Design Index（`index`、16 KiB。`--add-platform` では `index` を送らないため対象外）、および各 Platform Manifest（`manifest`、16 KiB）のバイト長をローカルで検査し、上限を超える場合は何も送信せずエラー（exit 3）にする（`client/publisher.py` の `collect_artifacts` / `promote_platforms`）。

### 3.4 サーバ側検証

サーバは各アーティファクトの本体 bytes の SHA-256（hex）を計算し、対応する manifest の `sha256` フィールドと照合する。不一致はアップロードを拒否する（`registry/routers/designs/versions.py`）。`artifact-url` 指定分は publish 時に URL を 1 回取得して同様に照合し（不一致は `400 DIGEST_MISMATCH`）、以後 download endpoint はその URL へ `307` を返す。version / design detail の `artifacts[].source` は `"registry"` | `"external"` で保管元を示す。サーバは `form.multi_items()` を走査し、各パートを分類して処理する（最初の一致を採用）。

---

## 4. Pull Wire（MUST）

クライアントは **registry HTTP API 経由**でバージョン詳細・Platform Manifest・アーティファクトを取得する（endpoint は [registry-api.md](./registry-api.md) を正とする）。

- アーティファクト本体は **API またはサーバが発行する presigned URL 経由**で取得する。
- **クライアントはサーバのオブジェクトストレージキーを構築してはならない（MUST NOT）。** サーバのキー構成は内部実装（§5）であり、SDK の関与対象外である。

---

## 5. サーバ内 content addressing（内部・非規範）

> この節は registry の内部実装であり、**SDK は関与しない**（pull は §4 の API 経由）。todo にある「CAS キー」はこのサーバ側キーを指し、§11 のローカルキャッシュ layout とは**別物**である点に注意。

registry はアーティファクトをコンテンツアドレスで保存する。S3 オブジェクトキーは `cas/{sha256[:2]}/{sha256}/{filename}`（`registry/services/artifact_service.py` の `make_artifact_s3_key`。`sha256` は 64 桁 hex、`filename` にパス区切りを含めない）。同一内容（同一 SHA-256）は同一キー＝一度だけ保存される（dedup）。Manifest は `manifests/{ns}/{design}/{ver}/{board_id}/{runtime}/manifest.json`（`registry/services/dependency_service.py`）に保存される（CAS ではない）。

---

## 6. Platform 解決（SHOULD）

Design Index の `platforms[]` から対象 platform を選ぶ（`client/resolver.py` `resolve_platform` / `resolve_platform_detailed`）:

1. `--platform`（または `FG_PLATFORM`）が指定されている場合 → **2 段解決**を行う:
   1. **完全一致**（最優先）: `entry.platform` と完全一致するものがあればそれを選ぶ。挙動は従来どおり不変。
   2. **ファミリフォールバック**（miss 時のみ）: 指定が `board_id/runtime` 形式で `board_id` が `generic-` で始まらない場合、Board DB（`board-db-schema.md`）で `board_id → device_family` を引き、`generic-{device_family}/{runtime}` と完全一致する entry を再探索する。ヒットすれば選択し、**由来（元の指定 platform）を利用者へ明示する**（CLI 表示は `cli-specification.md` §3.1 参照）。Board DB に無い board_id はフォールバックせず 3. へ。
   3. それでも一致が無ければエラー（利用可能 platform 一覧付き）。
2. 指定が無く、`platforms` が **1 件のみ**の場合 → その 1 件を自動選択する（フォールバック非適用・不変）。
3. 指定が無く、**複数**ある場合 → エラー（曖昧）。CLI は候補一覧を提示し、`--platform` または `FG_PLATFORM` を要求する（`cli-specification.md` 参照）。

ファミリフォールバックは**加算的変更**である: 完全一致が存在するケースの挙動は不変で、従来エラーだったケースの一部（Board DB 登録済み実ボード指定 × `generic-{device_family}` entry あり）を成功に変えるのみ。解決不能時の失敗分類（exit code）も従来どおり不変（`UNRESOLVABLE` 系）。設計判断の経緯は 本節 を参照。

---

## 7. Version / Semver 解決

### 7.1 制約構文（MUST）

依存の version 制約は次の構文で表される（`client`/`registry` 双方が同一に解釈せねばならない。`registry/services/dependency_service.py` の `match_version_constraint`）:

| 構文 | 意味 |
|------|------|
| `*` | 任意のバージョン |
| `^X.Y.Z` | 同一 major、かつ `≥ X.Y.Z` |
| `~X.Y.Z` | 同一 major.minor、かつ `≥ X.Y.Z` |
| `X.Y.Z` | 厳密一致 |

> `^0.y.z` は同一 major（= 0）であれば許可する簡易仕様であり、npm/Cargo の `^0.y.z`（同一 minor に限定）とは**意図的に異なる**（`match_version_constraint` のコメント参照）。

### 7.2 最良バージョン選択（SHOULD）

制約集合に対する「最良」バージョンは、**yank されていない**候補のうち、全制約を満たし、かつ semver を数値タプルとして**降順**で最も高いものとする（`dependency_service.py` の `resolve_best_version`。満たすものが無ければ解決失敗）。

### 7.3 「最新」の選択（SHOULD）

`namespace/design:version` の `:version` は厳密指定であり、wire レベルに `latest` エイリアスは無い。クライアントが「最新版」を提示する場合は、API で全バージョンを取得し、§7.2 と同じ規則（yank 除外・semver 降順最高）で選ぶべきである。

---

## 8. 依存解決と Topological 順序（SHOULD）

Platform Manifest の `dependencies[]`（および partial の shell、§9）を再帰的に解決する。サーバは `GET .../platforms/{board_id}/{runtime}/dependencies?include_optional={bool}` で**解決済みの平坦リスト**を返す（`registry/routers/designs/platforms.py`、アルゴリズムは `dependency_service.py`）。

クライアントの責務:

- サーバが返す依存リストは**topological 順（依存が依存元より先）**に整列済みである。クライアントはこの順に**逐次ダウンロードすべき**であり、独自の topological sort は不要（依存のループは `client/puller.py` の `_fetch_dependencies`、呼び出し元は `pull_design`）。
- 各依存は `target/deps/{namespace}/{design}/{version}/{board_id}/{runtime}/` に展開する（`puller.py` の `_fetch_dependencies`）。namespace・design・version・board_id・runtime をそれぞれ別のディレクトリ階層にし、各セグメントの形式（`DesignName`・`SemVer`・`PlatformId`）を検証する。ハイフン連結による衝突（`a-b/c` と `a/b-c`）を防ぐとともに、同一デザインの同一バージョンを複数の platform（例: `board-a/pynq` と `board-b/pynq`）向けに同時解決した場合でも manifest と成果物が上書き・混在しないようにするため。

サーバ側解決の保証（再実装の参考）:

- 再帰 DFS ＋ 制約累積。解決の単位は design と platform の組で、同一デザインの同一 platform を複数経路で参照した場合は制約を合流（diamond）する。別の platform で参照した場合は platform ごとに別のエントリとして解決する（応答に同じ `name` が platform 違いで並ぶ）。制約強化で最良バージョンが変われば再解決し、元のバージョンだけが必要とした依存は返さない（`dependency_service.py`）。
- **循環依存**は検出時に `CIRCULAR_DEPENDENCY` エラー。platform を問わず名前で判定する（あるデザインの下に同じデザインが別の platform で現れても循環）（`dependency_service.py`）。
- 上限: 深さ **10**、総ノード **200**（超過はエラー）。

---

## 9. Shell 自動取得（SHOULD）

partial bitstream には静的 shell が必要であり、クライアントは shell を自動取得すべきである（`client/puller.py` の `_fetch_shell`）。リファレンス実装は shell endpoint（`client.get_shell`）を呼び、registry が partial デザインには shell を返し、partial でない / full bitstream には `404` または `422`（`NOT_A_PARTIAL`）を返す → クライアントは no-op として扱う（クライアント側で `bitstream_type` を判定せず、サーバが gate する）:

- shell は `target/shell/{namespace}/{design}/{version}/` に展開する（理由は §8 の依存の展開先と同じ）。
- `--no-shell` が指定された場合はスキップする（partial を shell 無しで取得）。
- shell のアーティファクトも §10 の digest 検証の対象。

shell 依存の宣言形式（`name`/`version`/`board_id`/`runtime` 等）は [platform-manifest-schema.md](./platform-manifest-schema.md) と `platform-manifest.schema.json` を正とする。

---

## 10. 検証（SHOULD: digest / MAY: attestation）

### 10.1 Digest 検証（SHOULD、既定 on）

各アーティファクトをダウンロードした後、その SHA-256（hex）を対応する manifest の `sha256` と照合せねばならない。不一致は整合性エラー（`IntegrityError`）として中断すべきである（`client/puller.py` の `_write_verified`〔hex 比較。`_download_artifacts` から呼ぶ〕。`client/validator.py` の `verify_artifact` も hex を比較する）。なお `verify_digest`（`validator.py`）は `sha256:` 付き完全形を扱う別関数である（§2.3 の 2 形式の区別に対応）。root・依存・shell の全アーティファクトに適用する。既定で有効（opt-out 可）。

マニフェスト自体も、書き込む前に照合する（`client/puller.py` `_fetch_manifest`）:

- root・依存・shell の各マニフェストの `design_ref` と `runtime` は、要求した ref と runtime（依存・shell ではサーバーが解決したもの）と一致しなければならない。署名検証の有無を問わない。digest 検証を opt-out したときは照合しない（push は manifest の `design_ref` と公開する版の一致を検査してこなかったため、食い違う既存版がある）。`board` は照合しない（§10.2 と同じ理由）。
- root マニフェストの SHA-256 は、選んだ platform の `digest` と一致しなければならない。digest 検証を opt-out したときは照合しない（index の digest を照合する前に公開された版では、古い digest が残っていることがあるため）。cache index の `digest` には、受け取ったマニフェストの値を記録する。

### 10.2 Attestation 検証（MAY、opt-in）

署名検証は任意機能である（`--verify-attestation`、`client/puller.py` `_verify_manifest_attestation`）:

- 署名の対象は各プラットフォームの `manifest.yaml` である。Manifest の `attestation.bundle` は `cosign sign-blob manifest.yaml --bundle <bundle>` で作られた Sigstore bundle を指す（`platform-manifest-schema.md` §7.5）。
- ルート・依存・shell の各マニフェストについて、マニフェストを取得した直後に bundle を `artifacts/{bundle}` から取得し、`cosign verify-blob --bundle <bundle> <署名者> -- manifest.yaml` を実行する（パスは絶対パス。`--` の後に置くので、`-` で始まるパスもフラグと解釈されない）。検証はアーティファクトのダウンロードより前に行い、失敗したらアーティファクトを 1 つも書き込まない。
- アーティファクトはマニフェストの sha256 で照合される（§10.1）ため、マニフェストの署名でプラットフォームの全アーティファクトが保証される。
- 署名者は鍵（cosign `--key`）か、keyless の証明書 ID と OIDC issuer（cosign `--certificate-identity` / `--certificate-oidc-issuer`）で指定し、必須とする。
- `attestation` を宣言していないマニフェストは検証失敗とする（opt-in した利用者に未検証のまま通さない）。
- マニフェストの `design_ref` と `runtime` は、要求した ref（依存・shell ではサーバーが解決した ref）と一致しなければならない。`board` は platform ID の board と一致しない正当なケースがあるため照合しない。
- どの依存と shell を取得するかはサーバーが決めるので、それが署名済みの宣言どおりかも照合する。同じ署名者が署名した別のマニフェスト（旧版や別 design）への差し替えを防ぐため。ルート・依存・shell のマニフェストをすべて取得・検証してから照合し、通った後でアーティファクトをダウンロードする（失敗したらアーティファクトを 1 つも書き込まない）:
  - shell: ルートの `shell_dependency` と名前・バージョン（`=` を除く）が一致し、shell マニフェストが固定された `sha256` のアーティファクトを持つこと。ルートが shell を固定しているのにサーバーが shell を返さない場合、固定していないのに返した場合も失敗とする。
  - 依存: ルートの `dependencies` から始め、宣言の名前・制約・platform(省略時はルートの platform。サーバーの解決と同じく、宣言元の platform ではない)を満たす依存を受け入れ、受け入れた依存の宣言も加えていく。解決キーは `(name, platform)` であり、同一 design が異なる platform 向けに返された場合はそれぞれ独立して受け入れ、同じ `(name, platform)` が 2 つ以上返された場合は失敗とする。最後まで受け入れられない依存があれば失敗とする（サーバーの順序と `required_by` は信用しない）。受け入れた宣言のうち optional でないものが対応する platform で欠けている場合、取得したバージョンが制約を満たさない場合も失敗とする。
  - `--deps-only` でも、宣言を得るためにルートマニフェストを取得して署名を検証する（ルートはディスクに書かない）。`--no-deps` / `--no-shell` で取得しないものは照合しない。
- digest 検証（§10.1）を無効にした pull では使えない。署名はマニフェストだけを保証し、アーティファクトとの結び付きは digest に依存するため。
- レジストリは bundle ファイルを `artifacts/{bundle}` で配信できなければならない。配信されない場合、bundle の取得が失敗し pull はエラーになる。
- `cosign` バイナリが PATH に必要。未導入は INFRA、検証失敗・タイムアウトは INVALID。
- 公開の Rekor 以外の transparency log（独自の trusted root）は未対応。

### 10.3 ファイル名と出力先への書き込み（SHOULD）

- マニフェストのアーティファクト名と `attestation.bundle` は 1 つのファイル名でなければならない（`/`・`\`・`:` を含まず、空でなく、`.` や空白で終わらず、制御文字を含まない。`.`・`..` も拒否される）。Windows では `D:a` が別ドライブのカレントディレクトリを指し、`a::$DATA`・`a.`・`a ` が `a` と同じファイルになるため。
- `manifest.yaml` / `manifest.yml` / `manifest.json` / `deps` / `shell` は予約名とする。予約名を使うマニフェストと、同じ名前を 2 回使うマニフェスト（大文字小文字は区別しない）は `IntegrityError` で中断する。どちらも pull 先で manifest・他のファイル・`deps/`・`shell/` を上書きするため。push も同じマニフェストを拒否する。
- pull は出力先の中の一時ディレクトリにマニフェスト・bundle・アーティファクトを書き、すべての検証（digest・attestation・宣言の照合）が通ってから 1 ファイルずつ `os.replace` で出力先へ移す。検証に失敗した pull は出力先にファイルを残さず、以前の pull のファイルも変えない（移動の途中でファイルシステムのエラーが起きた場合は、一部だけ置き換わることがある）。出力先にあるファイルのシンボリックリンクは辿らずに置き換える。出力先の外へ通じるディレクトリのシンボリックリンク（`deps/` など）があれば、何も移さずに `IntegrityError` で中断する。

---

## 11. ローカルキャッシュ layout（参考・非規範）

> SDK は独自のキャッシュ実装を採ってよい。以下は fabricgate リファレンスクライアントの実装（`client/cache.py`）。

- ルート: `~/.fabricgate/cache/`（`--cache-dir` / `FG_CACHE_DIR`）。
- インデックス: `index.json`（`CacheIndex` = `CacheEntry[]`。各 entry: `name` / `version` / `platform` / `path` / `pulled_at` / `digest`。`digest` は受け取ったマニフェストの SHA-256）。更新（読み込み→変更→書き込み）は `index.lock` の排他ロック下で行う。pull の記録で、`path` は pull の出力先。`fabricgate list` が表示する。キャッシュヒットの判定には使わない。
- アーティファクトの実体: `blobs/sha256/<64-hex>`。ファイル名はその内容の sha256（§5 のサーバ CAS と同じ考え方で、人間可読ではない）。
- ヒット: マニフェストのアーティファクト `sha256` と同名の blob があり、読み出した内容の sha256 が一致する場合。一致しなければ blob を削除してダウンロードする。マニフェストと署名（`--verify-attestation`）は毎回 registry から取得して検証する。
- blob は一時ファイルに書いてから rename する。blob の読み書きの失敗は警告に留め、pull は続ける。
- `--no-cache`（SDK では `cache_dir=None`）のときは読みも書きもしない。

---

## 12. Pull 出力レイアウト（参考・非規範）

`fabricgate pull` の出力ディレクトリ構成（リファレンス実装）:

```
target/
  <root artifacts>
  deps/
    {namespace}/{design}/{version}/{board_id}/{runtime}/   # 依存ごと（§8）
  shell/
    {namespace}/{design}/{version}/                        # partial の shell（§9）
```

SDK は独自の配置を採ってよい。

---

## 13. 既知の制約

Design Index・各 Platform Manifest・Board DB ファイルの **top-level（最上位）オブジェクトは未知キーを拒否しない**（公開 JSON Schema に `additionalProperties` を設定していない＝Pydantic モデルの `extra="ignore"` を忠実に反映）。したがって SDK は、これらの**最上位**で未知キー（typo 等）が検証エラーになると**仮定してはならない（MUST NOT）**。一方、ネストされたサブモデル（`PlatformEntry`・`ArtifactRef` 等）は strict（未知キー拒否）である。G1（[wire 形式 JSON Schema](../contracts/schemas/)）由来の性質。

---

## 14. Client API boundary（in-Python 契約）

pull/push のオーケストレーション（`client/puller.py`、`sdk/designs/push.py`）が依存する
client メソッドの最小契約は `typing.Protocol` の **`RegistryClientProtocol`**
（`client/registry_client.py`）として定義される。`pull_design` 等のシームはこの Protocol 型で
client を受けるため、適合する任意実装（テスト fake、将来の native/PyO3 client）が drop-in できる。

契約メソッド（シグネチャは `RegistryClient` と一致）: `get_version` / `get_dependencies` /
`get_shell` / `get_platform_manifest_bytes` / `download_artifact` /
**`create_artifact_uploads` / `upload_artifact`** / `publish_version` /
`get_namespace_quota`。実装は HTTP エラー時に `RegistryError`、transport 失敗時に
`NetworkError` を §10 / §3 のフィールド契約どおりに raise しなければならない（MUST）。

> **`create_artifact_uploads` / `upload_artifact` は 2026-09-03 に追加**。push は
> アーティファクトを registry API ではなくオブジェクトストレージへ直接 PUT する
> （Cloud Run が 32MiB でリクエストを打ち切るため。[registry-api.md](./registry-api.md)
> §`/uploads`）。`upload_artifact` はレジストリではなくストレージへの HTTP なので、
> エラーは XML であり、実装はそれを `NetworkError` に翻訳する（MUST）。
> ticket の `url` が `None` のときは**アップロードしない**（内容が保存済みという意味）。

`RegistryClient.add_platform`（Add Platform、§3.1）はこの契約に含めない。使うのは
`push(add_platforms=...)` だけで、これを持たない適合実装でも pull と通常の push は動く。

> これは in-Python の境界型であり、registry HTTP API そのものの契約は [registry-api.md](./registry-api.md)、
> データ形状は G1 schema を正とする。`RegistryClient` の適合は CI（`mypy src` の静的表明＋
> `tests/unit/test_client_protocol.py`）で担保される。

---

## 15. Error kinds (client API boundary)

A client failure carries a language-neutral **failure kind** distilled from the
registry's HTTP status and wire error code. This classification is owned by the
core (`client/errors.py::FailureKind`, exposed as `RegistryError.kind`) so every
binding reads the same result rather than re-deriving it.

| kind | trigger |
|---|---|
| `PERMISSION` | HTTP 401 / 403 |
| `NOT_FOUND` | HTTP 404 |
| `UNRESOLVABLE` | HTTP 409 + wire code `DEPENDENCY_UNRESOLVABLE` |
| `SHELL_NOT_FOUND` | HTTP 409 or 422 + wire code `SHELL_NOT_FOUND` (the registry sends 422) |
| `INVALID` | HTTP 409 (other) / 400 / 413 / 415 / 422 (other) / 429 |
| `INFRA` | HTTP ≥ 500, or transport failure (`NetworkError`) |
| `GENERIC` | anything else |

A native reimplementation MUST classify identically. The terminal exit-code
mapping (kind → integer) is a CLI concern (ADR-008), not part of this contract.

---

## 16. 参考

- [registry-api.md](./registry-api.md) — HTTP endpoint・multipart 詳細
- [cli-specification.md](./cli-specification.md) — CLI UX・exit code
- [data-models.md](./data-models.md) — Pydantic モデル定義
- [design-index-schema.md](./design-index-schema.md) / [platform-manifest-schema.md](./platform-manifest-schema.md) / [board-db-schema.md](./board-db-schema.md)
- G1 機械可読スキーマ: [`docs/contracts/schemas/`](../contracts/schemas/)
- 実装出典: `client/{resolver,puller,cache,publisher,validator}.py`、`registry/services/{artifact_service,dependency_service}.py`、`registry/{upload_validation,routers/designs/versions}.py`、`models/common.py`
