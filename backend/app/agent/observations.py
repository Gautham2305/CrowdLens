"""Mechanically observed control defects, independent of the planner's objective."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, cast

from playwright.async_api import Page

from backend.app.agent.journey import Evidence


@dataclass(frozen=True)
class ObservedControl:
    reference: str
    selector: str
    role: str


async def unnamed_controls(page: Page, controls: Iterable[ObservedControl]) -> set[str]:
    by_role: dict[str, list[ObservedControl]] = {}
    for control in controls:
        if control.role in {"button", "link", "textbox", "slider", "spinbutton"} and control.selector:
            by_role.setdefault(control.role, []).append(control)
    unnamed = set()
    for role, group in by_role.items():
        indexes = await page.get_by_role(cast(Any, role), name="", exact=True).evaluate_all(
            """(nodes, selectors) => selectors.flatMap((selector, index) => {
                const matches = document.querySelectorAll(selector);
                return matches.length === 1 && nodes.includes(matches[0]) && matches[0].getClientRects().length
                    ? [index] : [];
            })""",
            [control.selector for control in group],
        )
        unnamed.update(group[index].reference for index in indexes)
    return unnamed


def observation_claim(evidence: Evidence) -> tuple[str, str]:
    if evidence.kind == "unnamed_control":
        return "accessibility", "Chromium exposes this visible control without an accessible name."
    return "functionality", "The activation completed without a change to the visible page, controls or route."
