"""fabricgate yank command — version yank (soft-delete)."""

from __future__ import annotations

import json

import click

from fabricgate.cli.exit_codes import sdk_errors
from fabricgate.cli.formatting import sanitize
from fabricgate.sdk import api as sdk_api


@click.command(name="yank")
@click.argument("design_ref")
@click.argument("versions", nargs=-1)
@click.option("--reason", default="", help="Reason for yanking.")
@click.pass_obj
def yank_cmd(
    obj: dict[str, object],
    design_ref: str,
    versions: tuple[str, ...],
    reason: str,
) -> None:
    """Yank (soft-delete) one or more versions."""
    reg: str = str(obj["registry"])
    version_list = list(versions) if versions else None
    with sdk_errors():
        results = sdk_api.yank(
            design_ref,
            version_list,
            reason=reason,
            registry=reg,
        )

    if obj["json"]:
        click.echo(json.dumps([r.model_dump(mode="json") for r in results], indent=2))
    else:
        count = len(results)
        if count == 1:
            click.echo("\n" + sanitize(f"Yanking {results[0].name}:{results[0].version} ..."))
        else:
            click.echo("\n" + sanitize(f"Yanking {count} versions of {results[0].name} ..."))
        for r in results:
            if r.status == "skipped":
                why = " (already yanked)" if r.yanked else ""
                click.echo(sanitize(f"  - skipped  {r.name}:{r.version}{why}"))
            else:
                click.echo(sanitize(f"  \u2713 yanked  {r.name}:{r.version}"))
        # A skipped version keeps its own reason: show the one given only if a version took it.
        if reason and any(r.status != "skipped" for r in results):
            click.echo(f"  Reason: {sanitize(reason)}")
