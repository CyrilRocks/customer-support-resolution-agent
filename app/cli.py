"""Typer CLI for seeding, policy ingestion, interactive runs, crash recovery, and evals."""

import typer
from rich.console import Console
from rich.table import Table

from app.db.models import Ticket
from app.db.session import SessionLocal, init_db
from app.policies.rag import ingest_policy_catalog
from app.workflows.graph import recover_stalled_runs, start_workflow_run
from scripts.seed_data import seed_all

cli_app = typer.Typer(help="ResolveGuard Customer Support Resolution Agent CLI")
console = Console()


@cli_app.command("seed")
def cmd_seed() -> None:
    """Initialize schema and seed synthetic customers, orders, returns, shipments, and policies."""
    init_db()
    with SessionLocal() as db:
        counts = seed_all(db)
    console.print("[green]Seeded database successfully:[/green]", counts)


@cli_app.command("ingest-policies")
def cmd_ingest() -> None:
    """Ingest and embed versioned policy documents."""
    init_db()
    with SessionLocal() as db:
        counts = ingest_policy_catalog(db)
    console.print("[green]Ingested policy catalog:[/green]", counts)


@cli_app.command("run")
def cmd_run(
    customer_id: str = typer.Option("cust_alice", help="Authenticated customer ID"),
    message: str = typer.Option(..., help="Customer complaint text"),
    order_id: str | None = typer.Option(None, help="Optional explicit order ID"),
    mode: str = typer.Option("multi_agent", help="multi_agent or single_agent"),
) -> None:
    """Run a support workflow directly from the terminal."""
    init_db()
    with SessionLocal() as db:
        ticket = Ticket(
            id=f"tkt_cli_{customer_id}",
            customer_id=customer_id,
            order_id=order_id,
            category="cli",
            summary=message,
        )
        existing = db.get(Ticket, ticket.id)
        if existing:
            ticket = existing
        else:
            db.add(ticket)
            db.commit()
        run = start_workflow_run(db, ticket=ticket, message=message, workflow_mode=mode)
        table = Table(title=f"Workflow Run {run.id}")
        table.add_column("Field", style="cyan")
        table.add_column("Value")
        table.add_row("Status", run.status)
        table.add_row("Category", str(run.complaint_category))
        table.add_row("Mode", run.workflow_mode)
        table.add_row("Response", (run.structured_state or {}).get("final_response", ""))
        console.print(table)


@cli_app.command("recover")
def cmd_recover() -> None:
    """Reconcile stalled or crashed refund operations."""
    init_db()
    with SessionLocal() as db:
        res = recover_stalled_runs(db)
    console.print("[yellow]Recovery results:[/yellow]", res)


if __name__ == "__main__":
    cli_app()
