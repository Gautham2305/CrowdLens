"""Deterministic 4-tier locator recording and crash-safe zero-LLM replay."""

from __future__ import annotations

import contextlib
import hashlib
from dataclasses import dataclass
from typing import Any

from playwright.async_api import Locator, Page

from backend.app.perception.serializer import InteractiveElement


class AmbiguousMutationError(RuntimeError):
    """Raised when crash recovery encounters an unverified in-flight mutating action."""


@dataclass
class RecordedStepAction:
    step_index: int
    action_type: str
    url_before: str
    locator_bundle: dict[str, Any]
    input_value: str | None = None
    is_mutating: bool = False
    mutation_completed: bool = False
    expected_url_after: str | None = None
    expected_state_signature: str | None = None


def build_locator_bundle(el: InteractiveElement) -> dict[str, Any]:
    """Capture 4-tier resilient locator strategies for deterministic replay & .spec.ts export."""
    return {
        "role": el.role,
        "name": el.name,
        "test_id": el.test_id,
        "css": el.css,
        "tag": el.tag,
        "bbox": el.bbox,
    }


async def resolve_locator(page: Page, bundle: dict[str, Any]) -> Locator | None:
    """Resolve an element deterministically across 4 locator tiers."""
    test_id = str(bundle.get("test_id") or "").strip()
    if test_id:
        loc = page.get_by_test_id(test_id)
        if await loc.count() == 1:
            return loc

    role = str(bundle.get("role") or "").strip()
    name = str(bundle.get("name") or "").strip()
    if role in {"button", "link", "textbox", "checkbox", "radio", "combobox", "tab", "menuitem"} and name:
        with contextlib.suppress(Exception):
            loc = page.get_by_role(role, name=name, exact=True)  # type: ignore[arg-type]
            if await loc.count() == 1:
                return loc

    if name:
        with contextlib.suppress(Exception):
            loc = page.get_by_text(name, exact=True)
            if await loc.count() == 1:
                return loc

    css = str(bundle.get("css") or "").strip()
    if css:
        with contextlib.suppress(Exception):
            loc = page.locator(css)
            if await loc.count() == 1:
                return loc

    return None


@dataclass
class ReplayOutcome:
    reproduced: bool
    steps_executed: int
    divergence_reason: str | None
    final_url: str
    final_signature: str


async def replay_recorded_steps(
    page: Page,
    entry_url: str,
    steps: list[RecordedStepAction],
    *,
    authorized_click=None,
    before_last_step=None,
    crash_recovery_mode: bool = False,
    in_flight_mutation_flag: bool = False,
) -> ReplayOutcome:
    """Replay recorded actions deterministically with 0 LLM tokens.

    In crash_recovery_mode: if the prior worker crashed while `in_flight_mutation_flag` was True,
    refuses to re-execute the mutating step so transactions/forms are NEVER duplicated.
    """
    if crash_recovery_mode and in_flight_mutation_flag:
        raise AmbiguousMutationError(
            "Previous execution crashed during a state-changing action whose outcome is unknown; "
            "aborting replay to prevent duplicate transaction or submission."
        )

    await page.goto(entry_url, wait_until="domcontentloaded", timeout=20000)
    executed = 0
    for index, step in enumerate(steps):
        if before_last_step and index == len(steps) - 1:
            before_last_step()
        if crash_recovery_mode and step.is_mutating and not step.mutation_completed:
            raise AmbiguousMutationError(
                f"Step {step.step_index} ({step.action_type}) has unconfirmed mutation state; halting safely."
            )

        atype = step.action_type
        if atype == "navigate" and step.input_value:
            await page.goto(step.input_value, wait_until="domcontentloaded", timeout=20000)
        elif atype == "click" and authorized_click is not None:
            if not await authorized_click(step):
                return ReplayOutcome(False, executed, "Observed click could not be reauthorized", page.url, "")
        elif atype == "click":
            loc = await resolve_locator(page, step.locator_bundle)
            if loc is None:
                return ReplayOutcome(False, executed, f"Step {step.step_index}: locator not found", page.url, "")
            await loc.click(timeout=5000)
        elif atype == "type":
            loc = await resolve_locator(page, step.locator_bundle)
            if loc is None:
                return ReplayOutcome(False, executed, f"Step {step.step_index}: input locator not found", page.url, "")
            await loc.fill(step.input_value or "", timeout=5000)
        elif atype == "select":
            loc = await resolve_locator(page, step.locator_bundle)
            if loc is None:
                return ReplayOutcome(False, executed, f"Step {step.step_index}: select locator not found", page.url, "")
            await loc.select_option(step.input_value or "", timeout=5000)
        elif atype == "press_key":
            await page.keyboard.press(step.input_value or "Tab")
        elif atype == "scroll":
            await page.mouse.wheel(0, 400)
        elif atype == "back":
            await page.go_back(wait_until="domcontentloaded", timeout=10000)
        elif atype == "wait_for":
            await page.wait_for_timeout(400)

        with contextlib.suppress(Exception):
            await page.wait_for_load_state("networkidle", timeout=2500)
        executed += 1

    content = await page.content()
    final_sig = hashlib.sha256(f"{page.url}::{len(content)}".encode()).hexdigest()[:16]
    return ReplayOutcome(True, executed, None, page.url, final_sig)
