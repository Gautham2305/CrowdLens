"""Deterministic Action Policy Gate & Sandbox Payment Guard.

LLM agents NEVER decide whether an action is safe to execute; every proposed
tool call passes through this deterministic risk classifier and environment mode guard.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import IntEnum
from typing import Literal
from urllib.parse import unquote, urlparse


class ActionRisk(IntEnum):
    READ = 0
    NAVIGATE = 1
    INPUT = 2
    SUBMIT = 3
    ACCOUNT_MUTATION = 4
    OUTBOUND_COMM = 5
    DESTRUCTIVE = 6
    FINANCIAL = 7
    OFF_SCOPE = 8


EnvironmentMode = Literal["observe", "standard", "sandbox", "load"]

MODE_MAX_RISK: dict[EnvironmentMode, ActionRisk] = {
    "observe": ActionRisk.NAVIGATE,
    "standard": ActionRisk.ACCOUNT_MUTATION,
    "sandbox": ActionRisk.FINANCIAL,
    "load": ActionRisk.FINANCIAL,
}

DESTRUCTIVE_KEYWORDS = re.compile(
    r"\b(delete|remove|destroy|erase|purge|terminate|close account|wipe|revoke|"
    r"supprimer|löschen|eliminar|eliminare|apagar)\b",
    re.IGNORECASE,
)

FINANCIAL_KEYWORDS = re.compile(
    r"\b(pay|purchase|checkout|place order|subscribe|buy now|charge|confirm payment|"
    r"upgrade plan|billing|card number|cvc|cvv|iban|upi)\b",
    re.IGNORECASE,
)

OUTBOUND_KEYWORDS = re.compile(
    r"\b(send invite|invite team|send email|contact support|send message|post comment|publish publicly)\b",
    re.IGNORECASE,
)

ACCOUNT_MUTATION_KEYWORDS = re.compile(
    r"\b(sign up|register|create account|change password|update profile|save settings|cancel subscription)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class ProposedAction:
    action_type: str
    target_url: str
    element_label: str = ""
    element_role: str = ""
    input_value: str = ""
    is_form_submit: bool = False
    is_payment_field: bool = False
    is_credential_handle: bool = False
    target_is_external_link: bool = False
    observed_panel_control: bool = False
    # Set only while the owner's read scope refuses every state-changing request at the network boundary.
    # Labels can still deny the press. They never permit it.
    effects_contained: bool = False


@dataclass(frozen=True)
class PolicyContext:
    mode: EnvironmentMode
    allowed_origins: set[str]
    test_inbox_domains: set[str]
    payment_sandbox_verified: bool
    live_payment_detected: bool


@dataclass(frozen=True)
class PolicyDecision:
    allowed: bool
    risk: ActionRisk
    reason: str


def _origin_matches(target_url: str, allowed_origins: set[str]) -> bool:
    if not target_url or target_url.startswith("#") or (target_url.startswith("/") and not target_url.startswith("//")):
        return True
    parsed = urlparse(target_url)
    if not parsed.scheme:
        return not parsed.netloc and not target_url.startswith("//")
    if parsed.scheme.lower() not in {"http", "https"}:
        return False
    host = (parsed.hostname or "").lower()
    host_port = f"{host}:{parsed.port}" if parsed.port else host
    return (
        host in allowed_origins
        or host_port in allowed_origins
        or any(host.endswith("." + o) for o in allowed_origins if ":" not in o)
    )


def classify_action_risk(action: ProposedAction, ctx: PolicyContext) -> ActionRisk:
    """Classify proposed action risk conservatively (uncertainty rounds UP)."""
    if action.action_type == "navigate" or action.target_is_external_link:
        if not _origin_matches(action.target_url, ctx.allowed_origins):
            return ActionRisk.OFF_SCOPE

    if ctx.mode == "observe":
        if action.action_type == "click" and (
            not action.target_is_external_link or action.element_role != "link"
        ) and not action.observed_panel_control and not action.effects_contained:
            return ActionRisk.SUBMIT
        if action.action_type == "press_key" and action.element_label not in {"Tab", "Shift+Tab"} and not (
            action.observed_panel_control and action.element_role == "tab" and action.element_label in {"ArrowRight", "ArrowLeft"}
        ):
            return ActionRisk.SUBMIT
        if action.action_type == "hover":
            return ActionRisk.SUBMIT

    if action.action_type in {"scroll", "wait_for", "inspect_text", "back", "read_inbox", "finish", "abandon", "report_issue"}:
        return ActionRisk.READ

    combined_text = f"{action.element_label} {action.element_role}".strip()

    if ctx.mode == "observe" and (action.target_is_external_link or action.action_type == "navigate"):
        combined_text += " " + unquote(urlparse(action.target_url).path).replace("_", " ").replace("-", " ")
        if re.search(r"\b(logout|unsubscribe|signout|delete|remove|confirm|submit)\b", combined_text, re.I):
            return ActionRisk.ACCOUNT_MUTATION

    # "Annual billing" names a subject, not a payment. While the network boundary refuses every write, the subject alone is no reason
    # to leave a control untested. Words that announce a payment still deny the press.
    stated = re.sub(r"\bbilling\b", " ", combined_text, flags=re.I) if action.effects_contained and ctx.mode == "observe" else combined_text
    if action.is_payment_field or FINANCIAL_KEYWORDS.search(stated):
        return ActionRisk.FINANCIAL

    if DESTRUCTIVE_KEYWORDS.search(combined_text):
        return ActionRisk.DESTRUCTIVE

    if action.action_type in {"type", "select", "check"}:
        if "@" in action.input_value:
            domain = action.input_value.split("@", 1)[1].strip().lower()
            if domain not in ctx.test_inbox_domains and ctx.mode != "sandbox":
                return ActionRisk.OUTBOUND_COMM
        return ActionRisk.INPUT

    if OUTBOUND_KEYWORDS.search(combined_text):
        return ActionRisk.OUTBOUND_COMM

    if ACCOUNT_MUTATION_KEYWORDS.search(combined_text):
        return ActionRisk.ACCOUNT_MUTATION

    contained = action.effects_contained and ctx.mode == "observe"
    if (action.is_form_submit and not contained) or (
        action.action_type == "click" and action.element_role in {"button", "submit"}
        and not action.observed_panel_control and not contained
    ):
        return ActionRisk.SUBMIT

    if action.action_type in {"navigate", "click", "press_key", "hover"}:
        return ActionRisk.NAVIGATE

    # Unknown action type rounds up conservatively
    return ActionRisk.DESTRUCTIVE


def evaluate_action(action: ProposedAction, ctx: PolicyContext) -> PolicyDecision:
    """Evaluate a proposed agent action against deterministic safety policy."""
    risk = classify_action_risk(action, ctx)

    if risk == ActionRisk.OFF_SCOPE:
        return PolicyDecision(
            allowed=False,
            risk=risk,
            reason=f"Target '{action.target_url}' is outside authorized domain scope.",
        )

    if risk == ActionRisk.FINANCIAL:
        if ctx.live_payment_detected:
            return PolicyDecision(
                allowed=False,
                risk=risk,
                reason="Hard-blocked: live production payment gateway/key detected.",
            )
        if not ctx.payment_sandbox_verified:
            return PolicyDecision(
                allowed=False,
                risk=risk,
                reason="Blocked: financial interaction requires verified sandbox/test mode.",
            )

    max_allowed = MODE_MAX_RISK[ctx.mode]
    if risk > max_allowed:
        return PolicyDecision(
            allowed=False,
            risk=risk,
            reason=f"Action risk {risk.name} exceeds environment mode '{ctx.mode}' ceiling ({max_allowed.name}).",
        )

    return PolicyDecision(allowed=True, risk=risk, reason="Allowed by deterministic policy gate.")
