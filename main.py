from __future__ import annotations

import argparse
import csv
import json
import re
import sqlite3
import sys
from pathlib import Path
from typing import Iterable


ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "dataset"
OUTPUT_COLUMNS = [
    "case_id",
    "allocations_json",
    "unallocated_budget_usd",
    "decision_metrics_json",
    "creative_recommendations_json",
    "comparisons_json",
    "evidence_refs_json",
    "rationale",
]


def compact(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def connect(name: str) -> sqlite3.Connection:
    connection = sqlite3.connect(DATA / name)
    connection.row_factory = sqlite3.Row
    return connection


def rows(connection: sqlite3.Connection, sql: str, params: Iterable[object] = ()) -> list[sqlite3.Row]:
    return connection.execute(sql, tuple(params)).fetchall()


def number(value: object) -> float | int | None:
    if value is None:
        return None
    result = float(value)
    if result.is_integer():
        return int(result)
    return round(result, 6)


def parse_float(value: str | None) -> float | None:
    try:
        return float(value) if value not in (None, "") else None
    except ValueError:
        return None


def reported_by(row: sqlite3.Row, cutoff: str) -> bool:
    if row["reported_on"] and row["reported_on"] > cutoff:
        return False
    settles = row["settles_on"] if "settles_on" in row.keys() else None
    if settles and settles > cutoff:
        return False
    return True


def secondary_status(row: sqlite3.Row | None, cutoff: str) -> tuple[str, float | None]:
    if row is None:
        return "unavailable", None
    if not reported_by(row, cutoff):
        return "pending", None
    denominator = float(row["denominator"])
    if denominator == 0:
        return "unavailable", None
    return "confirmed", round(float(row["numerator"]) * 100.0 / denominator, 6)


def limit_met(operator: str, value: float | None, limit: float) -> bool | None:
    if value is None:
        return None
    if operator in ("<=", "≤"):
        return value <= limit
    if operator in (">=", "≥"):
        return value >= limit
    if operator == "<":
        return value < limit
    if operator == ">":
        return value > limit
    if operator == "=":
        return value == limit
    return None


def signed_unit_value(request: dict[str, str], ad_id: str) -> float | None:
    for pattern in (
        rf"\${{?([0-9]+(?:\.[0-9]+)?).*?{ad_id}",
        rf"{ad_id}.*?\${{?([0-9]+(?:\.[0-9]+)?)",
    ):
        import re
        match = re.search(pattern, request.get("question", ""), re.I)
        if match:
            return float(match.group(1))
    return parse_float(request.get("outcome_value_usd"))


def process_request(request: dict[str, str]) -> dict[str, object]:
    case_id = request["case_id"]
    campaign_id = request["campaign_id"]
    cutoff = request["as_of"]
    budget = float(request["budget_usd"])
    objective = request["objective"]
    success_event = request["success_event"]
    secondary_metric = request["secondary_metric"]
    secondary_operator = request["secondary_operator"]
    secondary_limit = parse_float(request["secondary_limit_pct"])

    scopes_db = connect("case_scopes.sqlite")
    delivery_db = connect("delivery_report.sqlite")
    outcome_db = connect("outcome_reports.sqlite")
    secondary_db = connect("secondary_reports.sqlite")
    ad_db = connect("ads.sqlite")
    limits_db = connect("ad_limits.sqlite")
    ab_db = connect("ab_tests.sqlite")
    video_db = connect("video_segment_metrics.sqlite")

    scopes = rows(
        scopes_db,
        "SELECT * FROM case_scopes WHERE case_id=?",
        (case_id,),
    )
    eligible_scopes = [scope for scope in scopes if scope["eligible"] == 1]

    ads = rows(
        ad_db,
        "SELECT * FROM ads WHERE campaign_id=?",
        (campaign_id,),
    )
    ad_by_id = {ad["ad_id"]: ad for ad in ads}

    scope_ids = {scope["scope_id"] for scope in scopes}
    deliveries: list[sqlite3.Row] = []
    for scope in scopes:
        deliveries.extend(
            rows(
                delivery_db,
                "SELECT * FROM delivery_report WHERE scope_id=? AND delivery_date<=?",
                (scope["scope_id"], cutoff),
            )
        )
    deliveries = [
        delivery
        for delivery in deliveries
        if delivery["ad_id"] in ad_by_id
    ]

    candidate_map: dict[tuple[str, str], dict[str, object]] = {}
    decision_metrics: list[dict[str, object]] = []
    evidence_refs: list[dict[str, str]] = [
        {"source_id": case_id, "detail": f"${number(budget)} budget available at {cutoff}; objective is {objective}; secondary limit is {secondary_limit}{'%' if secondary_limit is not None else ''}."}
    ]

    for scope in scopes:
        evidence_refs.append(
            {
                "source_id": scope["scope_id"],
                "detail": f"{scope['region']} / {scope['audience']} placement; eligible={bool(scope['eligible'])}; scope cap={number(scope['max_spend_usd'])}.",
            }
        )
    brief = DATA / "campaign_briefs" / f"{ad_by_id[next(iter(ad_by_id))]['brand'].lower().replace(' & ', '-').replace(' ', '-')}.md" if ad_by_id else None
    if brief and brief.exists():
        evidence_refs.append({"source_id": brief.stem, "detail": "Campaign brief for target, goal, success event, and delivery constraints."})

    for delivery in deliveries:
        scope = next((item for item in scopes if item["scope_id"] == delivery["scope_id"]), None)
        if scope is None:
            continue

        outcome_rows = rows(
            outcome_db,
            "SELECT * FROM outcome_reports WHERE delivery_id=?",
            (delivery["delivery_id"],),
        )
        outcome = next(
            (
                row
                for row in outcome_rows
                if row["event"] == success_event
                and row["stage"] == "outcome"
                and row["count"] is not None
                and row["reported_on"] <= cutoff
                and (row["settles_on"] is None or row["settles_on"] <= cutoff)
            ),
            None,
        )
        outcome_count = int(outcome["count"]) if outcome is not None else None

        secondary_rows = rows(
            secondary_db,
            "SELECT * FROM secondary_reports WHERE delivery_id=? AND metric=?",
            (delivery["delivery_id"], secondary_metric),
        )
        secondary_row = secondary_rows[0] if secondary_rows else None
        secondary_status_name, secondary_value = secondary_status(secondary_row, cutoff)
        meets_limit = (
            limit_met(secondary_operator, secondary_value, float(secondary_limit))
            if secondary_limit is not None
            else None
        )

        primary_status = "confirmed" if outcome_count is not None else "unavailable"
        primary_value: float | int | None = None
        if outcome_count is not None and float(delivery["spend_usd"]) > 0:
            if objective == "net_value":
                unit_value = signed_unit_value(request, delivery["ad_id"])
                if unit_value is not None:
                    primary_value = round(outcome_count * unit_value - float(delivery["spend_usd"]), 6)
                    primary_status = "confirmed"
                else:
                    primary_value = outcome_count
            else:
                primary_value = round(float(delivery["spend_usd"]) / outcome_count, 6) if outcome_count > 0 else None
                if outcome_count == 0:
                    primary_status = "unavailable"

        primary_name = "net_value_usd" if objective == "net_value" else objective
        decision_metrics.append(
            {
                "ad_variant_id": delivery["ad_id"],
                "scope": {"scope_id": delivery["scope_id"]},
                "spend_usd": number(delivery["spend_usd"]),
                "qualifying_outcomes": outcome_count,
                "primary": {
                    "name": primary_name,
                    "value": number(primary_value),
                    "unit": "USD" if objective in ("cost_per_outcome", "net_value") else "count",
                    "status": primary_status,
                },
                "secondary": {
                    "name": secondary_metric,
                    "value": number(secondary_value),
                    "unit": "percent",
                    "status": secondary_status_name,
                    "operator": secondary_operator,
                    "limit": number(secondary_limit),
                    "meets_limit": meets_limit,
                },
            }
        )

        evidence_refs.append(
            {
                "source_id": delivery["delivery_id"],
                "detail": f"{delivery['ad_id']} ran in scope {delivery['scope_id']} on {delivery['delivery_date']}; ${number(delivery['spend_usd'])} spent, {number(delivery['impressions'])} impressions, {number(delivery['clicks'])} clicks.",
            }
        )
        if outcome:
            evidence_refs.append(
                {
                    "source_id": outcome["report_id"],
                    "detail": f"{outcome_count} confirmed {success_event} for {delivery['ad_id']} in {delivery['scope_id']}.",
                }
            )
        if secondary_row:
            evidence_refs.append(
                {
                    "source_id": secondary_row["report_id"],
                    "detail": (
                        f"{secondary_metric} for {delivery['ad_id']} in {delivery['scope_id']} was "
                        f"{secondary_row['numerator']} of {secondary_row['denominator']} "
                        f"({number(secondary_value)}%) at status {secondary_status_name}."
                    ),
                }
            )

        if (
            scope["eligible"] == 1
            and outcome_count is not None
            and outcome_count > 0
            and meets_limit is True
            and primary_value is not None
        ):
            candidate_map[(delivery["ad_id"], delivery["scope_id"])] = {
                "ad_id": delivery["ad_id"],
                "scope_id": delivery["scope_id"],
                "primary": primary_value,
                "outcomes": outcome_count,
                "spend": float(delivery["spend_usd"]),
            }

    limit_by_pair: dict[tuple[str, str], float] = {}
    for limit_row in rows(limits_db, "SELECT * FROM ad_limits"):
        if limit_row["effective_on"] <= cutoff:
            pair = (limit_row["ad_id"], limit_row["scope_id"])
            limit_by_pair[pair] = float(limit_row["max_spend_usd"])
            evidence_refs.append(
                {
                    "source_id": limit_row["limit_id"],
                    "detail": f"Ad {limit_row['ad_id']} has a {number(limit_row['max_spend_usd'])} USD maximum in scope {limit_row['scope_id']}.",
                }
            )

    minimum_outcomes = None
    import re
    match = re.search(r"at least (\d+)\s+confirmed outcomes?", request["question"], re.I)
    if match:
        minimum_outcomes = int(match.group(1))

    candidates = []
    for candidate in candidate_map.values():
        pair = (candidate["ad_id"], candidate["scope_id"])
        if pair in limit_by_pair and limit_by_pair[pair] <= 0:
            continue
        if minimum_outcomes is not None and candidate["outcomes"] < minimum_outcomes:
            continue
        candidates.append(candidate)

    if objective == "net_value":
        candidates.sort(key=lambda item: (-item["primary"], item["ad_id"], item["scope_id"]))
    else:
        candidates.sort(key=lambda item: (item["primary"], item["ad_id"], item["scope_id"]))

    allocations: list[dict[str, object]] = []
    remaining_budget = budget
    allocated_by_scope: dict[str, float] = {}
    for candidate in candidates:
        if remaining_budget <= 0:
            break
        pair = (candidate["ad_id"], candidate["scope_id"])
        scope = next((item for item in eligible_scopes if item["scope_id"] == candidate["scope_id"]), None)
        if scope is None:
            continue
        scope_cap = scope["max_spend_usd"]
        cap = remaining_budget
        if scope_cap is not None:
            cap = min(cap, float(scope_cap) - allocated_by_scope.get(scope["scope_id"], 0.0))
        if pair in limit_by_pair:
            cap = min(cap, limit_by_pair[pair])
        amount = round(cap, 2)
        if amount <= 0:
            continue
        allocations.append(
            {
                "ad_variant_id": candidate["ad_id"],
                "scope": {"scope_id": candidate["scope_id"]},
                "allocation_usd": amount,
            }
        )
        remaining_budget = round(remaining_budget - amount, 2)
        allocated_by_scope[scope["scope_id"]] = allocated_by_scope.get(scope["scope_id"], 0.0) + amount

    comparisons: list[dict[str, object]] = []
    comparison_deliveries = {
        delivery["delivery_id"]: delivery
        for delivery in deliveries
    }
    comparison_ids: set[str] = set()
    for delivery in deliveries:
        for ab in rows(
            ab_db,
            "SELECT * FROM ab_tests WHERE delivery_id=?",
            (delivery["delivery_id"],),
        ):
            comparison_ids.add(ab["comparison_id"])
    for comparison_id in sorted(comparison_ids):
        arms = rows(
            ab_db,
            "SELECT * FROM ab_tests WHERE comparison_id=? ORDER BY arm_id",
            (comparison_id,),
        )
        if not arms:
            continue
        varied = sorted({arm["changed_element"] for arm in arms})
        held_fixed = sorted({arm["held_fixed"] for arm in arms})
        comparisons.append(
            {
                "status": "analyzed",
                "comparison_id": comparison_id,
                "arms": [arm["arm_id"] for arm in arms],
                "varied": varied,
                "held_fixed": held_fixed,
                "finding": "Use only the recorded comparison results available by the cutoff; arm-level metrics are supported by its delivery, outcome, and secondary reports.",
            }
        )
        evidence_refs.append(
            {
                "source_id": comparison_id,
                "detail": "Completed comparison design and arm assignments used to assess whether creative claims are isolated.",
            }
        )

    question_lower = request["question"].lower()
    if any(word in question_lower for word in ("test", "experiment", "opening", "edit", "creative")):
        arm_names = ["current variant", "controlled creative change"]
        if "opening" in question_lower:
            arm_names = ["current opening", "edited opening"]
        comparisons.append(
            {
                "status": "proposed",
                "comparison_id": None,
                "arms": arm_names,
                "varied": ["the specific creative element identified in the request"],
                "held_fixed": ["audience", "placement", "copy", "offer", "CTA", "spend", "measurement window"],
                "decision_rule": f"Switch only if the primary {objective} improves and {secondary_metric} remains within {secondary_operator} {secondary_limit}%.",
            }
        )

    creative_recommendations: list[dict[str, object]] = []
    if any(word in question_lower for word in ("creative", "opening", "edit", "copy", "cta", "video", "image")):
        if allocations:
            top = allocations[0]
            creative_recommendations.append(
                {
                    "ad_variant_id": top["ad_variant_id"],
                    "element": "creative and placement",
                    "proposed_change": "Keep the funded creative as is unless the proposed controlled test settles the requested creative question.",
                    "reference": "Budgeted ad and delivery evidence available at the cutoff.",
                }
            )

    if allocations:
        parts = [
            f"Fund {item['ad_variant_id']} in {item['scope']['scope_id']} at ${item['allocation_usd']}"
            for item in allocations
        ]
        rationale = "; ".join(parts) + ". "
    else:
        rationale = "No placement is supported by confirmed outcomes and the secondary limit today. "
    rationale += (
        f"Remain at or below the {secondary_operator} {secondary_limit}% {secondary_metric} limit "
        f"and respect eligible scopes and signed spending caps."
    )

    for connection in (scopes_db, delivery_db, outcome_db, secondary_db, ad_db, limits_db, ab_db, video_db):
        connection.close()

    return {
        "case_id": case_id,
        "allocations_json": compact(allocations),
        "unallocated_budget_usd": number(round(remaining_budget, 2)),
        "decision_metrics_json": compact(decision_metrics),
        "creative_recommendations_json": compact(creative_recommendations),
        "comparisons_json": compact(comparisons),
        "evidence_refs_json": compact(evidence_refs),
        "rationale": rationale,
    }


def run(input_path: Path, output_path: Path) -> list[dict[str, object]]:
    with input_path.open("r", newline="", encoding="utf-8-sig") as handle:
        requests = list(csv.DictReader(handle))

    plans = [process_request(request) for request in requests]
    trace_dir = ROOT / "code" / "evaluation" / "traces"
    trace_dir.mkdir(parents=True, exist_ok=True)
    for request, plan in zip(requests, plans):
        trace = {
            "case_id": request["case_id"],
            "as_of": request["as_of"],
            "campaign_id": request["campaign_id"],
            "user_request": request["question"],
            "retrieved_evidence": json.loads(plan["evidence_refs_json"]),
            "decision": json.loads(plan["allocations_json"]),
            "decision_metrics": json.loads(plan["decision_metrics_json"]),
            "comparisons": json.loads(plan["comparisons_json"]),
            "rationale": plan["rationale"],
        }
        with (trace_dir / f"{request['case_id']}.json").open("w", encoding="utf-8", newline="\n") as handle:
            json.dump(trace, handle, ensure_ascii=False, indent=2)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=OUTPUT_COLUMNS, lineterminator="\n")
        writer.writeheader()
        writer.writerows(plans)
    return plans


def main() -> int:
    parser = argparse.ArgumentParser(description="Build campaign allocations from the supplied evidence.")
    parser.add_argument("--input", type=Path, default=DATA / "marketing_requests.csv")
    parser.add_argument("--output", type=Path, default=ROOT / "output.csv")
    arguments = parser.parse_args()
    plans = run(arguments.input, arguments.output)
    print(f"Wrote {len(plans)} records to {arguments.output}")
    return 0


if __name__ == "__main__":
    sys.exit(main())