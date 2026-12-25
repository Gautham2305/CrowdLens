"""Settle model charges that the system could not settle by itself. Run it in the worker container.

    python -m backend.app.llm.settle list
    python -m backend.app.llm.settle release <attempt> --reference "<proof that the provider charged nothing>"
    python -m backend.app.llm.settle accept <attempt> --reference "<why the overrun is understood>"

Look the request up in the provider's usage records first. Releasing money that was charged hides a real cost.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import uuid

from sqlalchemy import select

from backend.app.db.models import LLMSpendAttempt
from backend.app.db.session import get_admin_session
from backend.app.llm.spending import OPEN_STATUSES, acknowledge_overrun, reconcile_no_charge


async def waiting() -> list[dict[str, str]]:
    async with get_admin_session() as db:
        rows = (await db.scalars(select(LLMSpendAttempt).where(LLMSpendAttempt.status.in_((*OPEN_STATUSES, "overrun")))
                                 .order_by(LLMSpendAttempt.created_at).limit(200))).all()
    return [{"attempt": str(row.id), "status": row.status, "since": row.created_at.isoformat(), "model": row.model,
             "reserved_usd": f"{row.reserved_micros / 1_000_000:.6f}", "workspace": str(row.org_id), "run": str(row.run_id)} for row in rows]


async def main(arguments: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list")
    for name in ("release", "accept"):
        command = commands.add_parser(name)
        command.add_argument("attempt", type=uuid.UUID)
        command.add_argument("--reference", required=True)
    chosen = parser.parse_args(arguments)
    if chosen.command == "list":
        print(json.dumps(await waiting(), indent=2))
    else:
        await (reconcile_no_charge if chosen.command == "release" else acknowledge_overrun)(chosen.attempt, reference=chosen.reference)
        print(f"{chosen.attempt}: {'released' if chosen.command == 'release' else 'accepted'}")


if __name__ == "__main__":
    asyncio.run(main())
