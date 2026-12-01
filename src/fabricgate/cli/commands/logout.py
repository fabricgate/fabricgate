"""fabricgate logout command."""

from __future__ import annotations

import json

import click

from fabricgate.cli.exit_codes import exit_with
from fabricgate.cli.formatting import sanitize_lines
from fabricgate.client.auth import delete_credentials
from fabricgate.client.errors import FailureKind

_STORE_NAMES = {"keyring": "the OS keychain", "file": "~/.fabricgate/credentials.json"}


@click.command(name="logout")
@click.option(
    "--registry",
    default=None,
    help="Registry API base URL, including /api/v1 (default: https://registry.fabricgate.dev/api/v1).",
)
@click.pass_obj
def logout_cmd(obj: dict[str, object], registry: str | None) -> None:
    """Remove the credentials saved for the registry.

    The token is not revoked at the registry. No request is sent.
    """
    reg: str = registry or str(obj["registry"])
    # Nothing is sent, so a login for a registry the other commands refuse (plain http, #223) can be removed too.
    try:
        removed = delete_credentials(reg)
    except ValueError:
        # Not {exc}: pydantic's message quotes the stored entries, tokens included.
        click.echo(
            "Cannot update stored credentials: ~/.fabricgate/credentials.json is damaged. "
            "Fix or delete ~/.fabricgate/credentials.json.",
            err=True,
        )
        exit_with(FailureKind.INVALID)
    except OSError as exc:
        click.echo(sanitize_lines(f"Cannot remove the saved credentials: {exc}"), err=True)
        exit_with(FailureKind.INFRA)

    if obj["json"]:
        click.echo(json.dumps({"registry": reg, "removed_from": removed}, indent=2))
    elif removed:
        stores = " and ".join(_STORE_NAMES[store] for store in removed)
        click.echo(f"Logged out of {reg}: removed the saved credentials from {stores}.")
    else:
        click.echo(f"No saved credentials for {reg}.")
