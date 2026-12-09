"""fabricgate deprecate command."""

from __future__ import annotations

import json

import click

from fabricgate.cli.exit_codes import sdk_errors
from fabricgate.cli.formatting import sanitize
from fabricgate.sdk import api as sdk_api


@click.command(name="deprecate")
@click.option("--undo", is_flag=True, help="Clear deprecated state instead of setting it.")
@click.option("--message", default="", help="Deprecation message.")
@click.option("--successor", default=None, help="Version (X.Y.Z) of the same design to use instead.")
@click.argument("design_ref")
@click.argument("versions", nargs=-1)
@click.pass_obj
def deprecate_cmd(
    obj: dict[str, object],
    undo: bool,
    message: str,
    successor: str | None,
    design_ref: str,
    versions: tuple[str, ...],
) -> None:
    """Deprecate or undeprecate one or more versions."""
    reg: str = str(obj["registry"])
    version_list = list(versions) if versions else None

    if undo and message:
        raise click.UsageError("--message cannot be used with --undo.")
    if undo and successor:
        raise click.UsageError("--successor cannot be used with --undo.")
    if not undo and not message.strip():
        raise click.UsageError("--message is required unless --undo is used.")

    with sdk_errors():
        if undo:
            results = sdk_api.undeprecate(
                design_ref,
                version_list,
                registry=reg,
            )
        else:
            results = sdk_api.deprecate(
                design_ref,
                version_list,
                message=message,
                successor=successor,
                registry=reg,
            )

    if obj["json"]:
        click.echo(json.dumps([r.model_dump(mode="json") for r in results], indent=2))
        return

    count = len(results)
    action = "Undeprecating" if undo else "Deprecating"
    if count == 1:
        click.echo("\n" + sanitize(f"{action} {results[0].name}:{results[0].version} ..."))
    else:
        click.echo("\n" + sanitize(f"{action} {count} versions of {results[0].name} ..."))

    marker = "undeprecated" if undo else "deprecated"
    for result in results:
        if result.status == "skipped":
            reasons = [why for why, on in (("yanked", result.yanked), ("already deprecated", result.deprecated)) if on]
            why = f" ({', '.join(reasons)})" if reasons else ""
            click.echo(sanitize(f"  - skipped  {result.name}:{result.version}{why}"))
        else:
            click.echo(sanitize(f"  ✓ {marker}  {result.name}:{result.version}"))

    # A skipped version keeps its own message and successor: show those given only if a version took them.
    if not undo and any(result.status != "skipped" for result in results):
        if message:
            click.echo(f"  Message: {sanitize(message)}")
        if successor:
            click.echo(f"  Successor: {sanitize(successor)}")
