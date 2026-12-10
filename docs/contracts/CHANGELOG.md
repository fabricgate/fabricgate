# API Contract Changelog

Sections are named after the `fabricgate` package release tag (`vX.Y.Z`) that
first shipped the change. Changes not yet in a tagged release are listed under
`[Unreleased]`.

That tag is the version of these contracts. The OpenAPI documents keep
`info.version` at `0.1.0`; it is not updated and carries no meaning.

## [Unreleased]

### Added

- `fabricgate push --add-platform <board_id>/<runtime>` (repeatable) adds platforms to the version the index names, which is already published, through Add Platform (`POST .../versions/{version}/platforms/{board_id}/{runtime}`), one request per platform in the order given (cli-specification.md §3.2). Only the named platforms are read and sent. The index, `README.md` and index-level fields are not sent, though `README.md` is still checked as a push checks it. A named platform missing from the index, or whose index entry has `speed_grade` (which the request cannot carry), is refused before anything is sent (exit 3); `--yes` with it is a usage error (exit 2). When a later platform fails, the message names the platforms already added. The SDK takes it as `fabricgate.push(add_platforms=[...])`, and `RegistryClient.add_platform()` sends one request; it is not part of `RegistryClientProtocol` (client-behavior.md §14). Additive only: a push without the option sends what it sent before.
- `fabricgate build --output <dir> --append` adds the platform it builds (from an HWH or `--npq`) to the `fabricgate-index.yaml` (or `.yml`) already in `<dir>`, taking the design name and version from that index: of the design questions, only the runtime of an HWH build is asked, so that one package can hold several boards and runtimes before `fabricgate push` (cli-specification.md §3.2b). The index's other fields and their order are kept; its YAML comments are not. With no index in `<dir>`, or one that already lists the platform, nothing is written (exit 1); an index that is not a valid Design Index, or is a symbolic link, is exit 3, and one that cannot be read is exit 4. `--append` without `--output`, or with `--namespace`, `--version` or `--tags`, is a usage error (exit 2). Additive only: a build without the option writes what it wrote before.
- `RegistryClient.batch_yank_versions()` / `batch_deprecate_versions()` send `POST .../designs/{design}/batch-yank` / `batch-deprecate`.
- New module `fabricgate.sdk.build`: `resolve_board_id()`, `interfaces_to_manifest()`, `make_manifest_stub()` and `make_index_stub()`, with the constants `BITSTREAM_FILE`, `HWH_FILE` and `HWH_RUNTIME`. They are the board resolution, the HWH interface mapping and the manifest and index stub generation of `fabricgate build`, which take no input from the terminal and print nothing; they were private functions of the command (`fabricgate.cli.commands.build._resolve_board_id` and so on, which are gone). The names are not exported from `fabricgate.sdk`. `fabricgate build` asks, writes and exits as before. No API or schema change.

### Changed

