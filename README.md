# FabricGate

[![PyPI](https://img.shields.io/pypi/v/fabricgate.svg)](https://pypi.org/project/fabricgate/)
[![Python](https://img.shields.io/pypi/pyversions/fabricgate.svg)](https://pypi.org/project/fabricgate/)
[![CI](https://github.com/fabricgate/fabricgate/actions/workflows/ci.yaml/badge.svg)](https://github.com/fabricgate/fabricgate/actions/workflows/ci.yaml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

**Discover, pull and verify FPGA designs for your board — one command, any runtime.**

FabricGate is a package registry for FPGA designs (bitstreams plus the metadata a runtime needs to load them). This repository contains the client side: the `fabricgate` CLI, the Python SDK, the shared data models, and the public API contracts. The hosted registry lives at `https://registry.fabricgate.dev`.

> **Status: pre-1.0.** The registry lists a reference design, official [nanopynq](https://github.com/fabricgate/nanopynq) sample designs (Tang Nano 9K / 20K), and an index of community PYNQ overlays. Interfaces may still change before 1.0; every change to the public contracts, breaking ones included, is recorded in `docs/contracts/CHANGELOG.md`.

## Install

```sh
pip install fabricgate
```

Python 3.11 or newer. `fgate` is installed as a short alias of `fabricgate`. To keep the CLI out of your project's environment, `uv tool install fabricgate` works too.

HTTPS certificates are verified against the operating system's trust store, not a bundled `certifi` list. If `SSL_CERT_FILE` or `SSL_CERT_DIR` is set, that CA bundle is used instead. A minimal container image may ship without system CA certificates; install them (for example the `ca-certificates` package) or point `SSL_CERT_FILE` at a bundle.

## Three steps to a running design

```sh
# 1. Find a design for your board
fabricgate search --platform tangnano9k/programmer hello

# 2. Pull it (bitstream + manifest, digests verified on download)
fabricgate pull fabricgate/hello:1.0.0 --platform tangnano9k/programmer

# 3. Write it to the board with the tool you already use
openFPGALoader -b tangnano9k hello-1.0.0/hello.fs
```

`fabricgate/hello` is the reference design, an LED counter for the Sipeed Tang Nano 9K; the CLI does not write to the board itself (for official `nanopynq` sample designs on Tang Nano 9K / 20K, [fabricgate.dev](https://fabricgate.dev) also offers in-browser WebAssembly simulation and WebUSB SRAM programming in desktop Chrome or Edge). For a PYNQ board, pull with a platform such as `pynq-z2/pynq` and load the `.bit` with `pynq.Overlay`. Run `fabricgate search` to see what is published. The `--platform` value is `<board>/<runtime>`; the resolution rules, including the `generic-<device>` fallback, are in section 6 of `docs/specs/client-behavior.md`.

## What the CLI can do

| Command | Purpose |
|---|---|
| `search`, `info`, `diff`, `stats`, `watch` | discover designs and track updates |
| `pull`, `verify`, `list` | download with digest verification, re-verify, inspect the local cache (`list --remote [--namespace <ns>]` lists designs on the registry) |
| `build`, `push`, `yank`, `deprecate` | publish your own designs (`build` generates the Platform Manifest and Design Index from a build directory) |
| `login`, `logout`, `token`, `quota`, `webhook`, `license-check` | account, automation and policy helpers |
| `bridge` | let a web page you pair with use the Jupyter kernels of a board on your LAN, through `127.0.0.1` (see section 3.15 of `docs/specs/cli-specification.md`) |

`fabricgate --json` gives machine-readable output for every command.

The global options `--registry`, `--platform` and `--cache-dir` (given before the command, as in `fabricgate --registry <url> pull ...`) can also be set in the environment:

| Option | Environment variable | Default |
|---|---|---|
| `--registry` | `FG_REGISTRY` | `https://registry.fabricgate.dev/api/v1` (the base URL includes the `/api/v1` prefix) |
| `--platform` | `FG_PLATFORM` | none |
| `--cache-dir` | `FG_CACHE_DIR` | `~/.fabricgate/cache` |

### Publishing from CI

Create an API key once with an interactive login, then hand it to CI in `FABRICGATE_TOKEN`. When the variable is set (and not empty), the commands that use credentials (`push`, `yank`, `list --remote`, `quota` and so on) send it instead of the credentials `fabricgate login` stored, and it never shows up in logs, `--json` output or error messages. `search`, `info`, `stats`, `diff`, `watch` and `license-check` use no credentials. `pull` does not send the variable; it sends only the credentials `fabricgate login` stored for that registry, if any.

```sh
fabricgate login
fabricgate token create --name ci-pipeline --scopes ns:<your-namespace>:write --expires 90d
```

```yaml
# .github/workflows/publish.yml
- run: pip install fabricgate
- run: fabricgate push ./my-design/
  env:
    FABRICGATE_TOKEN: ${{ secrets.FABRICGATE_TOKEN }}
```

An API key covers writes to its namespace (`push`, `yank`, `deprecate`); key management (`fabricgate token`) still needs `fabricgate login`. `fabricgate webhook` needs `ns:<namespace>:admin`, which an API key cannot carry, so the registry refuses a key there with 403 (the registry does not serve webhooks yet and answers 404 for now). Pass `--namespace` to `list --remote` and `quota`, since the CLI cannot tell a key's namespace. The `--token` flag is not implemented yet.

## Supported boards and runtimes

The bundled Board DB (`src/fabricgate/data/board-db/official.yaml`) currently knows these boards:

| Board | Device | Runtime |
|---|---|---|
| `pynq-z1`, `pynq-z2` | xc7z020 | `pynq` |
| `ebaz4205` | xc7z010 | `linux-fpgamgr` |
| `te0802-2cg` | xczu2cg | `linux-fpgamgr` |
| `zcu104` | xczu7ev | `pynq`, `linux-fpgamgr` |
| `zcu106` | xczu7ev | `pynq` |
| `zcu102` | xczu9eg | `pynq` |
| `ultra96-v2` | xczu3eg | `pynq` |
| `pynq-zu` | xczu5eg | `pynq` |
| `kv260`, `kr260` | xck26 | `pynq` |
| `zcu111`, `rfsoc2x2` | xczu28dr | `pynq` |
| `rfsoc4x2`, `zcu208` | xczu48dr | `pynq` |
| `zcu216` | xczu49dr | `pynq` |
| `tangnano9k` | gw1n-9c | `nanopynq`, `programmer` |
| `tangnano4k` | gw1ns-4 | `nanopynq`, `programmer` |
| `tangnano20k` | gw2a-18c | `nanopynq`, `programmer` |
| `tangmega138kpro` | gw5ast-138c | `nanopynq`, `programmer` |
| `shrike-lite` | slg47910 | `programmer` |
| `pico-ice` | iCE40UP5K | `nanopynq` (a Board DB entry only; nanopynq does not drive this board yet) |
| `generic-xc7z020`, `generic-xczu7ev` | — | device-level fallback for boards not yet listed |

A board that is not in this table still works when a design publishes that exact `<board>/<runtime>` platform; only automatic `device_family` lookup in `fabricgate build` and the `generic-<device>` fallback need the board to be listed. Adding a board is a data change; see [CONTRIBUTING.md](CONTRIBUTING.md).

The `nanopynq` runtime is for small boards that [nanopynq](https://github.com/fabricgate/nanopynq) drives from a host PC over USB: the Sipeed Tang Nano 4K, 9K and 20K and the Tang Mega 138K Pro. A `nanopynq` platform carries the bitstream and a `.npq` design file, which nanopynq reads; `fabricgate push` only checks a few of its fields before sending it (see `docs/contracts/CHANGELOG.md`, 0.7.0).

## SDK

```python
from fabricgate.sdk import api

result = api.pull("fabricgate/hello:1.0.0", platform="tangnano9k/programmer")
print(result.artifacts)
```

The SDK wraps the same client the CLI uses. See `docs/specs/client-behavior.md` for the resolution and caching rules.

## Public contracts

`docs/contracts/` is the source of truth for the registry's public API:

- `openapi.yaml` / `openapi.json` — Registry HTTP API
- `schemas/design-index.schema.json`, `schemas/platform-manifest.schema.json`, `schemas/board-db.schema.json` — wire formats
- `CHANGELOG.md` — contract changes and migration notes

Specifications for the CLI, client behaviour and data formats are in `docs/specs/`.

## Self-hosting and the registry implementation

The registry server is operated as a hosted service and its implementation is not published at this stage. Everything a client needs to interoperate — API, schemas, error formats — is in this repository, so alternative implementations are possible.

## Contributing, security, license

- [CONTRIBUTING.md](CONTRIBUTING.md) — development setup, tests, pull requests
- [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md) — Contributor Covenant 2.1
- [SECURITY.md](SECURITY.md) — how to report a vulnerability
- [LICENSE](LICENSE) — MIT

The license covers the code in this repository. Use of the hosted service (`fabricgate.dev` and the registry) is subject to its [Terms of Service](https://fabricgate.dev/terms) and [Privacy Policy](https://fabricgate.dev/privacy).

## Verifying what you install

Every release is published from this repository via PyPI Trusted Publishing and carries a GitHub build-provenance attestation:

```sh
pip download --no-deps fabricgate==<version>
gh attestation verify fabricgate-<version>-py3-none-any.whl --repo fabricgate/fabricgate
```

Releases up to 0.7.0 were built before this repository moved from `harurun78/fabricgate` to `fabricgate/fabricgate`, and their attestations stay with the old owner:

```sh
pip download --no-deps fabricgate==0.7.0
gh attestation verify fabricgate-0.7.0-py3-none-any.whl --owner harurun78 \
  --signer-workflow harurun78/fabricgate/.github/workflows/release.yaml
```
