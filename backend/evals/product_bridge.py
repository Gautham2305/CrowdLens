"""Private inference relay for a disposable product worker acceptance run."""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
import tempfile
from dataclasses import asdict
from pathlib import Path

from backend.app.agent.runtime import AgentActionProposal
from backend.app.config import get_settings
from backend.app.llm.gateway import LLMCallResult, LLMGateway
from backend.evals.autonomous_usability import OUTPUT_LIMIT, ExperimentStop
from backend.evals.controlled_anthropic import PILOT_MODEL

_TARGET = re.compile(r"^Step [0-9]+/[0-9]+ \| URL: http://127\.0\.0\.1:8765/(?:saas|guide) \|")
_MAX_FRAME = 16_384
_TEST = "backend/tests/test_run_admission_integration.py::test_funded_worker_persists_browser_history_and_releases_reservation"


class BridgeAdapter:
    def __init__(self, socket: Path) -> None:
        if socket != Path("/test-broker.sock") or get_settings().app_env != "test":
            raise RuntimeError("The product bridge is limited to the isolated synthetic test.")
        self.socket = socket

    async def complete(self, *, model, system_prompt, user_text, image_png, response_schema, max_tokens):
        if model != PILOT_MODEL or image_png is not None or max_tokens != OUTPUT_LIMIT:
            raise ExperimentStop("The product bridge received an unauthorized request shape.")
        async with asyncio.timeout(35):
            reader, writer = await asyncio.open_unix_connection(self.socket, limit=_MAX_FRAME)
            try:
                frame = json.dumps({"system": system_prompt, "prompt": user_text}, ensure_ascii=True).encode() + b"\n"
                if len(frame) > _MAX_FRAME:
                    raise ExperimentStop("The product request exceeded the bounded frame.")
                writer.write(frame)
                await writer.drain()
                response = json.loads(await reader.readline())
                if "receipt" not in response:
                    raise ExperimentStop("The trusted product bridge declined the request.")
                return LLMCallResult(**response["receipt"])
            finally:
                writer.close()
                await writer.wait_closed()


class ProductGateway(LLMGateway):
    def __init__(self, socket: Path) -> None:
        super().__init__(adapter=BridgeAdapter(socket))

    def model_for_tier(self, tier):
        return PILOT_MODEL

    async def generate_structured(self, **kwargs):
        if kwargs.get("schema_model") is not AgentActionProposal or kwargs.get("bucket") not in {"inference", "escalation"}:
            raise ExperimentStop("Unexpected product inference operation.")
        kwargs.update(image_png=None, max_tokens=OUTPUT_LIMIT)
        return await super().generate_structured(**kwargs)


async def exercise_product(provider, project: Path, evidence_path: Path) -> dict:
    receipts = []
    model_schema = provider.adapter.strict_schema(AgentActionProposal.model_json_schema())
    connection_lock = asyncio.Lock()
    active = set()

    async def on_request(reader, writer):
        task = asyncio.current_task()
        active.add(task)
        try:
            async with asyncio.timeout(32):
                frame = await reader.readline()
                record = json.loads(frame)
                if not isinstance(record, dict) or set(record) != {"system", "prompt"}:
                    raise ExperimentStop("Invalid product request envelope.")
                system, prompt = record["system"], record["prompt"]
                if (not isinstance(system, str) or not isinstance(prompt, str)
                        or not system.startswith("You are simulating persona ") or len(system) > 3000
                        or not _TARGET.match(prompt) or len(prompt) > 8000):
                    raise ExperimentStop("The product prompt left the authorized synthetic scope.")
                async with connection_lock:
                    if len(receipts) >= 8:
                        raise ExperimentStop("The product acceptance run reached its request limit.")
                    result = await provider.dispatch("product/scoped-worker", len(receipts) + 1,
                                                     model_schema, system, prompt, receipts)
                receipt = asdict(result)
                receipt.update(text="", provider_request_id=None)
                writer.write(json.dumps({"receipt": receipt}, ensure_ascii=True).encode() + b"\n")
                await writer.drain()
        except Exception:
            provider.halt.set()
            writer.write(b'{"error":"request_declined"}\n')
            with contextlib.suppress(ConnectionError):
                await writer.drain()
        finally:
            writer.close()
            with contextlib.suppress(ConnectionError):
                await writer.wait_closed()
            active.discard(task)

    with tempfile.TemporaryDirectory(prefix="cl-reliability-") as directory:
        sock = str(Path(directory) / "model.sock")
        server = await asyncio.start_unix_server(on_request, path=sock, limit=_MAX_FRAME)
        async with server:
            with evidence_path.open("xb") as evidence:
                child = await asyncio.create_subprocess_exec(
                    "/bin/bash", str(project / "audit/remediation/run-isolated.sh"), "--product-broker", sock,
                    _TEST, "-s", "--tb=short", stdin=asyncio.subprocess.DEVNULL, stdout=evidence, stderr=evidence,
                )
                try:
                    async with asyncio.timeout(155):
                        await child.wait()
                except (TimeoutError, asyncio.CancelledError):
                    provider.halt.set()
                    child.terminate()
                    await child.wait()
                    raise
    if active:
        await asyncio.gather(*active)
    raw = evidence_path.read_text(encoding="utf-8")
    summary = next((json.loads(line.removeprefix("PRODUCT_PROBE ")) for line in raw.splitlines()
                    if line.startswith("PRODUCT_PROBE ")), None)
    return {"exit_code": child.returncode, "worker_summary": summary, "receipts": receipts}
