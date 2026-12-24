"""fabricgate bridge command — local loopback bridge from a browser to a LAN Jupyter server."""

from __future__ import annotations

import asyncio
import contextlib
import json
import signal

import click

from fabricgate.bridge import (
    DEFAULT_ALLOWED_ORIGIN,
    DEFAULT_TIMEOUT,
    PROTOCOL,
    BridgeConfig,
    BridgeError,
    BridgeServer,
    build_config,
)
from fabricgate.cli.exit_codes import EXIT_CODE
from fabricgate.cli.formatting import sanitize
from fabricgate.client.errors import FailureKind


def _announce(server: BridgeServer, config: BridgeConfig, json_output: bool) -> None:
    """Print where the bridge listens and the pairing code. Upstream credentials are never printed."""
    if json_output:
        summary = {
            "protocol": PROTOCOL,
            "url": server.url,
            "port": server.port,
            "target": config.target.base_url,
            "allowed_origins": list(config.allowed_origins),
            "pairing_code": server.pairing_code,
        }
        click.echo(json.dumps(summary))
        return
    click.echo(f"FabricGate bridge listening on {server.url}")
    click.echo(sanitize(f"  Upstream:        {config.target.base_url}"))
    click.echo(sanitize(f"  Allowed origins: {', '.join(config.allowed_origins)}"))
    click.echo(f"  Pairing code:    {server.pairing_code}  (works once; enter it in the browser)")
    click.echo("Press Ctrl+C to stop.")


async def _serve(config: BridgeConfig, json_output: bool) -> None:
    server = BridgeServer(config)
    await server.start()
    try:
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        handled: list[signal.Signals] = []
        for signum in (signal.SIGINT, signal.SIGTERM):
            # Not available on Windows event loops: Ctrl+C then arrives as KeyboardInterrupt.
            with contextlib.suppress(NotImplementedError):
                loop.add_signal_handler(signum, stop.set)
                handled.append(signum)
        try:
            _announce(server, config, json_output)
            await stop.wait()
        finally:
            for signum in handled:
                loop.remove_signal_handler(signum)
    finally:
        await server.close()


@click.command(name="bridge")
@click.option(
    "--target",
    envvar="FG_BRIDGE_TARGET",
    required=True,
    metavar="URL",
    help="Upstream Jupyter server, e.g. http://pynq.local:9090 (env: FG_BRIDGE_TARGET).",
)
@click.option(
    "--token",
    envvar="FG_BRIDGE_TOKEN",
    default=None,
    help="Upstream Jupyter token (env: FG_BRIDGE_TOKEN; prefer the variable, arguments show up in process lists).",
)
@click.option(
    "--password",
    envvar="FG_BRIDGE_PASSWORD",
    default=None,
    help="Upstream Jupyter password, for servers with password login (env: FG_BRIDGE_PASSWORD).",
)
@click.option("--port", type=int, default=0, show_default=True, help="Local port on 127.0.0.1 (0: any free port).")
@click.option(
    "--allow-origin",
    "allow_origins",
    multiple=True,
    metavar="URL",
    help=f"Browser origin allowed to use the bridge; repeatable (default: {DEFAULT_ALLOWED_ORIGIN}).",
)
@click.option("--timeout", type=float, default=DEFAULT_TIMEOUT, show_default=True, help="Upstream timeout in seconds.")
@click.pass_obj
def bridge_cmd(
    obj: dict[str, object],
    target: str,
    token: str | None,
    password: str | None,
    port: int,
    allow_origins: tuple[str, ...],
    timeout: float,
) -> None:
    """Bridge a browser to a Jupyter server on your LAN, through 127.0.0.1.

    Listens on 127.0.0.1 only and relays the Jupyter kernel API (REST and
    WebSocket) to --target for the allowed browser origins. The browser pairs
    once with the code printed at startup. Runs until Ctrl+C or SIGTERM.

    Exits 0 after a clean stop, 3 on an invalid option value, and 4 when the
    upstream server is unreachable or refuses the credentials, or the local
    port cannot be bound.
    """
    try:
        config = build_config(
            target=target, token=token, password=password, port=port, allow_origins=allow_origins, timeout=timeout
        )
    except BridgeError as exc:
        click.echo(sanitize(f"Error: {exc}"), err=True)
        raise click.exceptions.Exit(EXIT_CODE[exc.kind]) from exc

    try:
        asyncio.run(_serve(config, bool(obj["json"])))
    except BridgeError as exc:
        click.echo(sanitize(f"Error: {exc}"), err=True)
        raise click.exceptions.Exit(EXIT_CODE[exc.kind]) from exc
    except OSError as exc:
        click.echo(
            sanitize(f"Error: cannot listen on 127.0.0.1:{port}: {exc.strerror or type(exc).__name__}"), err=True
        )
        raise click.exceptions.Exit(EXIT_CODE[FailureKind.INFRA]) from exc
    except KeyboardInterrupt:
        pass
    click.echo("Bridge stopped.", err=True)
