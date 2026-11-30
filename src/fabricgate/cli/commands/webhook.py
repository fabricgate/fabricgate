"""fabricgate webhook command — webhook management."""

from __future__ import annotations

import json

import click

from fabricgate.cli.exit_codes import sdk_errors
from fabricgate.cli.formatting import sanitize
from fabricgate.sdk import api as sdk_api


# Hidden until the registry implements the webhooks endpoints: the hosted
# service answers 404 for every call these subcommands make, so the group is
# kept out of `--help` rather than advertising a surface that cannot work.
# See https://github.com/fabricgate/fabricgate/issues/6
@click.group(name="webhook", hidden=True)
@click.pass_obj
def webhook_group(obj: dict[str, object]) -> None:
    """Manage webhooks for namespace event notifications."""


@webhook_group.command(name="create")
@click.option("--namespace", required=True, help="Namespace to create the webhook in.")
@click.option("--url", required=True, help="HTTPS URL to receive deliveries.")
@click.option("--events", required=True, help="Comma-separated event types.")
@click.option("--design", default=None, help="Filter events to a specific design.")
@click.pass_obj
def webhook_create_cmd(
    obj: dict[str, object],
    namespace: str,
    url: str,
    events: str,
    design: str | None,
) -> None:
    """Create a new webhook."""
    reg: str = str(obj["registry"])
    with sdk_errors():
        result = sdk_api.webhook_create(
            namespace=namespace,
            url=url,
            events=events,
            design=design,
            registry=reg,
        )

    if obj["json"]:
        click.echo(json.dumps(result.model_dump(mode="json"), indent=2))
    else:
        click.echo(f"  ID:     {result.id}")
        click.echo(f"  URL:    {sanitize(result.url)}")
        click.echo(f"  Events: {sanitize(', '.join(result.events))}")
        if result.design:
            click.echo(f"  Design: {sanitize(result.design)}")
        click.echo(f"  Status: {sanitize(result.status)}")
        click.echo(f"\n  Secret: {sanitize(result.secret)}\n")
        click.echo(
            "  \u26a0  This secret is shown only once. Store it in a safe place.",
            err=True,
        )


@webhook_group.command(name="list")
@click.option("--namespace", required=True, help="Namespace to list webhooks for.")
@click.pass_obj
def webhook_list_cmd(obj: dict[str, object], namespace: str) -> None:
    """List all webhooks for a namespace."""
    reg: str = str(obj["registry"])
    with sdk_errors():
        webhooks = sdk_api.webhook_list(namespace=namespace, registry=reg)

    if obj["json"]:
        click.echo(json.dumps([w.model_dump(mode="json") for w in webhooks], indent=2))
    else:
        if not webhooks:
            click.echo("No webhooks found.")
            return
        click.echo(f"{'ID':<5} {'URL':<40} {'EVENTS':<30} {'STATUS':<10} {'LAST DELIVERED'}")
        for w in webhooks:
            last = str(w.last_delivered_at) if w.last_delivered_at else "(never)"
            events = sanitize(", ".join(w.events))
            click.echo(f"{w.id:<5} {sanitize(w.url):<40} {events:<30} {sanitize(w.status):<10} {last}")


@webhook_group.command(name="delete")
@click.argument("webhook_id", type=int)
@click.option("--namespace", required=True, help="Owning namespace.")
@click.option("--force", is_flag=True, help="Skip confirmation prompt.")
@click.pass_obj
def webhook_delete_cmd(
    obj: dict[str, object],
    webhook_id: int,
    namespace: str,
    force: bool,
) -> None:
    """Delete a webhook."""
    # --json implies --force: it is meant for scripts, where a prompt would block on
    # stdin and its text would corrupt the JSON on stdout.
    if not force and not obj["json"]:
        if not click.confirm(f"Delete webhook (id: {webhook_id})?", default=False):
            raise click.exceptions.Exit(0)  # declined at the prompt: not a failure

    reg: str = str(obj["registry"])
    with sdk_errors():
        sdk_api.webhook_delete(webhook_id, namespace=namespace, registry=reg)

    if obj["json"]:
        click.echo(json.dumps({"deleted": True, "id": webhook_id}))
    else:
        click.echo("Deleted.")


@webhook_group.command(name="test")
@click.argument("webhook_id", type=int)
@click.option("--namespace", required=True, help="Owning namespace.")
@click.pass_obj
def webhook_test_cmd(
    obj: dict[str, object],
    webhook_id: int,
    namespace: str,
) -> None:
    """Send a test delivery to a webhook."""
    reg: str = str(obj["registry"])
    with sdk_errors():
        result = sdk_api.webhook_test(webhook_id, namespace=namespace, registry=reg)

    if obj["json"]:
        click.echo(json.dumps(result.model_dump(mode="json"), indent=2))
    else:
        mark = "\u2713" if result.delivered else "\u2717"
        click.echo(f"  {mark}  Status: {result.status_code}  Duration: {result.duration_ms}ms")


@webhook_group.command(name="deliveries")
@click.argument("webhook_id", type=int)
@click.option("--namespace", required=True, help="Owning namespace.")
@click.option("--limit", type=int, default=None, help="Maximum number of deliveries.")
@click.pass_obj
def webhook_deliveries_cmd(
    obj: dict[str, object],
    webhook_id: int,
    namespace: str,
    limit: int | None,
) -> None:
    """View delivery logs for a webhook."""
    reg: str = str(obj["registry"])
    with sdk_errors():
        deliveries = sdk_api.webhook_deliveries(webhook_id, namespace=namespace, limit=limit, registry=reg)

    if obj["json"]:
        click.echo(json.dumps([d.model_dump(mode="json") for d in deliveries], indent=2))
    else:
        if not deliveries:
            click.echo("No deliveries found.")
            return
        click.echo(f"{'ID':<20} {'EVENT':<30} {'STATUS':<8} {'DURATION':<10} {'DELIVERED AT'}")
        for d in deliveries:
            click.echo(
                f"{sanitize(d.id):<20} {sanitize(d.event):<30} {d.status_code:<8} {d.duration_ms:<10} {d.delivered_at}"
            )
