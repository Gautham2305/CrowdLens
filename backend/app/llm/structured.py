"""Strict local validation with bounded, unambiguous presentation normalization."""

from __future__ import annotations

import re
from collections.abc import Mapping

from pydantic import BaseModel, ValidationError


class StructuredOutputError(ValueError):
    """A paid response could not be safely converted into a local decision."""

    def __init__(self, schema: str, issues: list[dict[str, str]]) -> None:
        self.schema = schema
        self.issues = issues
        self.correlation: dict[str, str] = {}
        super().__init__(f"Invalid structured response for {schema} ({len(issues)} issue(s))")


def validate_output[T: BaseModel](
    model: type[T], payload: object, *, enum_fields: Mapping[str, frozenset[str]] | None = None,
    numeric_fields: tuple[str, ...] = (), short_notes: Mapping[str, int] | None = None,
) -> T:
    if isinstance(payload, dict):
        payload = dict(payload)
        for key, choices in (enum_fields or {}).items():
            value = payload.get(key)
            if isinstance(value, str) and (canonical := value.strip().casefold()) in choices:
                payload[key] = canonical
        for key in numeric_fields:
            value = payload.get(key)
            if isinstance(value, str) and re.fullmatch(r"[0-9]{1,3}", value.strip()):
                payload[key] = int(value.strip())
        for key, limit in (short_notes or {}).items():
            value = payload.get(key)
            if isinstance(value, str):
                payload[key] = value.strip()[:limit]
    try:
        return model.model_validate(payload, strict=True)
    except ValidationError as exc:
        # Extra keys can contain provider text too. Only named fields from the declared schema are retained.
        fields = set(model.model_fields)
        issues = []
        # Input is used only to compute a type label. Never copy the value into diagnostics.
        expected_types = {"string_type": "string", "int_type": "integer", "float_type": "number",
                          "bool_type": "boolean", "list_type": "array", "dict_type": "object",
                          "model_type": "object", "string_too_long": "bounded string", "literal_error": "allowed literal"}
        received_types = {str: "string", int: "integer", float: "number", bool: "boolean", list: "array",
                          dict: "object", type(None): "null"}
        for issue in exc.errors(include_url=False, include_context=False)[:10]:
            position = issue["loc"]
            root = position[0] if position else "<response>"
            path = str(root) if root in fields or not position else "<unknown>"
            if len(position) > 1 and isinstance(position[1], int):
                path += f"[{position[1]}]"
            kind = issue["type"]
            if kind == "missing":
                received = "missing"
                annotation = model.model_fields[root].annotation if root in fields else None
                expected = received_types.get(annotation, "required field")
            else:
                received = received_types.get(type(issue.get("input")), "other")
                expected = expected_types.get(kind, "declared schema")
            issues.append({"field": path, "type": kind, "expected": expected, "received": received})
        raise StructuredOutputError(model.__name__, issues) from None
