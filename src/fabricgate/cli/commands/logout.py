"""fabricgate logout command."""

from __future__ import annotations

import json

import click

from fabricgate.cli.exit_codes import exit_with
from fabricgate.cli.formatting import sanitize, sanitize_lines
from fabricgate.client.auth import delete_credentials, load_credentials
from fabricgate.client.errors import FailureKind
from fabricgate.client.registry_client import NetworkError, RegistryClient, RegistryError
from fabricgate.models.api.errors import ErrorCode

_STORE_NAMES = {"keyring": "the OS keychain", "file": "~/.fabricgate/credentials.json"}
_KNOWN_CODES = frozenset(
    {
        *ErrorCode,
        # OAuth errors (RFC 6749 §5.2, RFC 7009 §2.2.1) that are not the registry's, upper-cased as the client does.
        "INVALID_CLIENT",
        "UNAUTHORIZED_CLIENT",
        "UNSUPPORTED_GRANT_TYPE",
        "UNSUPPORTED_TOKEN_TYPE",
        "SERVER_ERROR",
        "TEMPORARILY_UNAVAILABLE",
    }
)
"""The error codes the warning shows. Any other code is text the server wrote, which could be (part of) the token."""


def _saved_refresh_token(registry: str) -> str | None:
    """The refresh token saved for *registry* (not ``FABRICGATE_TOKEN``), or None."""
    try:
        cred = load_credentials(registry, include_env=False)
    except (OSError, ValueError):
        return None  # delete_credentials reports the store it cannot read
    return cred.refresh_token if cred else None


def _reason(exc: Exception) -> str:
    """Why revoking failed, without the text the server wrote (an error description, a redirect's Location)."""
    if isinstance(exc, RegistryError) and exc.status_code:
        code = exc.error.error.code if exc.error else ""
        return f"HTTP {exc.status_code} {code}" if code in _KNOWN_CODES else f"HTTP {exc.status_code}"
    if isinstance(exc, NetworkError) and not str(exc).startswith("Network error"):
        # A redirect or another 2xx, whose message quotes the server's headers. A transport failure names only the
        # host and the cause.
        return "an unexpected response from the registry, such as a redirect"
    return str(exc)


def _revoke(registry: str, refresh_token: str) -> bool:
    """Best effort: whether the registry confirmed revoking *refresh_token*. If it did not, say why on stderr."""
    try:
        # credentials=True: the token goes in the body, so plain http to another host is refused (#223).
        with RegistryClient(base_url=registry, credentials=True) as client:
            client.revoke_token(refresh_token)
        return True
    except Exception as exc:
        # Not only RegistryError: the credentials are gone already, and an unusable proxy setting, for one, is a
        # ValueError.
        reason = _reason(exc)
    # Not "was not revoked": a 500 can follow a revocation, and a timeout can come after the registry acted.
    click.echo(
        f"⚠ Warning: the registry did not confirm that the refresh token was revoked ({sanitize(reason)}). "
        "It may stay valid until it expires.",
        err=True,
    )
    return False


@click.command(name="logout")
@click.option(
    "--registry",
    default=None,
    help="Registry API base URL, including /api/v1 (default: https://registry.fabricgate.dev/api/v1).",
)
@click.pass_obj
def logout_cmd(obj: dict[str, object], registry: str | None) -> None:
    """Remove the credentials saved for the registry and revoke their refresh token there.

    Revoking is best effort: the credentials are removed even when the registry
    cannot be reached. An access token stays valid until it expires.
    """
    reg: str = registry or str(obj["registry"])
    # Read before the removal and revoked after it, so a registry that does not answer cannot keep the login.
    refresh_token = _saved_refresh_token(reg)
    revoked = False
    # Removing sends nothing, so a login for a registry the other commands refuse (plain http, #223) is removed too.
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
    finally:
        # Also when the removal failed: the file entry, and with it the only copy of the token, may be gone already.
        if refresh_token:
            revoked = _revoke(reg, refresh_token)

    if obj["json"]:
        click.echo(json.dumps({"registry": reg, "removed_from": removed}, indent=2))
    elif removed:
        stores = " and ".join(_STORE_NAMES[store] for store in removed)
        click.echo(f"Logged out of {reg}: removed the saved credentials from {stores}.")
        if revoked:
            click.echo("Revoked the refresh token at the registry.")
    else:
        click.echo(f"No saved credentials for {reg}.")
