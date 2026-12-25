"""Turn finished live runs into blind review sheets, and score the answers against a plan that was fixed beforehand.

    python -m backend.evals.live_trial freeze plan.json
    python -m backend.evals.live_trial sheet  plan.json SHA256 APP run.json OUT
    python -m backend.evals.live_trial score  plan.json SHA256 OUT

It calls no model and imports nothing from the product, so the product cannot influence its own grade.

The plan lists each application with its defects, its clean controls and its seats before the first paid call. `run.json` is the
JSON export of a run. `sheet` writes `APP.sheet.json` for the reviewers and `APP.key.json`, which they must not open: it holds
what CrowdLens claimed. Two reviewers copy the sheet's `answers` to `APP.first.json` and `APP.second.json` and fill them in
without talking. Where they differ, a third person decides in `APP.final.json`. That file holds the differing answers only.

A finding's answer is {"kind": ..., "label": ..., "caused_by_tool": true or false}. The kind is one of
    matched              it describes the planned defect named in "label"
    true_but_unlabeled   a real defect that the plan does not list (it counts against precision until a new plan lists it)
    duplicate_fragment   the same defect as another finding on the sheet
    advisory_not_defect  true, but not a defect
    false_positive       wrong
A journey's answer is {"reached": true or false}: does the record show that the visitor reached the goal?
"""

from __future__ import annotations

import json
import secrets
import sys
from collections import Counter
from pathlib import Path
from random import SystemRandom
from typing import Any

from backend.evals.blind_v2 import digest, indexed, ratio, score

CLAIMS = {"confirmed_defect": "confirmed", "reproduced_candidate": "reproduced", "unconfirmed_candidate": "candidate"}
KINDS = {"matched", "true_but_unlabeled", "duplicate_fragment", "advisory_not_defect", "false_positive"}
# What a reviewer may see. The engine, the severity, the confidence and the verdict stay in the key.
SHOWN = ("title", "summary", "url", "selector", "viewport", "target_path", "observed", "expected")


