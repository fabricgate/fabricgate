"""fabricgate token command — API key management."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import click

from fabricgate.cli.exit_codes import sdk_errors
from fabricgate.cli.formatting import sanitize
from fabricgate.sdk import api as sdk_api


@click.group(name="token")
@click.pass_obj
def token_group(obj: dict[str, object]) -> None:
    """Manage API keys for CI/CD and automation."""


@token_group.command(name="create")
@click.option("--name", required=True, help="Human-readable name for the API key.")
@click.option("--scopes", default=None, help="Comma-separated scopes (default: public:read).")
@click.option("--expires", default=None, help="Expiry: ISO 8601 date/datetime (UTC if no offset) or e.g. 90d.")
@click.pass_obj
def token_create_cmd(
    obj: dict[str, object],
    name: str,
    scopes: str | None,
    expires: str | None,
) -> None:
    """Create a new API key."""
    reg: str = str(obj["registry"])
    with sdk_errors():
        result = sdk_api.token_create(
            name=name,
            scopes=scopes,
            expires=expires,
            registry=reg,
        )

    if obj["json"]:
        click.echo(json.dumps(result.model_dump(mode="json"), indent=2))
    else:
        expires_str = str(result.expires_at) if result.expires_at else "(never)"
        click.echo(f"  Name:    {sanitize(result.name)}")
        click.echo(f"  Scopes:  {sanitize(', '.join(result.scopes))}")
        click.echo(f"  Expires: {expires_str}")
        click.echo(f"\n  Token: {sanitize(result.key)}\n")
        click.echo(
            "  \u26a0  This token is shown only once. Store it in a safe place.",
            err=True,
        )


@token_group.command(name="list")
@click.pass_obj
def token_list_cmd(obj: dict[str, object]) -> None:
    """List all API keys."""
    reg: str = str(obj["registry"])
    with sdk_errors():
        keys = sdk_api.token_list(registry=reg)

    if obj["json"]:
        click.echo(json.dumps([k.model_dump(mode="json") for k in keys], indent=2))
    else:
        if not keys:
            click.echo("No API keys found.")
            return
        # Table header
        now = datetime.now(tz=UTC)
        click.echo(f"{'ID':<5} {'NAME':<20} {'SCOPES':<30} {'STATUS':<8} {'EXPIRES':<16} {'LAST USED'}")
        for k in keys:
            if k.revoked_at:
                status = "revoked"
            # A timestamp without an offset cannot be compared with an aware one: read it as UTC.
            elif k.expires_at and k.expires_at.replace(tzinfo=k.expires_at.tzinfo or UTC) <= now:
                status = "expired"
            else:
                status = "active"
            expires = str(k.expires_at.date()) if k.expires_at else "(never)"
            last_used = str(k.last_used_at.date()) if k.last_used_at else "(never)"
            scopes = sanitize(", ".join(k.scopes))
            click.echo(f"{k.id:<5} {sanitize(k.name):<20} {scopes:<30} {status:<8} {expires:<16} {last_used}")


@token_group.command(name="revoke")
@click.argument("token_id", type=int)
@click.option("--force", is_flag=True, help="Skip confirmation prompt.")
@click.pass_obj
def token_revoke_cmd(
    obj: dict[str, object],
    token_id: int,
    force: bool,
) -> None:
    """Revoke an API key."""
    # --json implies --force: it is meant for scripts, where a prompt would block on
    # stdin and its text would corrupt the JSON on stdout.
    if not force and not obj["json"]:
        if not click.confirm(f"Revoke API key (id: {token_id})?", default=False):
            raise click.exceptions.Exit(0)  # declined at the prompt: not a failure

    reg: str = str(obj["registry"])
    with sdk_errors():
        sdk_api.token_revoke(token_id, registry=reg)

    if obj["json"]:
        click.echo(json.dumps({"revoked": True, "id": token_id}))
    else:
        click.echo("Revoked.")
