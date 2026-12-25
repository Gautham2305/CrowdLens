"""Evaluator-only scoring. No application imports, model output parsing or natural-language matching."""

from __future__ import annotations

import hashlib
import json
import math
from collections import Counter
from random import Random


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def ratio(n: int, d: int):
    result = {"numerator": n, "denominator": d, "value": None, "wilson95": None}
    if not 0 <= n <= d:
        raise ValueError("Invalid denominator")
    if d:
        z = 1.959964
        p = n / d
        center = (p + z*z/(2*d)) / (1 + z*z/d)
        radius = z * math.sqrt((p*(1-p) + z*z/(4*d)) / d) / (1+z*z/d)
        result.update(value=p, wilson95=[max(0, center-radius), min(1, center+radius)])
    return result


def indexed(rows):
    index = {r["id"]: r for r in rows}
    if len(index) != len(rows) or not all(isinstance(k, str) and k.strip() for k in index):
        raise ValueError("Invalid or duplicate unit IDs")
    return index


def matches(claim, label):
    # Canonical selector or AX node ID assigned by the independent annotation team.
    keys = ("class", "target", "viewport")
    return all(claim[k] and claim[k] == label[k] for k in keys) and claim["state"] in label["states"]


def score_app(app, result):
    labels = indexed(app["labels"])
    seats = set(app["journeys"])
    if (not seats or len(seats) != len(app["journeys"]) or not app["snapshot_sha256"]
            or type(app["clean"]) is not bool or (app["clean"] and labels)):
        raise ValueError("Invalid frozen inventory")
    outcomes = result["journeys"]
    if set(outcomes) != seats or not all(v in ("verified", "failed", "unattempted") for v in outcomes.values()):
        raise ValueError("Each scheduled journey must be accounted for")
    units = indexed(result["units"])
    if set(result["decisions"]) != set(units):
        raise ValueError("Require complete blind decisions")
    count = Counter()
    hits, confirmed = set(), set()
    for key, unit in units.items():
        disposition = unit["disposition"]
        if disposition not in {"confirmed", "candidate", "reproduced", "advisory"}:
            raise ValueError("Unknown publication type")
        verdict = result["decisions"][key]
        kind = verdict["kind"]
        if kind == "matched":
            target = verdict["label"]
            if target in hits or target not in labels or not matches(unit, labels[target]):
                raise ValueError("Invalid or duplicate match")
            hits.add(target)
            if disposition == "confirmed":
                confirmed.add(target)
        elif kind not in {"false_positive", "advisory_not_defect", "true_but_unlabeled", "duplicate_fragment"}:
            raise ValueError("Unreviewed finding")
        count[kind] += 1
        if kind == "duplicate_fragment":
            continue
        count["published"] += 1
        count["confirmed"] += int(disposition == "confirmed")
        if app["clean"] and kind == "false_positive":
            count["clean_false_positives"] += 1
        if disposition == "confirmed" and unit.get("policy_induced") is not False:
            count["policy_or_unknown_confirmations"] += 1
    stratified = {}
    for k in sorted({(r["class"], r["tier"]) for r in labels.values()}):
        ids = {key for key, r in labels.items() if (r["class"], r["tier"]) == k}
        stratified["/".join(k)] = ratio(len(ids & hits), len(ids))
    return {"journeys": ratio(sum(v == "verified" for v in outcomes.values()), len(seats)),
            "precision_published": ratio(len(hits), count["published"]),
            "precision_confirmed": ratio(len(confirmed), count["confirmed"]),
            "recall": ratio(len(hits), len(labels)), "recall_class_tier": stratified,
            "counts": dict(count), "unmatched_label_ids": sorted(labels.keys() - hits)}


def score(plan, results, frozen_sha256):
    if digest(plan) != frozen_sha256 or plan["version"] != 2:
        raise ValueError("Frozen plan mismatch")
    apps = indexed(plan["apps"])
    if not apps or set(results) != set(apps) or not any(app["clean"] for app in apps.values()):
        raise ValueError("Missing application or clean control")
    if not any(app["labels"] for app in apps.values()):
        raise ValueError("No annotated positives")
    rows = {k: score_app(apps[k], results[k]) for k in sorted(apps)}
    pooled = {}
    for name in ("journeys", "precision_published", "precision_confirmed", "recall"):
        pairs = [(v[name]["numerator"], v[name]["denominator"]) for v in rows.values()]
        metric = ratio(sum(n for n, _ in pairs), sum(d for _, d in pairs))
        rng = Random(42)  # noqa: S311
        values = []
        for _ in range(10000):
            sample = rng.choices(pairs, k=len(pairs))
            denominator = sum(d for _, d in sample)
            if denominator:
                values.append(sum(n for n, _ in sample)/denominator)
        values.sort()
        metric["undefined_draws"] = 10000 - len(values)
        metric["cluster95"] = ([values[int(len(values)*p)] for p in (.025, .975)]
                               if len(values) and sum(d > 0 for _, d in pairs) > 1 else None)
        pooled[name] = metric
    return {"scorer": 2, "plan_sha256": frozen_sha256, "results_sha256": digest(results),
            "applications": rows, "pooled": pooled}