def read(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def write(path: Path, value: Any) -> None:
    with path.open("x", encoding="utf-8") as file:  # Never replace a sheet that somebody has started to answer.
        json.dump(value, file, indent=2, ensure_ascii=False)


def frozen(plan: Path, expected: str) -> dict[str, Any]:
    value = read(plan)
    if digest(value) != expected:
        raise SystemExit("The plan is not the one that was frozen.")
    return value


def freeze(plan: Path) -> str:
    value = read(plan)
    apps = indexed(value["apps"])
    if value["version"] != 2 or not any(app["clean"] for app in apps.values()) or not any(app["labels"] for app in apps.values()):
        raise SystemExit("A plan needs version 2, at least one clean application and at least one with defects.")
    for app in apps.values():
        indexed(app["labels"])
        if not app["snapshot_sha256"] or not app["journeys"] or app["clean"] and app["labels"]:
            raise SystemExit(f"Application {app['id']} needs a snapshot digest, seats, and no defects if it is clean.")
    return digest(value)


def sheet(app: dict[str, Any], export: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    if export["status"] in {"queued", "running"} or export["findings_total"] != len(export["findings"]):
        raise SystemExit("Export the run as JSON after it has finished.")
    people = {person["id"]: person for person in export["personas"]}
    sessions = sorted(export["sessions"], key=lambda row: row["id"])
    if len(app["journeys"]) != export["agent_count"] or len(sessions) > export["agent_count"]:
        raise SystemExit("The run and the plan have different numbers of visitors.")
    findings, journeys, answers, key = [], [], {}, {"findings": {}, "journeys": {}, "not_claims": Counter()}
    # A new name for each finding, in a new order, so that nothing hints at what CrowdLens thinks of it.
    for row in SystemRandom().sample(export["findings"], len(export["findings"])):
        if row["disposition"] not in CLAIMS:
            key["not_claims"][row["disposition"]] += 1
            continue
        name, metrics = "f-" + secrets.token_hex(4), row.get("metrics") or {}
        details = {**metrics, **(row.get("affected") or {}), "title": row["title"], "summary": row["summary"]}
        findings.append({"id": name, "steps": (row.get("reproduction") or {}).get("steps"),
                         **{field: details[field] for field in SHOWN if details.get(field)}})
        answers[name] = {"kind": None, "label": None, "caused_by_tool": None}
        key["findings"][name] = {"disposition": CLAIMS[row["disposition"]], "engine": row["engine"], "severity": row["severity"], "id": row["id"]}
    for position, seat in enumerate(app["journeys"]):
        session = sessions[position] if position < len(sessions) else None
        if session is None or not session["steps"]:
            key["journeys"][seat] = {"attempted": False, "claimed": False}
            continue
        mission = people[session["persona_id"]]["mission"]
        journeys.append({"id": seat, "goal": mission["goal_description"], "stages": mission.get("stage_goals") or [], "record": session["steps"], "ended_at": session["ended_at"]})
        answers[seat] = {"reached": None}
        key["journeys"][seat] = {"attempted": True, "claimed": session["outcome_verified"] is True}
    key["run"] = {name: export[name] for name in ("id", "status", "actual_cost_usd", "agent_count", "manifest_verified")}
    return {"app": app["id"], "findings": findings, "journeys": journeys, "answers": answers}, key


def settled(folder: Path, app: str) -> tuple[dict[str, Any], float | None]:
    """The answers that count, and how often two people who did not talk agreed."""
    asked = read(folder / f"{app}.sheet.json")["answers"]
    first, second = read(folder / f"{app}.first.json"), read(folder / f"{app}.second.json")
    third = folder / f"{app}.final.json"
    final = read(third) if third.exists() else {}
    if not set(first) == set(second) == set(asked):
        raise SystemExit(f"{app}: each reviewer must answer every item, and no other.")
    differ = {item for item in asked if first[item] != second[item]}
    if set(final) != differ:
        raise SystemExit(f"{app}: a third person must decide exactly these items: {', '.join(sorted(differ)) or 'none'}.")
    result = {item: final.get(item, first[item]) for item in asked}
    for item, answer in result.items():
        good = type(answer.get("reached")) is bool if "reached" in asked[item] else answer["kind"] in KINDS and type(answer["caused_by_tool"]) is bool
        if not good:
            raise SystemExit(f"{app}: item {item} has no valid answer.")
    return result, round(1 - len(differ) / len(asked), 3) if asked else None


def evaluate(plan: dict[str, Any], sha256: str, folder: Path) -> dict[str, Any]:
    results, notes = {}, {}
    for app_id, app in indexed(plan["apps"]).items():
        key, labels = read(folder / f"{app_id}.key.json"), indexed(app["labels"])
        answers, agreement = settled(folder, app_id)
        units, decisions = [], {}
        for name, claimed in key["findings"].items():
            answer, target = answers[name], {}
            if answer["kind"] == "matched":
                label = labels.get(answer["label"])
                if label is None:
                    raise SystemExit(f"{app_id}: the plan has no defect {answer['label']}.")
                target = {field: label[field] for field in ("class", "target", "viewport")} | {"state": label["states"][0]}
            units.append({"id": name, "disposition": claimed["disposition"], "policy_induced": answer["caused_by_tool"], **target})
            decisions[name] = {"kind": answer["kind"], "label": answer["label"]}
        seats = {seat: "unattempted" if not row["attempted"] else "verified" if answers[seat]["reached"] else "failed"
                 for seat, row in key["journeys"].items()}
        results[app_id] = {"journeys": seats, "units": units, "decisions": decisions}
        claimed_seats = [seat for seat, row in key["journeys"].items() if row["claimed"]]
        notes[app_id] = {"reviewer_agreement": agreement, "not_claims": key["not_claims"], "run": key["run"],
                         "false_claims_of_success": [seat for seat in claimed_seats if seats[seat] != "verified"],
                         "claimed_successes_that_hold": ratio(sum(seats[seat] == "verified" for seat in claimed_seats), len(claimed_seats))}
    report = score(plan, results, sha256)
    report["notes"] = notes
    report["cost_usd"] = round(sum(row["run"]["actual_cost_usd"] for row in notes.values()), 6)
    return report


def main(arguments: list[str]) -> None:
    match arguments:
        case ["freeze", plan]:
            print(freeze(Path(plan)))
        case ["sheet", plan, sha256, app_id, export, out]:
            apps, folder = indexed(frozen(Path(plan), sha256)["apps"]), Path(out)
            folder.mkdir(parents=True, exist_ok=True)
            shown, key = sheet(apps[app_id], read(Path(export)))
            write(folder / f"{app_id}.sheet.json", shown)
            write(folder / f"{app_id}.key.json", key)
        case ["score", plan, sha256, out]:
            print(json.dumps(evaluate(frozen(Path(plan), sha256), sha256, Path(out)), indent=2))
        case _:
            raise SystemExit(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])
