"""Typed browser objectives supplied by discovery or an independent evaluator."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from backend.app.agent.completion import normalize_visible_text
from backend.app.agent.journey import fingerprint, page_context
from backend.app.security.policy_gate import PolicyContext, ProposedAction, evaluate_action
from backend.app.security.ssrf import destination_in_scope

Modality = Literal["pointer", "touch", "keyboard_only", "ax_tree_probe"]
MODALITIES: tuple[Modality, ...] = ("pointer", "touch", "keyboard_only", "ax_tree_probe")

Feasibility = Literal["witnessed_link", "witnessed_control", "witnessed_section", "witnessed_operator", "observed_surface", "independently_specified"]


class ObjectiveCondition(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)
    type: Literal["url_exact", "heading_exact", "visible_role_name", "control_panel", "viewport_heading", "viewport_role_name", "revealed"]
    value: str = Field(min_length=1, max_length=2048)

    @model_validator(mode="after")
    def validate_role_name(self):
        if self.type in {"visible_role_name", "viewport_role_name"}:
            role, _, name = self.value.partition("|")
            if not role.strip() or not name.strip():
                raise ValueError("A role and its observable name are required.")
        if self.type == "revealed":
            kind, _, name = self.value.partition("|")
            if not kind.strip() or not name.strip() or "|" in name:
                raise ValueError("Revealed evidence requires a kind and the exact text that appeared.")
        if self.type == "control_panel":
            role, separator, rest = self.value.partition("|")
            name, marker, expected = rest.partition("|")
            if role not in {"tab", "button", "summary"} or not separator or not name.strip() or not marker or not expected.strip():
                raise ValueError("A panel contract requires a control role, exact name and panel evidence.")
        return self

    @property
    def evidence_context(self) -> str:
        value = page_context(self.value) if self.type == "url_exact" else normalize_visible_text(self.value)
        return fingerprint("objective_condition", self.type, value)


class ObjectiveContract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)
    id: str = Field(min_length=1, max_length=80)
    goal: str = Field(min_length=5, max_length=900)
    start_url: str = Field(min_length=1, max_length=2048)
    kind: Literal["journey", "exploration"]
    feasibility: Feasibility
    complexity: Literal["simple", "moderate", "complex"] | None = None
    start_conditions: tuple[ObjectiveCondition, ...] = Field(default=(), max_length=4)
    completion: tuple[ObjectiveCondition, ...] = Field(default=(), max_length=4)
    # Outcomes that must be established, in order, before the completion counts.
    milestones: tuple[tuple[ObjectiveCondition, ...], ...] = Field(default=(), max_length=2)
    compatible_modalities: tuple[Modality, ...] = Field(default=MODALITIES, min_length=1, max_length=4)
    authorization: Literal["read_only_navigation"] = "read_only_navigation"

    @model_validator(mode="after")
    def validate_state_contract(self):
        kinds = {rule.type for rule in self.completion}
        destinations = [rule.value for rule in self.completion if rule.type == "url_exact"]
        if self.kind == "journey":
            named_evidence = {"heading_exact", "visible_role_name", "control_panel", "viewport_heading", "viewport_role_name", "revealed"}
            for stage in self.milestones:
                rules = {rule.type for rule in stage}
                if "url_exact" not in rules or not rules & named_evidence:
                    raise ValueError("Each milestone requires a destination and named observable evidence.")
            if self.feasibility == "observed_surface" or len(destinations) != 1 or not kinds & named_evidence:
                raise ValueError("A journey requires a feasible destination and named observable completion state.")
            if destinations[0] == self.start_url and not self.milestones and not kinds & {"control_panel", "viewport_heading", "revealed"}:
                raise ValueError("A navigation journey must establish a new destination.")
            if self.feasibility == "witnessed_control" and "control_panel" not in kinds:
                raise ValueError("A witnessed control requires independently observable panel evidence.")
            if self.feasibility == "witnessed_operator" and "revealed" not in kinds:
                raise ValueError("A witnessed operator requires the evidence it revealed.")
            if self.feasibility == "witnessed_section" and ("viewport_heading" not in kinds or destinations[0] != self.start_url):
                raise ValueError("A witnessed section requires an in-page viewport transition.")
            if {"viewport_heading", "control_panel"} <= kinds:
                raise ValueError("Section and panel evidence must use distinct journey contracts.")
        elif self.completion or self.milestones or self.feasibility != "observed_surface":
            raise ValueError("Exploration cannot claim a verified journey completion.")
        if any(rule.type == "url_exact" and rule.value != self.start_url for rule in self.start_conditions):
            raise ValueError("The starting predicates contradict the entry URL.")
        return self

    @property
    def destination(self) -> str | None:
        return next((rule.value for rule in self.completion if rule.type == "url_exact"), None)

    @property
    def destination_context(self) -> str | None:
        return page_context(self.destination) if self.destination else None

    def admit(self, policy: PolicyContext, modality: Modality, *, require_journey: bool = False) -> None:
        if require_journey and self.kind != "journey":
            raise ValueError("A required journey cannot be filled by exploration.")
        if modality not in self.compatible_modalities:
            raise ValueError("The objective is incompatible with the persona's input modality.")
        stages = [rule.value for stage in self.milestones for rule in stage if rule.type == "url_exact"]
        for url in (self.start_url, *stages, self.destination):
            if url is None:
                continue
            if not destination_in_scope(url, policy.allowed_origins) or not evaluate_action(
                ProposedAction(action_type="navigate", target_url=url), policy
            ).allowed:
                raise ValueError("The objective is outside the authorized browser scope.")