- **BREAKING (schema)**: Design Index `repository` and `docs` no longer accept a user name or password before the host (`https://user@example.com/`), an empty host (`https:///path`) or ASCII control characters anywhere. The pattern becomes `^https?://[^ \u0085\u00A0\u1680\u2000-\u200A\u2028\u2029\u202F\u205F\u3000\uFEFF/?#@\x00-\x1f\x7f]+([/?#][^ \u0085\u00A0\u1680\u2000-\u200A\u2028\u2029\u202F\u205F\u3000\uFEFF\x00-\x1f\x7f]*)?$`; an `@` in the path, query or fragment is still accepted. The whitespace refused is spelled out instead of `\s`, which covers different characters in pydantic (Rust `regex`, with U+0085 but not U+FEFF) and JavaScript (with U+FEFF but not U+0085): it is the union of the two, so the model and the schema refuse the same URLs in both. The escapes are `\uXXXX`, the ECMA-262 form that JSON Schema recommends for `pattern`; a PCRE-based validator does not read them. `fabricgate push` refuses such an index, and so does a registry that validates with this model. `fabricgate pull` ignores both fields, so versions published earlier still pull.
- **BREAKING (models)**: each of the Design Index `tags` rejects HTML markup and JavaScript, as `summary` already does (`author` is left as it is: `Name <email>` is a common form). So do these request fields, as namespace `description` already does: namespace `display_name` (create and update), `reason` (yank, batch yank, suspend) and `deprecation_message` (deprecate, batch deprecate). A value that was accepted before, such as a tag `<b>fast</b>` or a yank reason with `<a href=...>`, is now refused: `fabricgate push` exits 3 on such a tag before it sends anything, and a registry that validates with these models answers `422`. The JSON Schemas do not change, so a schema validator still accepts these values. The CLI and SDK send the yank and deprecate requests without these models, so such a reason or message is refused by the registry, not before sending. `fabricgate pull` does not check `tags`, so versions published earlier still pull.
- In every field checked for HTML markup and JavaScript, `summary`, `tags` and namespace `description` included, a few ordinary words are no longer refused before `=`: `online`, `once`, `only`, `ongoing`, `onto`, `onset`, `onward`, `onwards`, `onboard`, `onboarding`, `onsite`, `onscreen` and `onshore` (whole words, in any letter case), so text such as `online=false` is accepted. Any other `on` followed by two or more letters and `=` is still refused, `onclick=` and `ononline=` included.
- `fabricgate webhook create` (and the SDK's `webhook_create()`) refuses a URL with spaces or control characters with exit 3, before reading credentials. Before, tabs and newlines were dropped when the URL was checked, and the URL was sent as given.
- `fabricgate yank` / `fabricgate deprecate` (and the SDK's `yank()` / `deprecate()`) with two or more versions send one request, `POST .../designs/{design}/batch-yank` / `batch-deprecate`, instead of one request per version. The registry handles it in a single transaction, so a failure leaves every version as it was and the error no longer ends with `(... were yanked before this error)`. A version the registry reports as `skipped` is left as it was: its state is read back with `GET .../versions/{version}`, the text output shows `- skipped`, and its result has `status: "skipped"`. If that read fails, the error names the versions the request changed. With two or more versions, a version that is already yanked (yank), or already deprecated or yanked (deprecate), comes back as `skipped`: its reason, message and successor are kept and the command does not fail. With one version the per-version request still replaces them, and deprecating a yanked version still fails with exit 3. The `Reason:` / `Message:` / `Successor:` lines are printed only when a version changed. `YankResult` and `DeprecateResult` gain `status` (`yanked` / `deprecated` / `undeprecated` / `skipped`), also in `--json`. `DeprecateResult` also gains `yanked`, also in `--json`: for a skipped version it is read back, so `deprecate` shows `- skipped  ns/d:v (yanked)` for a yanked version (`(yanked, already deprecated)` when it is both); in the other results it is `null`, because the deprecate and undeprecate responses do not carry it. A version given twice counts once. One version, and `deprecate --undo`, still use the per-version requests. The response's `results` must name each version sent exactly once, in any order: when one is missing, repeated or was not sent (an empty `results` included), `RegistryClient.batch_yank_versions()` / `batch_deprecate_versions()` raise `IncompatibleResponseError` and the command fails with exit 3 and a message that names those versions and says the request may have been applied, so check the versions' state.
- Registry behavior that earlier sections left out. The registry already answers this way, so nothing below changes with this release, and none of it changes the CLI, the SDK or a schema:
  - `GET /api/v1/designs`, `GET /api/v1/namespaces`, `GET /api/v1/admin/users`, `GET /api/v1/admin/namespaces`: a `q` longer than 200 characters is `400 INVALID_REQUEST` (`q must be at most 200 characters`). The longest text `q` is matched against has 200 characters, so a longer one could match nothing. `openapi.yaml` / `openapi.json` do not declare the limit.
  - `GET /api/v1/namespaces`: the prefix match of `q` ignores letter case, as the `q` of `GET /api/v1/designs` does (`q=FPGA` lists `fpga-lab`). It used to compare case, and namespace names are lowercase, so a `q` with a capital letter matched nothing.
  - A request that changes state and is authenticated with the web session cookie must carry the CSRF token the registry issued with that session. A missing token, or one issued with another session, is `403 FORBIDDEN` (`CSRF token mismatch`). Requests with a `Bearer` token need no CSRF token, so the CLI and SDK are unaffected.
  - `POST /api/v1/namespaces`: a `name` longer than 39 characters is `400 INVALID_PARAMETER`. `NamespaceCreateRequest.name` (`NamespaceName`) still allows 64, but the `{namespace}` path parameter of the design endpoints allows 39, so a longer namespace was created and could then hold no design.
  - When the registry cannot reach its database, or has no free database connection, it answers `503` with a `Retry-After` header (`INTERNAL_ERROR`, `The database is temporarily unavailable. Please retry later.`) instead of `500`. The CLI exit code stays 4 (`INFRA`).
  - API keys (`Bearer fgk_...`) that fail verification are counted per client IP address. Past the limit, a request with an API key from that address is `429 RATE_LIMITED` (`Too many invalid API keys from this IP`, with `Retry-After`), a valid key included, until the count falls below the limit again. A valid key does not add to the count.
  - A dependency, or a `shell_dependency`, in a namespace that registry operators suspended is `403 NAMESPACE_SUSPENDED` on `GET .../platforms/{board_id}/{runtime}/dependencies` (at any depth), on `GET .../platforms/{board_id}/{runtime}/shell`, and on Publish Version and Add Platform, also when the namespace in the path is active. The namespace is checked before the design, so the answer is the same whether or not the design exists.
  - `GET .../platforms/{board_id}/{runtime}/shell`: when the stored manifest of a yanked shell is missing (a mirror's yank deletes it), the registry returns `422 SHELL_NOT_FOUND` instead of `200`, after which fetching the shell's manifest failed with `404`. It is not a `404`, which `fabricgate pull` would take for "no shell" and pull the partial bitstream alone; pull stops with exit 3.
  - The `size` of a platform in API responses is the total size of its artifacts, the attestation bundle and externally hosted artifacts included, and `0` for a platform without artifacts. Before, Publish Version stored the `size` the Design Index declared and Add Platform the byte count of the manifest. The `size` in a pushed Design Index is neither checked nor stored.

## [0.13.0] - 2026-12-08

### Added

- Platform Manifest: `ui`, an optional `ArtifactRef` (`file`, `sha256`) of the `nanopynq` runtime at the top level of the manifest, beside `artifacts`, `simulation`, and `notebook`. It references a declarative UI definition (`fabricgate-ui/v1`, `.fgui.json`) published with the design for browser and Jupyter control panels (platform-manifest-schema.md §5.2, §8.1; declarative-ui-schema.md). `platform-manifest.schema.json` lists `ui` under `NanopynqManifest`, and `fabricgate.models.platform_manifest.TOP_LEVEL_FILE_REFS` now includes `"ui"`. Its name must end in `.fgui.json` (lowercase) and no other file of the platform may end in `.fgui.json` (case-insensitive), the attestation bundle, `simulation`, and `notebook` included (exit 3 on push). A manifest read from the registry (`parse_platform_manifest(..., published=True)`) is not checked for either, and a `ui` there that is not an `ArtifactRef`, or that belongs to another runtime, is read as absent.
- `fabricgate build --npq <file> --ui <file.fgui.json>` validates the declarative UI file against `fabricgate-ui/v1` (including the 256 KiB size limit), declares it as the nanopynq manifest's top-level `ui` (with a placeholder sha256, which push fills), and copies it next to the manifest. `--ui` without `--npq` is a usage error (exit 2). Additive only: a build without the option writes what it wrote before.
- Declarative UI v1 contract: added `fabricgate.models.declarative_ui` (`DeclarativeUi`, `parse_declarative_ui_bytes`), `docs/contracts/schemas/declarative-ui.schema.json`, `docs/contracts/ui_vectors.json` (cross-language conformance vectors for schema validation, half-away-from-zero rounding, display-to-raw bounds clamping, and planner safety invariants), and `docs/specs/declarative-ui-schema.md`.

### Changed

- `fabricgate push` rejects (exit 3) a `ui` key in a manifest of a runtime other than `nanopynq`, which it used to ignore, and a `nanopynq` manifest whose `artifacts.bitstream`, `artifacts.metadata`, `attestation.bundle`, `simulation`, or `notebook` file name ends in `.fgui.json` (case-insensitive), which it used to accept. Manifests already in the registry are read as before.

## [0.12.0] - 2026-12-07

### Added

- Platform Manifest: `notebook`, an optional `ArtifactRef` (`file`, `sha256`) of the `nanopynq` runtime at the top level of the manifest, beside `artifacts` and `simulation`. It references a Jupyter notebook (`.ipynb`) published with the design for trying it in the browser, and FabricGate does not interpret it (platform-manifest-schema.md §5.2, §8.1). `platform-manifest.schema.json` lists `notebook` under `NanopynqManifest`, and `fabricgate.models.platform_manifest.TOP_LEVEL_FILE_REFS` now includes `"notebook"`. `fabricgate push`, `pull` and `verify` treat the file as they do an artifact: it is uploaded and downloaded, its digest is checked (push fills in a placeholder sha256), its name follows the artifact name rules, and push reads the version back to check that the registry stored it. Its name must end in `.ipynb` (case-insensitive) and no other file of the platform may, the attestation bundle and `simulation` included (exit 3 on push). A manifest read from the registry (`parse_platform_manifest(..., published=True)`, as pull and verify read it) is not checked for either, and a `notebook` there that is not an `ArtifactRef`, or that belongs to another runtime, is read as absent.
- `fabricgate build --npq <file> --notebook <file.ipynb>` declares the file as the nanopynq manifest's top-level `notebook` (with a placeholder sha256, which push fills) and copies it next to the manifest. `--notebook` without `--npq` is a usage error (exit 2). Additive only: a build without the option writes what it wrote before.
- `fabricgate build --npq <file> --simulation <file.wasm>` declares the file as the nanopynq manifest's top-level `simulation` (with a placeholder sha256, which push fills) and copies it next to the manifest. `--simulation` without `--npq` is a usage error (exit 2). Additive only: a build without the option writes what it wrote before.
- `openapi.yaml` / `openapi.json`: added read-only platform-admin inspection endpoints `GET /api/v1/admin/artifacts/external-hosts` (`AdminExternalHostsResponse`, `AdminExternalHostEntry`) and `GET /api/v1/admin/platforms/summary` (`AdminPlatformSummaryResponse`, `AdminRuntimeSummaryEntry`) for operational auditing of external artifact hosts and runtime/artifact counts without direct DB access or download counter side effects. Additive only: existing endpoints and schemas are unchanged.

### Changed

- `fabricgate push` rejects (exit 3) a `notebook` key in a manifest of a runtime other than `nanopynq`, which it used to ignore, and a `nanopynq` manifest whose `artifacts.bitstream`, `artifacts.metadata`, `attestation.bundle` or `simulation` file name ends in `.ipynb`, which it used to accept (with a warning for the bitstream's extension). Manifests already in the registry are read as before.

## [0.11.0] - 2026-12-05

### Added

- Platform Manifest: `simulation`, an optional `ArtifactRef` (`file`, `sha256`) of the `nanopynq` runtime at the top level of the manifest, beside `artifacts`. It is a WebAssembly build of the design (`.wasm`) for a simulator in the browser, and FabricGate does not interpret it (platform-manifest-schema.md §5.2). It is the first top-level file reference (§8.1): each runtime's `artifacts` rejects unknown keys while the top level ignores them, so clients before this release read a manifest with `simulation`, and pull and verify the version without the file. `platform-manifest.schema.json` lists `simulation` under `NanopynqManifest`. `fabricgate push`, `pull` and `verify` treat the file as they do an artifact: it is uploaded and downloaded, its digest is checked (push fills in a placeholder sha256), and its name follows the artifact name rules. Its name must end in `.wasm` (case-insensitive) and no other file of the platform may, the attestation bundle included (exit 3 on push). A manifest read from the registry (`parse_platform_manifest(..., published=True)`, as pull and verify read it) is not checked for either, and a `simulation` there that is not an `ArtifactRef`, or that belongs to another runtime, is read as absent. New in the SDK: `fabricgate.models.platform_manifest.TOP_LEVEL_FILE_REFS` and `top_level_file_refs(manifest)`; `fabricgate.client.validator.artifact_refs()` returns the top-level references after the entries of `artifacts`.
- `fabricgate push` (and the SDK's `push()`) reads the version back (`GET .../versions/{version}`) after publishing a manifest with a top-level file reference, because a registry that predates the reference drops its file silently and publishes the version without it. When the file is not listed for its platform, push fails with exit 4 (`INFRA`): `Published <ref>, but the registry did not store <file> for <platform>: it does not support top-level file references such as simulation. ...`. The version stays published without the file; the message suggests yanking it. When the version cannot be read, push fails with `Published <ref>, but could not check that the registry stored its top-level file references: <reason>` and the exit code of that failure (exit 4 for a network error). A push without a top-level file reference sends no extra request (cli-specification.md §3.2). No API change.

### Changed

- `fabricgate push` rejects (exit 3) a `simulation` key in a manifest of a runtime other than `nanopynq`, which it used to ignore, and a `nanopynq` manifest whose `artifacts.bitstream`, `artifacts.metadata` or `attestation.bundle` file name ends in `.wasm`, which it used to accept (with a warning for the bitstream's extension). Manifests already in the registry are read as before.

## [0.10.0] - 2026-12-03

### Changed

- `fabricgate pull` now extracts each dependency to `deps/<namespace>/<design>/<version>/<board_id>/<runtime>/` (was `deps/<namespace>/<design>/<version>/`), validating `name`, `resolved_version`, and `platform` segments before writing. This prevents collisions when the same design version is resolved for multiple platforms. `fabricgate verify` (and the SDK's `verify()`) reads and verifies dependencies from the new `<board_id>/<runtime>/` layout, and checks each declared dependency only against the versions held for the platform it names (the root's platform when it names none, as pull resolves it): a version held for another platform no longer satisfies it, and a required dependency held only for another platform is listed in `missing` (as `<namespace>/<design> (<board_id>/<runtime>)` when the declaration names a platform). The root's platform is the one its manifest matched at the registry; with `--offline` it is unknown, so a declaration without a platform accepts any platform of the root's runtime. With `--verify-attestation`, resolved dependencies are keyed by `(name, platform)` instead of `name` alone, so the same design required for distinct platforms is accepted and verified independently while duplicate `(name, platform)` entries or undeclared platforms are still rejected. Scripts reading pulled dependency paths under `deps/` need updating. No API or schema change.
- `GET .../platforms/{board_id}/{runtime}/dependencies` resolves each dependency per design and platform. When paths require the same design for different platforms (the platform a declaration names, or the root's platform when it names none), the response lists one entry per platform, each with the newest version that satisfies the constraints of the paths to that platform. Before, the registry listed the design once: a second platform at the version already resolved was left out together with its own dependencies, and the constraints of paths to different platforms were combined, so they could fail with `409 DEPENDENCY_UNRESOLVABLE`. Cycles are still detected by name: a design that depends on itself on another platform, directly or through other designs, is `409 CIRCULAR_DEPENDENCY`. Clients before this release do not handle two entries with the same `name`: `fabricgate pull --verify-attestation` fails with an attestation error whatever their versions, and `fabricgate pull` without it writes two platforms at the same version to one `deps/<namespace>/<design>/<version>/` directory, the second over the first (at different versions they go to separate directories). Responses for designs that require each dependency for one platform only are unchanged, except for one fix: when another path narrows a design to a different version, dependencies that only the version it replaced needed are no longer listed. No schema change.
- `fabricgate build` now exits 3 (`INVALID`) instead of 4 (`INFRA`) when the Board DB file can be read but fails UTF-8, YAML, or schema validation (`ValueError`); I/O failures (`OSError`) continue to exit 4 (`INFRA`). No API or schema change.
- `fabricgate logout` now revokes the saved refresh token at the registry with `POST /api/v1/oauth/revoke` (`{"token": "<refresh token>", "token_type_hint": "refresh_token"}`, no authentication) after it removes the saved credentials, and prints `Revoked the refresh token at the registry.` It used to send no request, so the refresh token stayed valid until it expired. Revoking is best effort: when the registry does not answer 200 (a network error, a redirect, another 2xx, a 4xx or 5xx from the registry or the auth broker behind it, a proxy setting the client cannot use; only 200 confirms the revocation, RFC 7009 §2.2), logout prints `⚠ Warning: the registry did not confirm that the refresh token was revoked (<reason>). It may stay valid until it expires.` on stderr, still removes the credentials and keeps its exit code. The reason leaves out the text the registry or the broker wrote, which is passed through as is and could quote the token: for a 4xx or 5xx it is `HTTP <status>` and, when it is one the client knows (a registry error code, or an OAuth error of RFC 6749 §5.2 or RFC 7009 §2.2.1 in capitals), the error code (`HTTP 503 AUTH_PROVIDER_UNAVAILABLE`), never another code or the error description; for a redirect or another 2xx it does not quote the headers; for a network error it is the client's own message (the error type, the host and the system's cause). Revoking is also tried when the removal fails (exit 4). The refresh token of a login for a plain-http registry that is not the local machine is not sent (the warning says so); the login is still removed. Credentials saved without a refresh token are only removed, `FABRICGATE_TOKEN` is not revoked, and an access token stays valid until it expires. `--json` output is unchanged. New: `RegistryClient.revoke_token(refresh_token)`, which raises `RegistryError` for any answer other than 200 (`NetworkError` for another 2xx), refuses plain http to a host that is not the local machine with `InvalidRegistryURLError` before it sends anything (also on a client built without `credentials=True`), and leaves its request out of httpx2's and httpcore2's logs (the status line and the response headers come from the server and could echo the token); `fabricgate.client.delete_credentials()` still only removes the local credentials (CLI spec §3.6b). No schema change.

### Fixed

- `openapi.yaml` / `openapi.json`: the description of `POST /api/v1/oauth/token` lists only the grants the endpoint accepts, `refresh_token` and `device_code`. It still listed `authorization_code`, which the endpoint answers with `400` (`INVALID_REQUEST`), as it does any other grant it does not support; the web sign-in exchanges its code in `GET /api/v1/oauth/callback`. No schema change.
- A proxy setting that httpx2 cannot use (`HTTP_PROXY`, `HTTPS_PROXY`, `ALL_PROXY`, also in lowercase, or on macOS and Windows the system's proxy settings when none of them is set) is invalid configuration (exit 3): `Cannot use the proxy settings: <reason>. Check HTTP_PROXY, HTTPS_PROXY and ALL_PROXY, also in lowercase, or the system's proxy settings if none of them is set.` The reason says that a proxy URL is not a valid `http`, `https`, `socks5` or `socks5h` URL, or that a SOCKS proxy needs the `socksio` package. A scheme httpx2 does not support (such as `socks://`) and a SOCKS proxy without `socksio` used to end every command that talks to the registry with a traceback (exit 1). A proxy URL that could not be parsed was reported as `Invalid registry URL '<registry URL>': <httpx2's text>`, which named the wrong URL and could quote a part of the proxy URL, such as the start of a password with a `/` that is not percent-encoded. The message quotes no part of the proxy URL. The SDK raises `InvalidRegistryURLError` (`kind` `INVALID`) from `RegistryClient()`, as it does for a registry URL that cannot be parsed, which is still reported as before. No API or schema change.
- A proxy host name that IDNA cannot encode, such as one with an empty label (`HTTPS_PROXY=http://a..b:3128`) or a label longer than 63 characters, fails only when the first request connects. It is now reported as `Cannot use the proxy settings: a proxy host name cannot be encoded with IDNA, such as one with an empty label or a label longer than 63 characters. ...`, instead of `Invalid registry URL: encoding with 'idna' codec failed (...)`, which named the registry URL. The exit code stays 3 (`InvalidRegistryURLError`, `kind` `INVALID`), and the message quotes no part of the proxy URL. A registry host that IDNA cannot encode is still reported as `Invalid registry URL: ...`. No API or schema change.
- `GET .../versions/{version}/license-check`: every `tool` count over 20 is `400 INVALID_PARAMETER` (`Too many tool entries (max 20)`), as documented. More than 50 used to be `422 SCHEMA_VALIDATION_FAILED`. `openapi.yaml` / `openapi.json` no longer declare `maxItems: 50` for `tool`; the registry checks the limit of 20 entries (and 64 characters per entry) itself.

## [0.9.0] - 2026-12-01

### Security

- A network error no longer keeps the request, with its bearer token or presigned URL, in the exception chain (GHSA-p4cr-hqg5-vfj2). When a request failed at the transport level (connection refused, DNS failure, timeout, a connection cut off), `RegistryClient` raised `NetworkError` with httpx2's exception as its `__cause__`, and that exception's `request` attribute held the request: for a request to the registry, its `Authorization: Bearer <token>` header (the stored credentials or `FABRICGATE_TOKEN`); for an artifact upload, or a download redirected to storage, the presigned URL, and for an upload the headers the registry handed out with it. A program that inspected the exception chain, or an error reporting service that records exception attributes, could read or store the token or the presigned URL. Except for the refused upload header below, the message, `repr()` and a plain traceback did not show them, so the CLI did not. A `NetworkError` for a transport failure, also one raised while `RegistryClient()` builds its TLS context, now has no `__cause__`, and no `__context__` unless the caller called the client while handling an exception of its own. The SDK's `SDKError` still has that `NetworkError` as its `__cause__`, but nothing is chained below it any more: `SDKError.__cause__.__cause__` used to be httpx2's exception and is now `None`, so code that read httpx2's exception there must use the message instead. The message names the type of the error and the host, never the URL's path or query, and keeps the error's own text only where that text cannot quote a header or the URL's path or query (it comes from the OS, TLS, a proxy, decompression, an unsupported URL scheme or the client's time limit): `Network error: ConnectError (127.0.0.1): [Errno 111] Connection refused` (was `Network error: [Errno 111] Connection refused`), `Network error uploading design.bit: ReadTimeout (storage.example.com): the response took longer than 120 seconds`. Where the text can quote what was sent or received, the message says what went wrong instead: `LocalProtocolError (...): a request header has an invalid value, such as a token with whitespace or a newline` and `RemoteProtocolError (...): the connection closed early, or the response is not HTTP`. For an upload whose headers the HTTP layer refused, the message used to quote the refused header's value, so the CLI printed it; it no longer does. Exit codes are unchanged. No API or schema change.
- A token, or a header the registry hands out for an artifact upload, that has characters that are not ASCII is now refused without being quoted (GHSA-p4cr-hqg5-vfj2). httpx2 encodes header names and values as ASCII, and the `UnicodeEncodeError` it raised for such a value held the whole value in its `object` attribute: for the token, `Bearer <token>`. `RegistryClient()` raised it for a token from `token=`, `FABRICGATE_TOKEN` or the stored credentials, and `upload_artifact()` raised it for such a header. It is not a `RegistryError`, so the SDK passed it on as it was; for the token, the CLI ended with a traceback (exit 1) that showed the character and its position, not the token. `RegistryClient()` now checks the token before it builds any header and raises `InvalidTokenError` (new: a `RegistryError` whose `kind` is `INVALID`, exit 3; the SDK raises it as an `SDKError` with `FailureKind.INVALID`): `The token contains characters that are not ASCII, so it cannot be sent. Check where it comes from: the token passed in, FABRICGATE_TOKEN or the stored credentials.` `fabricgate pull` (and the SDK's `pull()`), which needs no token, does not send stored credentials whose token is not ASCII: it pulls anonymously, as it does when the credential store cannot be read, and warns on stderr (the SDK logs it as a warning of the `fabricgate.sdk.designs.pull` logger): `The stored token contains characters that are not ASCII, so it is not sent; pulling anonymously. Run 'fabricgate login' to replace it.` A `token=` passed to `pull()` is still refused. `upload_artifact()` checks the upload ticket's headers before it sends anything and raises `NetworkError` (exit 4), as it does for a ticket URL that is not https: `Refusing to upload design.bit: the registry handed out a header that is not ASCII.` Neither error quotes the value, or has a `__cause__`, or a `__context__` unless the caller called the client while handling an exception of its own. No schema change.
- A program that uses the SDK and turns on INFO logging, for example with `logging.basicConfig(level=logging.INFO)`, no longer gets the presigned URL of an artifact upload, or of a download redirected to storage, in its log. httpx2 logs every request at INFO on its `httpx2` logger, URL included (`HTTP Request: PUT <url> "HTTP/1.1 200 OK"`), and for these requests the URL is storage's presigned URL, signature included, which anyone who could read the log could use until it expired. The first time `RegistryClient` uploads an artifact or follows a download's redirect, not at import, it adds a filter to the `httpx2` logger, and the filter cuts the URL of the upload `upload_artifact()` sends, and of each redirect `download_artifact()` follows, down to its scheme, host and path (`HTTP Request: PUT https://storage.example.com/bucket/key "HTTP/1.1 200 OK"`). httpx2's records of other requests, the program's own included, are left as they are, and no log level or handler is changed. The CLI does not turn on logging, so what it prints is unchanged. No API or schema change.
- A storage error answering an artifact upload is no longer quoted. Since 0.8.0 the failure (exit 4) quoted the first 200 characters of storage's answer, and an S3 error such as `SignatureDoesNotMatch` can carry request details such as the access key ID (`AWSAccessKeyId`) and the string that was signed (`StringToSign`), which do not belong in an error message or a log. The message now gives the HTTP status and, when the answer is an XML `<Error>` whose first element is a `<Code>` made of ASCII letters and digits only (at most 64), that error code, and nothing else of the answer (a `<Code>` elsewhere, such as in a comment or a CDATA section, is not shown): `Upload of design.bit failed with 403: SignatureDoesNotMatch`, or `Upload of design.bit failed with 403` without such a code. Only the first 64 KiB of the answer are read, as before. Exit codes are unchanged. No API or schema change.

### Changed

- **BREAKING (schema)**: Platform Manifest `device_family` must have the form of a board ID, `^[a-z0-9]([a-z0-9-]*[a-z0-9])?$` (lowercase letters, digits and hyphens, no hyphen at either end), as every family in the bundled Board DB has, so that `generic-{device_family}` is a valid board ID (platform-manifest-schema §2.10). An empty string is refused too. `fabricgate push` exits 3 on any other value and sends nothing; it used to send the value to the registry as is. `fabricgate build` exits 3 instead of writing such a manifest (a family read from a `.hwh` part name with other characters; a `custom.yaml` with such a family is refused when the Board DB is loaded, see the next entry). `fabricgate pull` and `verify` do not use the value and do not check its form, so versions published earlier with, for example, `device_family: XCZU7EV` still pull and verify. `parse_platform_manifest()` refuses such a value unless it is called with `published=True` (new), which reads it as `None`. A family that no board in the Board DB (`official.yaml` and `custom.yaml`) has is still accepted, since the device of a `custom-*` board need not be listed, but `push` warns on stderr that it may be a typo (`xc7z020/pynq/manifest.yaml: device_family 'xc7z02' is not the family of any board in the Board DB — accepted anyway; check the spelling`); a Board DB it cannot read skips this check, with a warning (see the entry after the next). `platform-manifest.schema.json` is regenerated.
- **BREAKING (schema)**: Board DB `device_family` must have the same form, `^[a-z0-9]([a-z0-9-]*[a-z0-9])?$` (board-db-schema §3.2, rule `DEVICE_FAMILY_FORMAT`), since `fabricgate build` copies it into the manifests it writes. Every board in the bundled `official.yaml` already has such a family. A `custom.yaml`, or a `~/.fabricgate/board-db/official.yaml`, with a board whose family has another form, for example `device_family: Zynq-7000`, is now refused when it is loaded, as one with a `board_id` of another form already was, and none of the boards in either file is used. `fabricgate build` exits 4 (`Board DB load failed: ~/.fabricgate/board-db/custom.yaml: 1 validation error for BoardDbFile` / `boards.0.device_family` / `String should match pattern ...`) instead of writing that family into the manifest; it exited 4 for a Board DB it cannot load before, so the exit code table is unchanged. The other commands go on without the Board DB, as they did with one they cannot load, and say so on stderr (next entry): `push` skips the spelling check of a manifest's `device_family` above, `pull` and `watch --platform` do not fall back to `generic-{device_family}` (client-behavior §6), and `info` leaves out board names. To fix such a file, write the family in lowercase letters, digits and hyphens (`xc7z020`, `gw1n-9c`). `BoardDb.load()` raises `ValueError` for it, as for the other Board DB rules (next entry). `board-db.schema.json` is regenerated.
- A Board DB that cannot be loaded is no longer left out without a word, and its error names the file. The error used to read like `1 validation error for BoardDbFile ...`, without saying whether `custom.yaml`, `~/.fabricgate/board-db/official.yaml` or the bundled `official.yaml` was at fault; it now starts with that file's path, so `fabricgate build` exits 4 with `Board DB load failed: ~/.fabricgate/board-db/custom.yaml: 1 validation error for BoardDbFile` / `boards.0.device_family` / `String should match pattern ...`. The commands that go on without the Board DB, `push` (which skips the spelling check of `device_family`), `pull` and `watch --platform` (which do not fall back to `generic-{device_family}`) and `info` (which leaves out board names), now say so once on stderr, with the file and the reason: `The Board DB cannot be loaded, so none of its boards are used: ~/.fabricgate/board-db/custom.yaml: 1 validation error for BoardDbFile ...` (the SDK logs it as a warning of the `fabricgate.models.board_db` logger). So a `custom.yaml` that the Board DB now refuses, such as one with a `device_family` the entry above rules out, no longer leaves `pull` without its boards in silence. `--json` output on stdout is unchanged, and `info --json` does not read the Board DB. `BoardDb.load()` raises a plain `ValueError` whose message starts with the file's path for a file that is not UTF-8, is not YAML or breaks a Board DB rule, instead of pydantic's `ValidationError`, `yaml.YAMLError` or `UnicodeDecodeError`, and without any of them as its cause or context; code that catches one of these from it must catch `ValueError` instead. A file it cannot read still raises `OSError`, which names the file. A `boardpart` that two boards share, in one file or across the two files, is reported with both boards and the file of each, and the error starts with `custom.yaml` when either board is in it (`~/.fabricgate/board-db/custom.yaml: board 'my-zcu104' の boardpart 'xilinx.com:zcu104:part0:1.1' が .../official.yaml の board 'zcu104' と重複しています`); it used to name the boardpart only. No API or schema change.
- `fabricgate push --yes` with a Platform Manifest that is not valid YAML, does not match the schema or cannot be read reports that error (exit 3, or exit 4 for a file it cannot read) instead of `--yes requires axi-only design` (exit 1): push no longer works out a promotion from the board ID alone in that case. A missing manifest is reported as before.
- The overall time limit on a response that 0.8.0 added now also covers the wait for the response headers. It used to start with the body, so a server that sent the status line and headers a few bytes at a time, each within `timeout` (30 s by default), could keep a request waiting for as long as it liked. The limit now counts the time the client spends waiting for and reading the response, from when it starts waiting for it: a JSON response, Platform Manifest or error body must arrive in full within 120 seconds, and an artifact download within 60 seconds plus its `Content-Length` (512 MiB without one) at 8 KiB/s, with the response headers, across any redirects, within 60 seconds of waiting. The limit applies whatever `timeout` is set to. Past the limit the request fails as a network error (exit 4), as before; a read off the connection is cut off at the limit instead of running past it by up to `timeout`. Connecting (the TLS handshake included) and sending the request are not counted, also through a proxy and for a redirect, and still have only `timeout` for each step, so a large request body is not cut off; through a proxy, the wait for the proxy's answer counts. Storage's answer to an artifact upload is held to the same 120 seconds, its response headers and an error body together; sending the artifact is not counted, so a large upload on a slow uplink is not cut off. No API or schema change.
- `httpcore2` is now a declared dependency, limited to `>=2.16.2,<2.18`. The time limit above reaches httpcore2's network backend through private attributes of httpx2 and httpcore2, so the range is limited to the minor lines it was tested on (2.16.2 and 2.17.0). httpx2 requires the httpcore2 of its own version, so this also limits httpx2 to 2.16.2 or later and below 2.18: this release cannot be installed next to a package that needs httpx2 2.18 or later. The range is widened in a later release once the tests pass on a newer version. No API or schema change.

### Fixed

- `openapi.yaml` / `openapi.json`: the descriptions of Publish Version and Add Platform now say that a part whose name has no known kind is rejected with `400` (`INVALID_REQUEST`), not ignored, and list the size limits past which the request is rejected with `413` (an artifact 256 MB, the README 1 MB, an attestation bundle 1 MB, the Design Index and each Platform Manifest 256 KiB, the whole request 512 MB, 64 parts), as client-behavior §3.1 and §3.3 do. Only the two descriptions change. No API or schema change.
- An upload URL from the registry that is not a valid URL (for example an invalid port or IPv4 address, a host name that IDNA cannot encode such as one with an empty label, a control character or a lone surrogate, or a URL longer than httpx2 accepts) is reported as a `NetworkError` (exit 4), as a plain-http upload URL from an `https` registry is: `Refusing to upload design.bit: the registry handed out a URL that is not valid.` `upload_artifact()` used to raise httpx2's `InvalidURL`, or for such a host or a lone surrogate a `UnicodeError`, as it was; neither is a `RegistryError`, so the SDK passed it on and the CLI ended with a traceback (exit 1). The new error does not quote the URL, which carries the presigned signature, and has no `__cause__`, and no `__context__` unless the caller called the client while handling an exception of its own. No API or schema change.

## [0.8.0] - 2026-12-01

### Security

- Error messages no longer quote the token from a damaged `~/.fabricgate/credentials.json` (GHSA-2h78-j6cq-3mh7). When an entry did not have the expected shape (a field missing or of the wrong type, an unknown field, an entry that is not an object), the commands that read stored credentials (`push`, `yank`, `deprecate`, `list --remote`, `quota`, `token`, `webhook`) and `fabricgate login`, when it saves to that file, exited 3 with pydantic's validation error, which quotes the entry, so the stored token, or most of it, reached stderr. The message now names only the fields and the kinds of error, for example `an entry in the credentials file is not valid (expires_at: missing, scopes: missing)`. A file that is not JSON or not UTF-8 is reported with the position only (`the credentials file is not JSON (line 1, column 75)`, `the credentials file is not UTF-8 (byte 88)`): its message did not quote the file before either, but the `json.JSONDecodeError` or `UnicodeDecodeError` behind it kept the whole file, token included (`doc`, `object`). `fabricgate.client.load_credentials()`, `save_credentials()` and `delete_credentials()` now raise a plain `ValueError` in all these cases, instead of pydantic's `ValidationError`, `json.JSONDecodeError` or `UnicodeDecodeError` (all `ValueError` subclasses), and without any of them as its cause or context, so neither a traceback nor code that inspects the exception finds the token; code that catches one of these subclasses from them must catch `ValueError` instead. `fabricgate logout` already left the entry out. No API or schema change.
- An error for a registry response that is not JSON, or JSON that the client's models reject, no longer keeps the response body (GHSA-wc7x-pwhc-rjx6). `RegistryClient` used to chain pydantic's `ValidationError`, whose text quotes the rejected input, or the `JSONDecodeError` / `UnicodeDecodeError`, which holds the whole body in its `doc` / `object` attribute. A malformed token response to `login()` (`token_exchange()`), or a malformed response to `token_create()` (`create_api_key()`) or `webhook_create()` (`create_webhook()`), could therefore put the token, API key or webhook secret into a traceback that a program logged (`logging.exception`, error reporting services). The `IncompatibleResponseError` and `NetworkError` raised for such a response now have no `__cause__` and no `__context__`; the SDK's `SDKError` still has that `RegistryError` as its `__cause__`. The message names the first rejected field with pydantic's error type instead of its message, and the size of the body: `The registry's response (HTTP 200, 52 bytes) does not match the expected LoginResponse: scopes: missing. Is fabricgate up to date?` (was `scopes: Field required`), `Unexpected response from the registry (HTTP 200, text/html, 1234 bytes), not ...`. The CLI prints only the message, so it did not show the secret; its message changes the same way. Exit codes are unchanged. No API or schema change.

### Added

- `fabricgate logout [--registry URL]` removes the credentials saved for the registry from the OS keychain and `~/.fabricgate/credentials.json` and says where it removed them from (`--json`: `{"registry": ..., "removed_from": ["keyring", "file"]}`). With nothing saved it says so and exits 0. It sends no request, so it also removes a login for a plain-http registry that the other commands refuse. The token is not revoked at the registry (CLI spec §3.6b). `fabricgate.client.delete_credentials()` now returns where it removed credentials from (`"keyring"`, `"file"`, an empty list for none) instead of `None`, and no longer counts a keychain entry as removed when the keyring backend stores nothing (such as `keyring.backends.null.Keyring`, whose delete succeeds without an entry). It raises `OSError` when an entry may stay behind: the keychain did not remove it or cannot be read (locked, access denied; only a missing keyring counts as no entry), or the credentials file cannot be rewritten (a file it cannot read is still skipped once a keychain entry was removed, as before), so logout exits 4 instead of reporting a token as removed.

### Changed

- The client refuses to send a token over plain `http://` to any host but `localhost`, `127.0.0.0/8` and `::1`: a command that would use credentials with such a registry URL exits 3 before it connects. `fabricgate login` (and the SDK's `login()`) is refused the same way before it sends a request, so it no longer saves a token that every other command would then refuse to send. Use an `https://` registry URL. Commands without credentials still accept plain http. A registry URL whose scheme is not `http` or `https` (such as `ws://`, `wss://`, or none) is invalid configuration (exit 3) with or without credentials.
- `fabricgate pull` (and the SDK's `pull()`) no longer sends `FABRICGATE_TOKEN`. The variable is not tied to a registry, and pull does not need a token, so it would reach whatever `--registry` names. Pull still sends an explicit `token=` and the credentials `fabricgate login` stored for that registry.
- Artifact downloads do not follow a redirect from `https` to plain `http`, and a `3xx` that is not followed (no `Location`, too many hops) is an error (exit 4) instead of an empty artifact. An artifact larger than 512 MiB is refused (exit 3) without being read to the end, and of an error response only the first 64 KiB are read.
- Every other response is read with a bound too. A JSON response or Platform Manifest larger than 8 MiB (after decoding) is refused (exit 4) without being read to the end; the specs set no size for either, and the largest bounded field, the 1 MB README, fits with room to spare. Of an error response from the registry (or from storage serving an artifact download), only the first 64 KiB are read, and a longer error body is reported by its HTTP status alone (`HTTP_404`, and so on). Of a storage error answering an artifact upload, only the first 64 KiB are read too; the failure (exit 4) quotes the first 200 characters of what was read.
- Reading a response also has an overall time limit, not only the limit on each read (`timeout`, 30 s by default), which a body sent in small pieces never reached. A JSON response, Platform Manifest or error body (from the registry or from storage) not read within 120 seconds, and an artifact download that takes longer than 60 seconds plus its `Content-Length` (512 MiB without one) at 8 KiB/s, fail as a network error (exit 4) without being read to the end. The time is checked on every chunk received, also when the chunks decode to nothing; a single read can still run past the limit by up to `timeout`. The wait for the response headers is not covered.
- Artifact uploads report a `3xx` from storage as a failure (exit 4), and refuse a plain-http upload URL from an `https` registry.
- HTTP `413` and `415` from the registry are `INVALID` (exit 3) instead of `GENERIC` (exit 1).
- Pull checks every manifest it fetches (root, dependencies, shell) against the design and runtime it asked for, also without `--verify-attestation`, and the root manifest against the registry's `digest` for the platform. `--no-verify` skips both checks, as it skips the artifact digests: an older version can carry a stale digest, or a manifest whose `design_ref` names another version. A mismatch exits 3 before that manifest or any artifact is written. The cache index records the digest of the manifest actually received.
- With `--verify-attestation`, a dependency that two signed manifests declare must be served for the platform each of them names.
- Concurrent pulls into one cache no longer drop each other's `index.json` entries (the update is locked through `index.lock`) or collide on temp files (each writer gets a randomly named one; file modes still follow the umask). `fabricgate list` reports an unreadable cache index with exit 4 instead of a traceback.
- `fabricgate push` no longer follows symbolic links in the project: the index, `README.md`, a manifest, an artifact or the attestation bundle that is a symlink, resolves outside the project directory (through a symlinked directory) or is a directory exits 3 instead of uploading the file it points to. A Design Index that lists one `platform` twice (with different `shell_dependency` values) exits 3, since push sends one manifest per platform. `fabricgate build` likewise exits 3, writing nothing, when the HWH, `.npq` or bitstream it copies is a symlink, or when a file it would write is a symlink or resolves outside the output directory.
- Artifact and attestation bundle file names must be plain file names: `./a.bit`, `a.bit/`, `a.bit/.`, names containing `\` or `:` and names ending in `.` or a space are now refused like `../a.bit` (on Windows `D:a.bit` is on another drive, and `a.bit::$DATA`, `a.bit.` and `a.bit ` name `a.bit`). A manifest that names `manifest.yaml`, `manifest.yml`, `manifest.json`, `deps` or `shell`, or the same file twice (case-insensitive, the bundle included), is refused by `push` and `pull` (exit 3), as `pull` would write one file over another or over the manifest (client-behavior §10.3).
- `fabricgate pull` writes everything to a staging directory inside the output directory and moves the files into place only after every digest and attestation check has passed: a pull that fails a check leaves no file behind and keeps the files of an earlier pull (only a file system error during the final moves can leave it partly updated). A symlink at a destination is replaced instead of written through, and a symlinked directory such as `deps/` that leads outside the output directory stops the pull (exit 3) before anything is moved. `cosign verify-blob` now gets absolute paths, with the manifest after `--`. `fabricgate.client.puller.pull_design` raises `ValueError` for a namespace, design or version that is not a valid design ref.
- `fabricgate watch` refuses a version in `<design-ref>` or `--shell` (`ns/design:1.0.0`) with exit 3 and points to `--since-version`. The version used to be dropped without a word, so the command checked for any version (CLI spec §3.8b). An empty `--since-version` is exit 3 too, where it used to mean "no `--since-version`".
- `fabricgate watch --platform <board_id>/<runtime>` also counts a version that has only the `generic-{device_family}/<runtime>` platform for that board, as `pull` would fall back to it (client-behavior §6), and "latest" is the newest version available for that platform rather than the newest overall.
- `fabricgate build` no longer replaces an existing `fabricgate-index.yaml` without asking: on a terminal it asks before overwriting it (default no), and without a terminal it exits 1 and writes nothing. A second build into the same folder used to drop the platforms the first one had listed. `--dry-run` is unchanged.

### Fixed

- `fabricgate deprecate` / `sdk.deprecate()` send the deprecation message as `deprecation_message`, the key `DeprecateRequest` defines. They sent `message`, which a registry that follows the contract rejects with `422`. `--successor` / `successor` must now be a version (`X.Y.Z`) of the same design, as `DeprecateRequest.successor` requires; anything else, including the design ref (`ns/design:X.Y.Z`) that the help text and the CLI specification used to show, is exit 3 before a request is sent. No API or schema change.
- The deprecation warning of `fabricgate pull` (and `deprecated_warning` in `--json` and in the SDK's `PullResult`) names the successor as a design ref built from the design name and the successor version (`Use community/fft-accel:2.0.0 instead.`), as the CLI specification shows. It printed the bare version that `successor` holds (`Use 2.0.0 instead.`). A `successor` that is not a version is shown as the registry returns it.
- `fabricgate login` stops polling once the device code has expired, also when the registry keeps answering `authorization_pending` or `slow_down` instead of `expired_token` (exit 3). A `null` or non-http(s) `verification_uri_complete` falls back to `verification_uri` instead of showing `None`; a `verification_uri` that is not an http(s) URL is exit 3. A missing, non-numeric, non-positive or non-finite `interval` or `expires_in`, an `expires_in` over a day, or an `interval` longer than the device code lives means the default (5 s and 1800 s) instead of a traceback, a busy loop or a login that never ends, and the client polls at most once a second.
- `fabricgate search` and `list --remote` list a design once when a publish between two page requests moves it onto the next page, and stop when a page brings no new design (against a registry that ignores `page`, `list --remote` used to repeat the first page's designs until it had `total` of them). `list --remote` asks for at most 1000 pages (100,000 designs), where it used to keep asking a registry that never ran out of pages; at that limit, or at a page with no new design, it returns the designs it has and says on stderr that the list is incomplete ("Showing 100 of 250 designs: paging stopped early ..."); the table and the `--json` list on stdout are unchanged. `list_remote()` now returns `RemoteDesigns`, a list with a `total` attribute (the number of designs the registry reports), so existing code that treats the result as a list keeps working.
- `fabricgate push` (and `fabricgate.push()`) refuses a namespace override or a board override that is not a valid name with exit 3, instead of a `ValueError` traceback or an invalid platform ID.
- `fabricgate push` no longer offers to promote an axi-only `custom-*` platform when `generic-{device_family}` is not a valid board ID (for example, a manifest `device_family` with capital letters), because the board override check above would refuse it. The platform is pushed as is. With `--yes`, push exits 1 with `--yes cannot promote: generic-... is not a valid board ID` before sending anything, like the other promotions `--yes` cannot make; it used to stop with `Invalid board override` (exit 3).
- `fabricgate token list` reads an expiry the registry sends without a UTC offset as UTC instead of failing with a `TypeError`.
- Stored credentials are keyed by the registry URL without a trailing `/`, so `--registry https://host/api/v1/` and `https://host/api/v1` use the same login, and `fabricgate.client.delete_credentials()` removes it whichever form it is given. A login stored under a URL with a trailing `/` by an earlier version is still found, and is removed by `delete_credentials()` and replaced by the next login.
- `fabricgate login` (and `fabricgate.client.save_credentials()`) reads the token back from the keychain after saving it and falls back to `~/.fabricgate/credentials.json` when it is not there. With a keyring backend that stores nothing, such as `keyring.backends.null.Keyring`, login used to report a keychain save, keep nothing and remove the token an earlier login had left in the file.
- `fabricgate build`: an HWH interface whose VLNV has no `:` no longer fails with an `IndexError`, and an `OSError` while reading the bitstream for `--npq` is exit 4 with a message instead of a traceback.
- A registry response nested too deeply for Python's `json` to parse, and a token response whose `expires_in` is negative or too large for a date, no longer end in a `RecursionError` or `OverflowError` traceback that `except RegistryError` does not catch. A successful response nested too deeply is reported like any other body that is not JSON (`NetworkError`, exit 4), and an error response like any other error body that is not JSON (`RegistryError` with code `HTTP_<status>`, exit code by status). Such an `expires_in` makes `token_exchange()` raise `IncompatibleResponseError` (exit 3), which the SDK's `login()` raises as an `SDKError` with `FailureKind.INVALID` and the same message: `The registry's response (HTTP 200, 64 bytes) does not match the expected OAuthTokenResponse: expires_in: not a usable number of seconds. Is fabricgate up to date?`. Like the other errors for a malformed response, the message does not quote the body, and the `RegistryError` has no `__cause__` or `__context__`; the SDK's `SDKError` has that `RegistryError` as its `__cause__`.
- `openapi.yaml` / `openapi.json`: the descriptions of Publish Version and Add Platform now list the `artifact-url` part that 0.1.2 added (the artifact's `https` URL as a text field, in place of the file, on a host the registry allows). Only the two descriptions change.
- A file nested too deeply for Python's YAML or JSON parser no longer ends a command with a `RecursionError` traceback. A Platform Manifest from the registry (`pull`), `~/.fabricgate/credentials.json`, `~/.fabricgate/config.yaml`, and the Design Index and manifests that `push` and `verify` read are reported like any other file the client cannot read, with exit 3: `Invalid platform manifest from the registry: the YAML is nested too deeply`, `the credentials file is nested too deeply`. A `~/.fabricgate/board-db/custom.yaml` nested too deeply is treated like one that is not valid YAML. The error does not quote the file and has no `RecursionError` as its cause or context, whose frames hold the file (for the credentials file, the token). `parse_platform_manifest()` and `DesignIndex.from_yaml()` raise `yaml.YAMLError` for such a document, and `load_credentials()`, `save_credentials()` and `delete_credentials()` raise `ValueError`. Writing YAML takes more stack per level than reading it, so `push` also reports a Design Index or manifest that it can read but cannot write back with its digests or promoted platform (exit 3, `The Design Index is nested too deeply to rewrite`).

No API or schema change.

## [0.7.0] - 2026-11-20

### Added

- `PATCH /api/v1/namespaces/{namespace}` changes a namespace's display name, description or both after it is created (request model `NamespaceUpdateRequest`). Both fields are optional, with the limits of `POST /api/v1/namespaces`; a field that is omitted or `null` is left as it is, an empty `description` clears it, and a body with neither field is `422`. The caller must be an `owner` or `admin` member of the namespace or hold `platform:admin`; an API key is refused. The response is the namespace as `GET /api/v1/namespaces/{namespace}` returns it. The namespace name cannot be changed. No CLI command uses it yet. Existing endpoints are unchanged.
- `fabricgate build --npq <file>` builds a `nanopynq` platform from a nanopynq design file: the board is the `.npq`'s `board`, the bitstream is the file its `bitstream.file` names next to it, and both files are copied next to the generated manifest. The `.npq` gets the same check as push (below) before anything is written; a failure exits 3. `--npq` cannot be combined with `--hwh`. Without `--npq`, build still offers only `pynq` and `linux-fpgamgr`.

### Changed

- **BREAKING (Platform Manifest)**: the `nanopynq` runtime's IP, register and link metadata moves out of the manifest into a nanopynq design file (`.npq`, JSON, defined by nanopynq and not interpreted by FabricGate, as `.hwh` is for `pynq`). `NanopynqArtifacts` gains a required `metadata` artifact (`ArtifactRef`) that points to the `.npq`, and `NanopynqManifest` drops `ips`, `transport`, `mtu` and `mcu`. A manifest that still has any of these fields and no `artifacts.metadata` is rejected with a message naming this change; with `artifacts.metadata` present they are ignored like any unknown field. To migrate, put the design's `.npq` next to the bitstream, declare it as `artifacts.metadata` (`file`, `sha256`; push fills a placeholder sha256) and delete the four fields. The schema stays `fabricgate-platform/v1`, as the runtime-specific fields may change within it (platform-manifest-schema §8). No `nanopynq` design had been published on the public registry, so no published data is affected. Clients up to 0.6.0 cannot read a new `nanopynq` manifest, so `fabricgate pull` of such a platform exits 3 with them. `platform-manifest.schema.json` is regenerated; the OpenAPI document does not contain the manifest types and is unchanged.
- **BREAKING (models)**: `IpBlock`, `Register` and `Stream` are removed from `fabricgate.models.platform_manifest` (and from `fabricgate.models`). Only the removed `NanopynqManifest.ips` used them; code that imported them must drop the import.
- `fabricgate push` checks the `.npq` of each `nanopynq` platform before sending anything, and reads only these fields of it: it must be a UTF-8 JSON object (a leading BOM is allowed) of at most 1 MiB, `format` must be a string starting with `nanopynq-design/`, `board` must equal the manifest's `board`, and `bitstream.file` / `bitstream.sha256` must equal the manifest's `artifacts.bitstream` (after push fills a placeholder sha256). A failure exits 3. The `.npq` cannot be published by URL (`--artifact-url`), since push could not check it (exit 3).
- Platform Manifest: the known bitstream extensions for `nanopynq` are now `.bin` and `.fs` (Gowin, e.g. Tang Nano); `.bit` and others still warn. A `metadata` file name not ending in `.npq` warns, never rejects (platform-manifest-schema §5.2).

## [0.6.0] - 2026-11-09

### Added

- Platform Manifest: a new runtime, `programmer`, for bitstreams that a host-side programming tool (openFPGALoader, Gowin Programmer, Vivado Hardware Manager, iceprog, ...) writes to the FPGA directly, such as a Tang Nano 4K, or a Zynq programmed from a host without Linux. Its only artifact is `bitstream`, which is required; the programming tool, cable and SRAM / flash target are not in the manifest (platform-manifest-schema §6). Known bitstream extensions: `.bit`, `.bin`, `.fs`, `.rbf` (others warn, as for every runtime). Existing manifests are unchanged. Clients before this release cannot read a `programmer` manifest, so `fabricgate pull` of such a platform exits 3 with them; `search` and `info` are not affected. `platform-manifest.schema.json` is regenerated. platform-manifest-schema §6 Validation Rules, §6.5 `attestation` and §7 Extensibility are now §7, §7.5 and §8.

### Fixed

- `openapi.yaml` / `openapi.json`: `ShellDependency.version` now has the pattern that 0.5.2 gave the model (`=X.Y.Z` without leading zeros). 0.5.2 regenerated the wire-format schemas but not the OpenAPI document. No behavior change.

## [0.5.2] - 2026-11-02

### Security

- `fabricgate login` no longer passes control characters in the verification URL and user code from the registry to the terminal (GHSA-2j7g-8j32-64w8); they become `?`, as other registry-supplied text has since 0.5.1 (GHSA-52f8-qqmp-xqw6). No API or schema change.

### Added

- `fabricgate search --limit <n>` (1 to 1000, default 20) and the SDK's `search(limit=...)`: results are the most recently updated designs, fetched across pages of the registry (at most 100 per page) when the limit is over 100. When more designs match than are shown, search says so on stderr ("Showing 20 of 45 designs ..."); before, everything after the first 20 was dropped silently. `search()` now returns `SearchResults`, a list with a `total` attribute (the number of matching designs), so existing code that treats the result as a list keeps working. An out-of-range limit is exit 3. No API or schema change.

### Changed

- Design Index / Platform Manifest: `shell_dependency.version` must be `=X.Y.Z` without leading zeros (`=01.2.3` is rejected), like every other version. A pin with leading zeros could never match a published shell. `docs/contracts/schemas/` is regenerated.
- Board DB (`official.yaml` / `custom.yaml`): an interface's `direction` must be `tx`, `rx` or `inout`, `source` must be `vivado-boardstore`, `manual` or `community`, and `count` must be 0 or more, as board-db-schema lists them. A `custom.yaml` with other values no longer loads (`build` reports "Board DB load failed"). `board-db.schema.json` is regenerated.

### Fixed

- Errors that ended in a Python traceback (exit 1) now print a message and exit with the code for their kind (ADR-008). No API or schema change.
  - A response that is not the API's — a body that is not JSON (an HTML page with `200`), or a `3xx` from an SSO or captive portal — is an infrastructure error (exit 4): "Unexpected response from the registry ..." / "Unexpected redirect ...". API calls never followed redirects; a `3xx` to one is now reported instead of being read as the API's response. Artifact downloads still follow redirects.
  - JSON that this client's models reject — typically a newer registry, e.g. a nested field this version does not know — is exit 3: "The registry's response ... does not match ...; is fabricgate up to date?". The SDK raises `IncompatibleResponseError`, a `RegistryError` whose `kind` is `INVALID`. This includes a device-authorization response without `device_code` / `user_code` / `verification_uri`, and a token response without `expires_in` (the token's lifetime would be unknown).
  - A registry URL that cannot be parsed (`--registry`, `FG_REGISTRY`, `config.yaml`, `login --registry`), such as a port that is not a number, is invalid configuration (exit 3). The SDK raises `InvalidRegistryURLError`, a `RegistryError` whose `kind` is `INVALID`.
  - `fabricgate push` with an index or manifest that is not valid YAML, fails the schema, or is not UTF-8: exit 3, as the SDK's `push()` reports it.
  - A `~/.fabricgate/config.yaml` that is not UTF-8: exit 3 "invalid configuration". A `~/.fabricgate/credentials.json` that is not a JSON object: exit 3 "Cannot read stored credentials".
  - `fabricgate stats --version` that is not SemVer: exit 3. `fabricgate webhook create --url` that cannot be parsed, has a port that is not a number, or carries a user name or password: exit 3, before anything is sent.
  - `fabricgate pull` with a manifest from the registry that the client cannot read: exit 3. Pull also no longer validates index fields it does not use (`summary`, `tags`, `license`, `author`), so a version whose summary the current schema would reject can still be pulled.
  - `fabricgate verify` with an artifact path that is a directory: exit 3 "Artifact not found"; an artifact that cannot be read: exit 4.
- A `~/.fabricgate/config.yaml` that is not a mapping (a bare URL, a YAML list) is invalid configuration (exit 3); it was ignored, so the public registry was used instead. An empty file still means the defaults. No API or schema change.
- `~` in `--cache-dir` and `FG_CACHE_DIR` is expanded to the home directory, as it already was in `config.yaml`; it created a directory named `~` in the working directory. No API or schema change.
- `fabricgate token create --expires` with a date or datetime more than 3650 days ahead is exit 3, as `<N>d` over 3650 already was (CLI spec §3.8); it created a key with that expiry. No API or schema change.
- `fabricgate --json login` prints only the JSON result on stdout; the registry, verification URL, code and ✓ / ✗ go to stderr. Before, they came first on stdout, so the output did not parse as JSON. No API or schema change.
- `fabricgate watch --shell` says "New shell version found: <ns/design>:<version>" as in CLI spec §3.8b. No API or schema change.
- `fabricgate info` lists each platform's board (with its name from the Board DB), speed grade, size and artifacts, as in CLI spec §3.5; it printed only the platform ID. As in the spec example, the values of `Name:`, `Version:` and the other fields start in one column and a blank line comes before `Platforms:`. `--json` is unchanged. No API or schema change.
- `fabricgate build` with an HWH whose device is given only on the root `PART` (no `<SYSTEMINFO>`) and a 7-series part such as `xc7z020clg400-1` now reads device family `xc7z020` and package `clg400`; it read `xc7z020clg400` and `1`. HWH files from current Vivado (with `<SYSTEMINFO>`) were not affected.
- SDK: `RegistryClient.list_namespaces()` parses `GET /namespaces` as the paginated `NamespaceListResponse` (with `q`, `page`, `per_page`). It expected a list and always failed.
- design-index-schema: `shell_dependency.sha256` is documented as required, as the model, platform-manifest-schema §2.6 and ADR-009 already had it.

## [0.5.1] - 2026-11-02

### Security

- Text output no longer passes control characters from the registry to the terminal (GHSA-52f8-qqmp-xqw6). Strings that publishers write (summaries, authors, tags, platform names, tool requirement notes, deprecation messages, yank reasons) were printed as they are by `info`, `search`, `list --remote`, `watch`, `pull` and `verify` warnings, `license-check` and `diff` values, so escape sequences (such as an OSC window-title change), bidi overrides and line breaks reached the viewer's terminal. Control and format characters in them (and in error messages, which can quote the registry) are now printed as `?`; spaces are kept. `--json` output is unchanged (the JSON encoder escapes control characters). An artifact file name with a non-printable character (a control or format character, or a space other than U+0020) is now refused by `pull`, `verify` and `push` like a `../` name, so a design published with such a name can no longer be pulled. No API or schema change.
- `fabricgate pull --verify-attestation` now checks that the dependencies and the shell the registry hands over are the ones the signed manifests declare (GHSA-5wfx-cj9v-h473). The shell must match the root manifest's `shell_dependency` (name, version and an artifact with the pinned sha256); each dependency must be declared, with a constraint it satisfies and the platform it was served for (the root's platform when the declaration names none), by the root or by a dependency already accepted this way; a design may come only once; a declared dependency that is not optional must be there. Before, the expected ref came from the registry's own answer, so another manifest from the same signer could stand in. All manifests are now fetched and checked before any artifact is downloaded, and no artifact is written when a check fails (exit 3; the manifests and bundles already fetched stay on disk). With `--deps-only`, the root manifest is fetched and its signature checked (it is not written). No API or schema change.

### Added

- `fabricgate pull` warns when the version being pulled is itself yanked: `⚠  <namespace>/<design>:<version> is yanked: <reason>` on stderr (without `: <reason>` when there is none), before the deprecated warning, and still downloads it with exit code 0, as it already did for a yanked shell or dependency. It reads `yanked` / `yanked_reason` of `VersionDetailResponse`, which the registry already returns. The SDK's `PullResult` and `fabricgate.client.puller.PullOutcome` gain `yanked_warning` (string or null) with the same text. No API or schema change.

### Changed

- `fabricgate build` writes only output that `fabricgate push` accepts. The `hwh` artifact is declared, and the HWH copied next to the manifest, only for the `pynq` runtime (the `linux-fpgamgr` manifest has no `hwh`). `nanopynq` is no longer offered at the Runtime prompt, since its manifest needs `transport` and `mtu`, which an HWH does not give. A version that is not SemVer is asked again. The generated index and manifest go through push's checks before anything is written (also with `--dry-run`); if they fail, nothing is written and build exits 3. `--hwh` is used as given, without the scan that skips HWH files next to a `manifest.yaml`. No API or schema change.
- `--registry` / `FG_REGISTRY` help says the URL includes `/api/v1`, and when `fabricgate login` gets `404` for a URL without a path, the error shows the URL with `/api/v1` appended. No API or schema change.

## [0.5.0] - 2026-11-01

### Added

- `fabricgate pull` shows a download bar per artifact (root, dependencies, shell) on stderr while stderr is a terminal; cached artifacts show as complete. Nothing changes when stderr is not a terminal, and stdout (including `--json`) is unchanged. The SDK's `pull()` and `fabricgate.client.puller.pull_design()` accept `on_progress(label, bytes_received, total_bytes)`, and `RegistryClient.download_artifact()` accepts `on_progress(bytes_received, total_bytes)`, which `pull_design()` passes only when a callback is given, so existing `RegistryClientProtocol` implementations keep working at runtime (type-checked implementations need the new keyword argument to match the protocol). `total_bytes` is the `Content-Length`, or `None` without one. No API or schema change.
- `yanked` (boolean, default `false`) and `yanked_reason` (string or null) on `ShellInfo` (`GET .../platforms/{board_id}/{runtime}/shell`): whether the shell version that `shell_dependency` pins is yanked, and why. The registry still resolves a yanked shell, since the pin is an exact version, which can be pulled with a warning. `fabricgate pull` then prints `⚠  Shell <namespace>/<design>:<version> is yanked: <reason>` on stderr (without `: <reason>` when there is none) and still downloads the shell; the SDK's `PullResult` and `fabricgate.client.puller.PullOutcome` gain `shell_yanked_warning` (string or null) with the same text. Optional and additive; existing clients ignore it.
- `yanked` (boolean, default `false`) and `yanked_reason` (string or null) on `ResolvedDependency` (`GET .../platforms/{board_id}/{runtime}/dependencies`): whether the resolved dependency version is yanked, and why. The registry now resolves an exact constraint (`X.Y.Z`) to a yanked version, which can be pulled with a warning; range constraints (`*`, `^`, `~`) still skip yanked versions. The registry sends `yanked` only for a yanked dependency, and `yanked_reason` only when it has a reason (a missing key means the default, `false` / null), so clients released before this change, which reject unknown fields here, read the other responses as before. A response that does contain a yanked dependency fails validation in those clients (where they used to get `409 DEPENDENCY_UNRESOLVABLE`), so pulling it needs this release. `fabricgate pull` prints `⚠  Dependency <namespace>/<design>:<version> is yanked: <reason>` on stderr for each one (without `: <reason>` when there is none) and still downloads it; the SDK's `PullResult` and `fabricgate.client.puller.PullOutcome` gain `dependency_yanked_warnings` (list of strings, empty by default) with the same texts.
- `github_login` (string or null) on `UserProfileResponse` (`GET /api/v1/users/me`, `POST /api/v1/oauth/signup`), `NamespaceMemberResponse` (the namespace members list, add and role change) and `AdminUserEntry` (the admin user list): the GitHub login of the linked account as of the user's last sign-in, or null for other identity providers and for users who have not signed in since the registry started recording it. A username can differ from the GitHub login (a new user chooses one when the GitHub login is reserved or taken), so this shows whose account it is. Optional and additive; existing clients ignore it.
- `POST /api/v1/oauth/signup` (request `SignupRequest`, response `UserProfileResponse`, `201`): a new user whose identity provider name (for example the GitHub login) is reserved, or already used by another user or namespace, chooses another username in the web UI. The registry's web frontend calls it with the pending sign-in it set at `GET /api/v1/oauth/callback`; no CLI/SDK code calls it. The username follows the namespace name rules (`^[a-z0-9]([a-z0-9-]*[a-z0-9])?$`, 1-39 characters). Errors: `422 SCHEMA_VALIDATION_FAILED` (`username` empty or over 64 characters), `400 INVALID_PARAMETER` (any other username outside the rules), `401 UNAUTHORIZED` (the pending sign-in expired), `403 FORBIDDEN` (CSRF), `409 RESERVED_NAMESPACE` / `409 USERNAME_TAKEN`.

### Changed

- `ResolvedDependency` ignores unknown fields, like the other API response models (it rejected them before), so a field the registry adds later does not break this client. `fabricgate.client.puller._resolve_and_download_deps` (private) returns the yanked-dependency warnings with the refs.
- Publish (`POST .../versions/{version}` and `POST .../platforms/{board_id}/{runtime}`): a dependency whose exact constraint (`X.Y.Z`) names a yanked version is rejected with `409 DEPENDENCY_UNRESOLVABLE` (message contains `yanked`), so a yanked version is not newly pinned. Other constraints are not checked at publish, as before.
- `GET .../platforms/{board_id}/{runtime}/dependencies`: when the stored manifest of a yanked *dependency* is missing (a mirror's yank deletes it), the registry returns `409 DEPENDENCY_UNRESOLVABLE` instead of `404 NOT_FOUND`, which `fabricgate pull` would take for "no dependencies". A missing manifest of the yanked version in the path still returns `404`.
- The output of `fabricgate build` can be pushed without editing it. `fabricgate push` (and the SDK's `push()`) replaces a placeholder artifact `sha256` (64 copies of one character, as `build` writes) with the SHA-256 of the local file in the manifest it uploads, and computes the index `digest` from that manifest; the local files are not changed. A placeholder is still an error for a file given with `--artifact-url`, and for a signed manifest (`attestation`), since replacing it would change the signed bytes. The placeholder warning is gone (and with it the `PLACEHOLDER_SHA256_WARNING` constant in `fabricgate.client.publisher`), so `--skip-sha-check` (SDK `skip_sha_check`) has no effect; it is still accepted but no longer shown in `--help`. `fabricgate build` copies the HWH it parsed next to the manifest as `design.hwh`, prints the path where the bitstream (`design.bit`) goes, and asks again for a design name that is not `<namespace>/<design>`; a name without a namespace gets `--namespace`, or the namespace is asked for. No API or schema change.
- `GET .../versions/{version}/diff`: artifacts are matched by filename instead of by position, and a field is named `artifacts[<filename>].<key>` (for example `artifacts[top.bit].sha256`) instead of `artifacts[<index>].<key>`. A file present on one side only is reported once as `artifacts[<filename>]`. The `field` is still a string, so the schema is unchanged; `fabricgate diff` reads only the last part of the name (`size` / `sha256`) and keeps working.
- `GET .../versions/{version}/license-check`: a stored manifest that the registry cannot read (a storage error, or a manifest it cannot parse) now returns `500` instead of being skipped with `200`. A platform whose manifest is missing from storage is still skipped.
- `GET .../platforms/{board_id}/{runtime}/shell`: the pinned shell platform must have `bitstream_type: shell`, as at publish time; otherwise the registry returns `422 INVALID_SHELL_BITSTREAM_TYPE` (already in the `ErrorCode` enum) instead of answering `bitstream_type: "shell"` regardless. Publish already rejects such a pin, so this only affects data published before that check. `fabricgate pull` fails on it like on other shell errors. The `DIGEST_MISMATCH` message on this endpoint and at publish now reads the same (`pinned <sha256>, resolved <sha256>`). The schema is unchanged.
- `GET .../platforms/{board_id}/{runtime}/shell`: a stored manifest that the registry cannot read (a storage error, or a manifest it cannot parse) now returns `500` instead of `404`. A manifest missing from storage still returns `404`.
- Mirror (self-hosted pull-through): `FG_MIRROR_ALLOW_PUSH` now defaults to `false`, as documented, and only applies when the mirror mode is enabled. A pull-through registry that relied on the old default must set it to `true` to keep accepting publishes. A registry without a mirror mode is unaffected.
- `GET /api/v1/admin/mirror/sync-log`: `status` accepts only `success`, `skipped` and `failed`, and any other value is rejected with `422 SCHEMA_VALIDATION_FAILED`. Before, an unknown value returned `200` with an empty list. The schema of the `status` query gains `enum: [success, skipped, failed]`. No CLI or SDK code calls this admin endpoint.
- `GET /api/v1/designs`: `sort` accepts only `updated` and `popular`, and any other value is rejected with `422 SCHEMA_VALIDATION_FAILED`. Before, an unknown value was treated as `updated`. The schema of the `sort` query gains `enum: [updated, popular]`; the SDK's `SearchQuery.sort` (`SortOrder`) already allowed only these two values, so the CLI and SDK are unaffected. The search also leaves out designs that have no version, from both `total` and the list (before, they were counted in `total` but not listed).
- `fabricgate verify` (and the SDK's `verify()`) checks the dependencies that the root and every dependency declare: a version directory under `deps/` must satisfy the declared constraint (`1.2.0`, `^1.2.0`, `~1.2.0` or `*`), otherwise verify fails with exit 3, and a constraint the registry does not interpret (a trailing predicate) fails as unsupported. Required dependencies of dependencies that were not pulled are listed in `missing` too; before, only the root's were. No API or schema change.
- `fabricgate verify` (and the SDK's `verify()`) also checks the dependencies under `deps/{namespace}/{design}/{version}/` and the shell under `shell/{namespace}/{design}/{version}/`, the same way as the root: the artifacts against each manifest and, unless `--offline`, each manifest against the registry. Each one is checked against the version its path names, and a manifest whose `design_ref` differs from its path fails with exit 3. The shell must also be the version the root manifest's `shell_dependency` pins and carry the artifact whose sha256 it pins. Before, only the root directory was checked, so a rewritten dependency or shell went unnoticed. Required dependencies and the shell that the root manifest declares but that were not pulled are listed, not failed. `VerificationResult` gains `dependencies`, `shells` and `missing`. No API or schema change.
- **BREAKING (CLI/SDK)**: `fabricgate verify` (and the SDK's `verify()`) first checks the manifest against the registry: the SHA-256 of the manifest file must equal the `digest` of a platform of the version in `GET .../versions/{version}`. Before, only the artifacts were checked against the local manifest, so rewriting both the manifest and the artifacts after a pull went unnoticed. `--ref` (SDK `ref`) pins the version, which otherwise comes from the manifest's `design_ref`; `--platform` (SDK `platform`) pins the platform, which otherwise may be any platform of the version. A manifest that matches no platform fails with exit 3, a missing version or platform with exit 1, and an unreachable registry with exit 4; there is no automatic fallback. `--offline` (SDK `offline=True`) keeps the old artifact-only check, so offline use and scripts that must not reach the network need it. A version published before the registry checked the index `digest` may carry a stale one; a genuine pull of it then fails with exit 3 until the registry's digest is corrected, so the message names both causes and suggests `--offline`. The SDK's `registry` argument (default: the public registry) selects the registry to check against. A yanked version prints a warning. `VerificationResult` gains `manifest_verified`, `checked_ref`, `checked_platform`, `yanked` and `yanked_reason`. No API or schema change.
- `GET /api/v1/oauth/callback`: when a new user's identity provider name is reserved or already used, the registry redirects to the frontend's username form (`/auth/username`) instead of `/login?error=user_resolve_failed`. No session is set until the user is created.
- `POST /api/v1/oauth/token`: on the same collision the `409` code is unchanged (`USERNAME_TAKEN` / `RESERVED_NAMESPACE`), and the message now tells the user to sign in on the web to choose a username and then log in again. `fabricgate login` prints the message as is.
- Username and namespace collisions are checked ignoring case: a new user `Alice` is refused when `alice` exists as a username or namespace, and a namespace `alice` cannot be created by anyone but user `Alice`.
- **BREAKING (schema)**: Design Index `repository` and `docs` must be `http://` or `https://` URLs without whitespace (`^https?://\S+$`). They are shown as links, so `javascript:`, `file:`, `data:` and other schemes are rejected. `fabricgate push` refuses such an index, and so does a registry that validates with this model. `fabricgate pull` ignores both fields, so versions published earlier with other values still pull. `design-index.schema.json` is regenerated.
- `fabricgate quota` prints sizes the way `fabricgate diff` does: whole numbers without a decimal (`1 GB`, `500 MB`) and one decimal otherwise (`4.4 GB`). It printed `1.0 GB` and `500.0 MB` before. Only the text output changes; `--json` is unchanged. No API or schema change.
- `fabricgate pull` (and the SDK's `pull(cache_dir=...)`) reuses artifacts from the local cache. Root, dependency and shell artifacts are looked up by the sha256 their manifest pins, under `<cache-dir>/blobs/sha256/`. A cached file is hashed again before use and downloaded again when it does not match. Manifests are still fetched every time, and `--verify-attestation` still checks every signature. `PullResult.cached` is now `true` when all root artifacts came from the cache (it was always `false`), and the text output says `(from cache)`. `--no-cache` neither reads nor writes the cache. The cache has no size limit; delete `blobs/` to free the space. No API or schema change.
- `fabricgate yank` / `deprecate` / `deprecate --undo` (and the SDK's `yank()` / `deprecate()` / `undeprecate()`) with several versions still stop at the first failure, and the error now ends with the versions changed before it, for example `(1.0.0, 1.1.0 were yanked before this error)`. Before, only the failure was shown although the earlier versions had been changed. The exit code is unchanged. No API or schema change.
- `fabricgate search` takes `--device <device_family>`, the name the CLI specification uses (§3.3). `--device-family`, the name up to 0.4.4, still works but no longer shows up in `--help`. The SDK's `search(device_family=...)` and the API's `device_family` query are unchanged.
- `attestation.bundle` (platform manifest) is defined as a cosign bundle that signs that platform's `manifest.yaml` (`cosign sign-blob manifest.yaml --bundle <bundle>`). The manifest pins every artifact by sha256, so the one signature covers the platform. `fabricgate pull --verify-attestation` downloads it from `artifacts/{bundle}`. No schema change.
- Publish (`POST .../versions/{version}`) accepts an optional part `platform:{board_id}/{runtime}:attestation:{bundle}`, and add platform accepts `attestation:{bundle}`: the bundle sent inline (it cannot be pinned by sha256 in the manifest it signs, so it does not use the direct upload). The registry stores it like an inline artifact and serves it from `artifacts/{bundle}`. Without the part, publish behaves as before. `fabricgate push` sends the part when the bundle file exists next to the manifest and warns when it does not.
- **BREAKING (Registry API)**: `DELETE /api/v1/admin/users/{username}` accepts an optional `force` query (boolean, default `false`). Without it, deleting a user who is the sole owner of a namespace is refused with `409 SOLE_OWNER`, and the message names those namespaces; add another owner first. With `force=true` the user is deleted and those namespaces are left without an owner, as every delete did before. No CLI/SDK code calls this endpoint, but admin scripts that delete sole owners now get `409` instead of `204`; they need to add another owner first or pass `force=true`.
- `fabricgate pull --verify-attestation` now verifies each manifest (root, dependencies, shell) against a required signer: `--attestation-key`, or `--certificate-identity` with `--certificate-oidc-issuer`. A manifest without `attestation`, or one whose `design_ref` / `runtime` differs from what was requested, fails verification. `--verify-attestation` cannot be combined with `--no-verify`.
- `fabricgate pull` extracts each dependency to `deps/{namespace}/{design}/{version}/` and the shell to `shell/{namespace}/{design}/{version}/` (was `deps/{namespace}-{design}-{version}/` and `shell/{namespace}-{design}-{version}/`). Hyphen-joined names collided because namespaces and designs may contain hyphens: `a-b/c:1.0.0` and `a/b-c:1.0.0` both went to `deps/a-b-c-1.0.0/`. Scripts that read the old paths need updating. No API or schema change.
- `fabricgate push` (and the SDK's `push()`) computes each index platform `digest` from the platform manifest it uploads and sends that value; the local index file is not changed. The placeholder that `fabricgate build` writes (`sha256:aaa…a`, or any 64 copies of one character) is no longer refused, and a hand-written digest that differs from the manifest prints a warning (`PushResult.sha_warning`) instead of being sent as is. `--board` promotion already recomputed the digest of the rewritten manifest. No API or schema change on the client side.
- **BREAKING (Registry API)**: publish (`POST .../versions/{version}`) rejects a Design Index whose platform `digest` is not the SHA-256 of the platform manifest uploaded with it (`400 DIGEST_MISMATCH`), as the API specification requires; before, the registry stored and returned the declared value. Clients up to 0.4.4 send the index file as is, so a project whose index digest is stale fails to publish until it is upgraded or the digest is corrected. Adding a platform to an existing version (`POST .../versions/{version}/platforms/{board_id}/{runtime}`) already stored the digest computed from the uploaded manifest. The OpenAPI document is unchanged.
- The CLI and SDK use `httpx2` instead of `httpx` for HTTP. HTTPS certificates are now verified against the operating system's trust store instead of the `certifi` bundle (through `truststore` on Windows and macOS, and OpenSSL's system CA paths on Linux); `SSL_CERT_FILE` / `SSL_CERT_DIR`, when set, take precedence. Environments without system CA certificates (for example minimal container images) need them installed or `SSL_CERT_FILE` set. The `User-Agent` header is now `python-httpx2/<version>`. No API or schema change.
- `GET /api/v1/oauth/callback`: `code` is optional and an optional `error` query is accepted. When the identity provider redirects back with `error` (for example, the user cancelled on the consent screen) or without `code`, the registry skips the state check and the token exchange, clears the OAuth flow cookies and redirects to `/login?error=<reason>` on the frontend. `<reason>` is the received `error` if it is one of the RFC 6749 §4.1.2.1 error codes, otherwise `oauth_failed`. Before, such a request failed with `422`. Only the identity provider's redirect reaches this endpoint; no CLI/SDK code calls it.

### Removed

- **BREAKING (Python API)**: `fabricgate.client.lookup()` and `fabricgate.client.platform_dir()` are removed (also from `fabricgate.client.cache`). Nothing called them: `lookup()` matched `index.json` records, which do not decide cache hits (artifacts are looked up by sha256 under `blobs/`), and `platform_dir()` returned a cache path nothing writes to. Code that imported them must drop the import. No CLI, API or schema change.
- **BREAKING (Registry API)**: `POST /api/v1/admin/mirror/sync` is removed.
  The registry drops its periodic "sync" mirror mode (full replication from an
  upstream registry); the pull-through mirror mode stays. The endpoint was
  admin-only, no CLI/SDK call used it, and the sync mode it triggered could not
  replicate anything from a FabricGate upstream. The registry now answers `404`.
  `GET /api/v1/admin/mirror/sync-log` and `MirrorSyncLogResponse` are unchanged;
  the log keeps recording pull-through results.

## [0.4.4] - 2026-10-23

No contract changes.

## [0.4.3] - 2026-10-23

No contract changes.

## [0.4.2] - 2026-10-23

No contract changes.

## [0.4.1] - 2026-10-22

### Docs

- `platform-manifest-schema.md`: `pynq_version` is a version range, not a minimum. Publishers should write an upper bound (e.g. `">=3.0.1,<4"`) because PYNQ v4 is not compatible with 3.x overlays. The field stays informational; no schema or model change.

### Fixed
- `fabricgate login` / `sdk.login`: a `429` from `POST /api/v1/oauth/token` while polling the device flow no longer aborts the login; the client waits for `Retry-After` (seconds or HTTP-date, never less than the poll interval; the interval when the header is missing or invalid) and fails with a clear rate-limit error (exit 3) only when that wait would outlast the device code (`expires_in`).
- Version patterns now reject non-ASCII digits. `SemVer`, `DesignRef`, the Platform Manifest `dependencies[].version` constraint and `shell_dependency.version` used `\d`, which also matches other Unicode decimal digits (e.g. `1٠.0.0` with an Arabic-Indic zero, or full-width `１`); they now use `[0-9]` (OpenAPI and JSON Schema patterns updated). In `dependencies[].version`, the first character after the version (the start of the separator) is narrowed from `\s` (any whitespace, including newline and tab) to a space, matching the "space-separated" wording in `docs/specs/platform-manifest-schema.md`; the rest of the constraint (`.+`) is unchanged, so e.g. `1.0.0 \t<2.0.0` still passes, and tightening it is out of scope here. The relative `<N>d` form of `fabricgate token create --expires` / the SDK likewise accepts ASCII digits only. Not a breaking change: SemVer 2.0.0 defines version numbers with the digits 0-9 only, and the registry's resolver already fails on any constraint with a trailing part, so no value that worked before is now refused.

### Changed
- Platform Manifest: the `NanopynqArtifacts` description now states that the
  `nanopynq` artifact set is a fabricgate / nanopynq convention, not an external
  standard (`docs/specs/platform-manifest-schema.md` §5). Description only; the
  schema structure is unchanged.

### Registry behavior changes (no wire change)
- Namespace write permission is now decided by namespace membership only
  (`owner` / `admin` / `write` rows in `namespace_members`). The shortcut that
  granted write access to the namespace whose name equals the caller's
  username is removed. The wire contract (OpenAPI / JSON Schema) is unchanged;
  a user who relied on the shortcut and has no membership row now gets `403`
  on writes to that namespace. Self-hosted operators should check, before and
  after upgrading the registry, for namespaces that have no `owner` member and
  add the intended owner.

## [0.4.0] - 2026-10-06

### Changed
- **BREAKING (Registry API)**: `NamespaceMemberResponse` drops `email`.
  The member list, add-member and role-change responses
  exposed other members' email addresses to namespace admins. The field was
  optional, so released CLI/SDK clients still parse the responses; only code
  that read `email` loses it.

## [0.3.0] - 2026-10-06

### Changed
- **BREAKING (Registry API)**: request-validation errors (`422`, FastAPI's
  `RequestValidationError`) now use the standard envelope
  `{"error": {"code": "SCHEMA_VALIDATION_FAILED", "message": "query.page: ..."}}`
  instead of `{"detail": [...]}`. The message joins up to ten
  `location: message` pairs and never echoes the input value.
  - OpenAPI: every 422 that referenced `HTTPValidationError` now references
    `ErrorResponse`; the `HTTPValidationError` and `ValidationError` schemas are
    removed (regenerated).
  - Released SDKs could not parse the old body and raised `NetworkError`
    (`FailureKind.INFRA`); they now raise `RegistryError` with
    `FailureKind.INVALID`, as for other 422s.

### Added
- API keys (spec §3.9): `POST` / `GET` / `PATCH` / `DELETE
  /api/v1/users/me/api-keys` and `fabricgate.models.api.requests.ApiKeyCreateRequest`
  / `ApiKeyUpdateRequest`. `ApiKeyInfo` gains `revoked_at` (optional, additive).
  `ErrorCode` gains `INVALID_SCOPE`, `SCOPE_EXCEEDS_CALLER`, `API_KEY_NOT_ALLOWED`,
  `API_KEY_NOT_FOUND` and `API_KEY_LIMIT_EXCEEDED`. All four endpoints need
  interactive auth; an `fgk_` key is accepted as a Bearer token for namespace
  writes within its `ns:{namespace}:write` scopes.

## [0.2.0] - 2026-10-05

### Added
- `fabricgate.models.api.responses.UserProfileResponse` (`username`,
  `namespace`, `email`, `created_at`) and the `GET /users/me` success-response
  schema that references it. Same fields as before, so
  additive for clients.
  - Wire note: `created_at` is now serialized by pydantic like every other
    response model, so a UTC timestamp reads `...Z` instead of `...+00:00`.
    Both are RFC 3339 and parse to the same instant.
- OpenAPI success-response schemas for 14 registry operations that were
  previously documented as `schema: {}`. Documentation only:
  the wire format, status codes of JSON routes and error responses are
  unchanged. 11 component schemas are added (`DesignDetailResponse`,
  `VersionDetailResponse`, `VersionSummary`, `ApiPlatformEntry`,
  `ArtifactInfo`, `AttestationInfo`, `ShellDependency`, `SpeedGrade`,
  `PublishResponse`, `PlatformAddResponse`, `UsernameSetupResponse`).
  - JSON bodies now reference their models: design detail, version detail,
    publish (`201`), yank, platform add (`201`), `POST /users/me/username`,
    `GET /users/me/designs` (`DesignSummary[]`), namespace create / get /
    verify (`NamespaceResponse`), namespace quota get / patch (`QuotaResponse`).
  - `GET .../platforms/{board_id}/{runtime}` (platform manifest) is documented
    as `200 application/x-yaml` (string) instead of `application/json`.
  - `GET .../artifacts/{filename}` is documented as `307` (redirect to the
    download URL) instead of `200`; the server already answered `307`.
  - `GET /users/me` stays undocumented (no public model yet).

### Removed
- **BREAKING (Registry API)**: `POST /api/v1/users/me/username` and its models
  `fabricgate.models.api.requests.UsernameSetupRequest` /
  `fabricgate.models.api.responses.UsernameSetupResponse` are removed.
  Usernames are set automatically at the first OAuth login,
  and no client calls this endpoint (the CLI/SDK never did). The endpoint also
  accepted an existing namespace's name as a new username, which granted write
  access to that namespace. The registry now answers `404`.
- **BREAKING (models)**: `ErrorCode.STATS_PRIVATE` is removed.
  The registry has no private namespaces and never returned this code; the
  download-stats routes are public, and a suspended namespace answers
  `403 NAMESPACE_SUSPENDED` as before. The wire format is unchanged
  (`ErrorDetail.code` is a plain string); only code that references the enum
  member breaks.
  - OpenAPI: the `GET /api/v1/namespaces/{namespace}/stats` description no
    longer says "public for non-private namespaces" (regenerated; no schema
    change).

## [0.1.3] - 2026-09-24

### Fixed
- `POST /api/v1/oauth/token` success body: the client now reads the standard
  OAuth token response (RFC 6749 §5.1: `access_token`, `expires_in`, `scope`,
  `refresh_token`), which is what the registry returns. `expires_at` is
  computed client-side as receipt time + `expires_in`, `scopes` is
  `scope.split()`. The flat `{token, expires_at, scopes}` shape the client
  previously required is still accepted. `refresh_token` is kept in the stored
  credentials (new optional field; no refresh grant is sent yet).
- Error bodies in the raw OAuth form (RFC 6749 §5.2,
  `{"error": "authorization_pending", "error_description": "…"}`) are mapped to
  the error envelope with `code = error.upper()` (e.g. `AUTHORIZATION_PENDING`,
  `SLOW_DOWN`) instead of surfacing as a network error. Applies to every
  endpoint; enveloped errors are unchanged.

## [0.1.2] - 2026-09-24

### Added
- `ArtifactInfo.source` (`"registry" | "external"`, optional) on
  `VersionDetailResponse.platforms[].artifacts[]` / design detail. `"external"`
  marks an artifact published by URL (`fabricgate push --artifact-url`): the
  registry fetched it once at publish time to verify the manifest `sha256` and
  the download endpoint answers `307` to that URL. Additive only; older servers
  omit it and tolerant readers yield `null`. `pull` needs no change.
- Publish request (multipart): new text part
  `platform:{board_id}/{runtime}:artifact-url:{filename}` (body = the `https`
  URL) on `POST .../versions/{version}`, and `artifact-url:{filename}` on the
  incremental add route `POST .../versions/{version}/platforms/{board_id}/{runtime}`.
  For that filename the client sends no `artifact:{filename}` part and requests
  no upload ticket; both for one file → `400 INVALID_REQUEST`. Server-side
  validation: `https` only, no userinfo, ≤ 2048 chars, operator host allowlist,
  per-hop redirect checks, fetch size cap (`413 PAYLOAD_TOO_LARGE`), digest
  compared to the manifest (`400 DIGEST_MISMATCH`). External bytes do not count
  toward the namespace storage quota. `openapi.*` is regenerated from the
  registry app and lands in a follow-up once it pins this model revision.

## [0.1.1] - 2026-09-15

No contract changes.

## [0.1.0] - 2026-09-15

Initial public release. Includes the contract changes made before the
repository was published.

### Changed
- **BREAKING (Platform Manifest)**: runtime discriminator `micropynq` renamed to
  `nanopynq` (ADR-015). No alias or deprecation period; manifests declaring
  `runtime: micropynq` are rejected. `$defs/MicropynqManifest` and related
  schema definitions are renamed to `Nanopynq*`. Registry rows are migrated
  in place (`platforms.runtime`).
- Client-consumed API response models switched from `extra="forbid"` to
  `extra="ignore"` (tolerant reader, ADR-014). Additive response-field
  changes no longer break released CLI/SDK clients **from this version on**.
  OpenAPI response schemas drop `additionalProperties: false` accordingly
  (regenerated); request validation and local file-format schemas
  (design-index / platform-manifest / board-db) remain strict and unchanged.
- Client resolution (`docs/specs/client-behavior.md` §6) — pull 時のプラットフォーム解決に
  family fallback（exact miss 時に board-db の `device_family` で
  `generic-{device_family}/{runtime}` を再解決）を導入し、旧 §6 の
  「pull 時 generic フォールバック MUST NOT」規範を撤回。
  wire 契約（OpenAPI / JSON Schema）は無変更で、従来エラー（exit 5）だったケースが
  成功に変わる方向のみの変化。由来は `fallback_from`（加算的 optional）で観測可能。
  根拠: `docs/specs/client-behavior.md` §6。

### Added
- `PlatformEntry.attestation` (`{transparency_log_url: string} | null`) on
  `VersionDetailResponse.platforms[]` — attestation **presence** signal for the
  trust badges UI (UI-TRUST-001). Additive only; `null` for platforms whose
  manifest declares no attestation (existing rows stay `null`, no backfill).
  The registry does not verify the attestation; clients verify locally via
  `fabricgate pull --verify-attestation`. Note: the version-detail endpoint is
  currently exposed with `response_model=None`, so the OpenAPI snapshot /
  generated client are unchanged by this addition (documented in
  `docs/specs/registry-api.md`).
  **既知の互換性注意（デプロイ順序）**: 本フィールドを返す registry に対し、
  本変更より前のモデルを持つ v0.x 以前の CLI/SDK は `VersionDetailResponse` が
  `extra="forbid"` のため version detail のパース（`client.get_version()`）に
  失敗する。**クライアント更新を registry 更新より先行させること。**
  リポジトリ内クライアントは puller strip（`_version_detail_to_index`）で対応済み。
  恒久策はクライアント消費レスポンスモデルの extra ポリシー forbid → ignore として
  ADR-014 で決定済み（上記 Changed 参照）。本注記は ADR-014 より前の
  v0.x クライアント世代にのみ適用される。
- Admin moderation endpoints (operator yank / namespace suspend) —
  `POST/DELETE /api/v1/admin/namespaces/{namespace}/designs/{design}/versions/{version}/yank`,
  `POST/DELETE /api/v1/admin/namespaces/{namespace}/suspend` (`platform:admin`, idempotent)
- `yanked_by` field (`"owner" | "operator" | null`) on `YankResponse` / `VersionDetailResponse`
- `NamespaceSuspendResponse` schema — `{namespace, status, suspended}`
- New error codes: `NAMESPACE_SUSPENDED` (403 on any access to a suspended namespace),
  `OPERATOR_YANKED` (403 when the owner tries to modify an operator-yanked version)
- Wire-format JSON Schemas (draft 2020-12) under `docs/contracts/schemas/`:
  `design-index.schema.json`, `platform-manifest.schema.json`, `board-db.schema.json`.
  Generated from the Pydantic models via `scripts/extract_schemas.py`;
  drift-gated in CI. Enables new-language SDK codegen against the file formats.

## Contract schema history before the public repository

The entries below are versions of the API contract schema, recorded before
this repository existed. Their numbers are not `fabricgate` package releases:
contract schema 0.4.0 (2026-06-11) is unrelated to package v0.4.0
(2026-10-06).

### [0.4.0] - 2026-06-11

#### Changed
- `GET /api/v1/health` — response schema updated from `{status: string}` to
  `HealthResponse` with `status`, `database`, and `storage` fields.
  Returns HTTP 503 when any component is degraded.

#### Added
- `ComponentHealth` schema — `{status: "ok"|"error"}`
- `HealthResponse` schema — `{status: "ok"|"degraded", database: ComponentHealth, storage: ComponentHealth}`

### [0.3.0] - 2026-03-25

#### Added
- `DesignSummary.version_count` — number of published versions per design
- `DesignSummary.download_count` — download counter per design (stub: always 0)
- `RegistryStatsResponse.total_versions` — total published version count

### [0.2.0] - 2026-03-25

#### Added
- Full OpenAPI 3.1.0 snapshot with all 21 endpoints (auth, designs, namespaces, health)
- `openapi.json` derived file for Swagger UI and frontend codegen
- Frontend TypeScript client generated via `openapi-typescript-codegen`
- CI contract-drift detection job
- Taskfile tasks: `generate-openapi`, `generate-frontend-client`, `generate-api`

### [0.1.0] - 2026-03-22

#### Added
- Initial health check endpoint (`GET /api/v1/health`)
