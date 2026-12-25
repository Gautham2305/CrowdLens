"""Check a restored installation before customers return: python -m backend.app.orchestrator.verify_restore"""

from __future__ import annotations

import asyncio
import hashlib
import json
import sys
from typing import Any

from sqlalchemy import select, text

from backend.app.db.models import Artifact, Run
from backend.app.db.session import get_admin_session
from backend.app.evidence.store import evidence_store, verify_run_manifest
from backend.app.orchestrator.health import CHECKS


async def report() -> dict[str, Any]:
    """Money must add up, and each recorded piece of evidence must exist with the content that was recorded."""
    store, result = evidence_store(), {}
    async with get_admin_session() as db:
        result["schema"] = await db.scalar(text("SELECT version_num FROM public.alembic_version"))
        result["latest_ledger_entry"] = str(await db.scalar(text("SELECT max(created_at) FROM public.credit_ledger_entries")))
        for table in ("organizations", "runs", "findings", "credit_ledger_entries"):
            result[table] = await db.scalar(text(f"SELECT count(*) FROM public.{table}"))  # noqa: S608 - fixed names
        result["ledger_differences"] = [detail for _, detail in (await db.execute(text(CHECKS["ledger_mismatch"]))).all()]
        artifacts = (await db.execute(select(Artifact.storage_key, Artifact.sha256).distinct())).all()
        signed = (await db.execute(select(Run.id, Run.manifest_json, Run.manifest_signature).where(
            Run.manifest_signature.is_not(None), Run.evidence_expired_at.is_(None)))).all()

    def lost(key: str, digest: str) -> bool:
        try:
            return hashlib.sha256(store.read_bytes(key)).hexdigest() != digest
        except OSError:
            return True

    result["artifacts"], damaged = len(artifacts), []
    for key, digest in artifacts:
        if await asyncio.to_thread(lost, key, digest):
            damaged.append(key)
    result["artifacts_missing_or_changed"] = damaged[:50]
    result["manifests"] = len(signed)
    result["manifests_invalid"] = [str(run) for run, manifest, signature in signed if manifest and signature
                                   if not (await asyncio.to_thread(verify_run_manifest, manifest, signature, store))[0]][:50]
    result["ok"] = not (result["ledger_differences"] or damaged or result["manifests_invalid"])
    return result


if __name__ == "__main__":
    outcome = asyncio.run(report())
    print(json.dumps(outcome, indent=2))
    sys.exit(not outcome["ok"])
