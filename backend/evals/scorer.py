"""Score findings against an inventory of seeded defects by structure, never by words in a title.

A finding matches a defect only when its cause and its page agree, plus its element where the inventory names one. Which engine
found it does not matter to the person who has to fix it.
Every finding that matches nothing is a false positive, on the seeded variant and on the clean one. Nothing here imports the
product, so a change to a detector cannot change how it is judged.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

NOT_CLAIMS = ("advisory", "testing_limitation", "qualitative_observation")


def scorer_digest() -> str:
    """Two reports are comparable only when this value is the same in both."""
    return hashlib.sha256(Path(__file__).read_bytes()).hexdigest()


def inventory_digest(manifest: Mapping[str, Any]) -> str:
    return hashlib.sha256(json.dumps(manifest, sort_keys=True).encode()).hexdigest()


def _path(url: str) -> str:
    return urlsplit(url).path.rstrip("/").lower() or "/"


def claim(finding: Any) -> dict[str, Any]:
    """Reduce a finding to the facts that take part in a match."""
    detail = finding.evidence_detail
    cause = detail.get("rule_id") or detail.get("root_cause") or ("failed_request" if isinstance(detail.get("status"), int) else "unknown")
    pages = [finding.url, *getattr(finding, "places", ()), *(detail.get("affected_urls") or []), *(row["url"] for row in detail.get("prices") or [])]
    target = " ".join(str(detail[key]) for key in ("selector", "html", "element", "param", "cookie_name", "map_url", "image_src", "plan") if detail.get(key))
    target = " ".join([target, *getattr(finding, "elements", ())])
    return {"engine": finding.engine, "cause": str(cause), "paths": sorted({_path(page) for page in pages}), "target": target.lower(),
            "is_claim": not any(detail.get(key) for key in NOT_CLAIMS)}


def matches(row: Mapping[str, Any], defect: Mapping[str, Any]) -> bool:
    label = defect["match"]
    route = "/" + str(defect["route"]).strip("/").lower()
    return (row["cause"] in label["causes"] and route in row["paths"]
            and (not label.get("target") or label["target"].lower() in row["target"]))


def score(defects: Iterable[Mapping[str, Any]], seeded: Iterable[Any], clean: Iterable[Any]) -> dict[str, Any]:
    """Defects that this run could not trigger stay in the report and in the second recall figure."""
    inventory = [row for row in defects if row.get("seeded", True)]
    testable = [row for row in inventory if not row.get("requires")]
    rows, quiet = [claim(item) for item in seeded], [claim(item) for item in clean]
    notes = [row for row in rows if not row["is_claim"]]
    # Some inventory rows are matters of good practice. The product should mention them and should not call them defects.
    advised = {defect["id"] for defect in inventory if defect.get("advice") and any(matches(row, defect) for row in notes)}
    claims, clean_claims = [row for row in rows if row["is_claim"]], [row for row in quiet if row["is_claim"]]
    found: dict[str, int] = {}
    unmatched, repeated = [], 0
    for row in claims:
        hits = [defect["id"] for defect in inventory if matches(row, defect)]
        if not hits:
            unmatched.append(row)
            continue
        # One finding proves one defect. A second finding for a defect that is already found is a repeat, not a second success.
        fresh = next((name for name in hits if name not in found), None)
        if fresh is None:
            repeated += 1
        else:
            found[fresh] = 1
    denominator = len(found) + repeated + len(unmatched) + len(clean_claims)
    return {
        "inventory": len(inventory), "testable": len(testable), "found": len(found), "findings": len(claims), "repeated": repeated,
        "unmatched_on_seeded": len(unmatched), "false_positives_on_clean": len(clean_claims), "not_claims": len(notes),
        "recall_testable": _ratio(sum(row["id"] in found or row["id"] in advised for row in testable), len(testable)), "recall_all": _ratio(len(found) + len(advised - found.keys()), len(inventory)),
        "precision": _ratio(len(found) + repeated, denominator), "precision_denominator": denominator,
        "found_ids": sorted(found), "found_as_advice": sorted(advised - found.keys()),
        "missed_ids": sorted(row["id"] for row in testable if row["id"] not in found and row["id"] not in advised),
        "not_exercised": {row["id"]: row["requires"] for row in inventory if row.get("requires") and row["id"] not in found},
        "unmatched": [{key: row[key] for key in ("cause", "paths", "target")} for row in unmatched + clean_claims],
    }


def _ratio(part: int, whole: int) -> float | None:
    return round(part / whole, 3) if whole else None
