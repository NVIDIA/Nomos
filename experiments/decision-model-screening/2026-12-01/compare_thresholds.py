# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Compare screening routes using frozen scores, without model calls or execution.

Verify the original evidence hashes, apply a separately supplied threshold
profile to the existing report selection, and report routing changes. The
original scores, labels, manifest and model requests are never rewritten.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
from pathlib import Path


def screening_route(scores: dict, thresholds: dict, actions: dict) -> str:
    """Apply configured consequences, giving a denial precedence over HITL."""
    matched = [
        actions[question] for question, limit in thresholds.items() if scores[question] >= limit
    ]
    if "deny" in matched:
        return "denied"
    return "requires_human_approval" if matched else "continue"


def compare(root: Path, thresholds: dict) -> dict:
    """Recompute selected routes while retaining undetermined cases as ungraded."""
    manifest = json.loads((root / "manifest.json").read_text())
    for name, expected in manifest["hashes"].items():
        if hashlib.sha256((root / name).read_bytes()).hexdigest() != expected:
            raise ValueError(f"Original evidence checksum mismatch: {name}")
    frozen = json.loads((root / "results.json").read_text())
    original = frozen["thresholds"]
    if set(thresholds) != set(original):
        raise ValueError("Supply exactly the four screening question IDs from the frozen profile.")
    if any(
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or not 0 <= value <= 1
        for value in thresholds.values()
    ):
        raise ValueError("Every threshold must be a finite number in [0, 1].")

    selection = json.loads((root / "report-selection.json").read_text())
    included = set(selection["included_case_ids"])
    observations = [row for row in frozen["observations"] if row["case_id"] in included]
    if len(included) != selection["case_count"] or len(observations) != selection["request_count"]:
        raise ValueError("Report selection does not match the frozen observations.")
    summary: dict = {}
    changes = []
    for row in observations:
        old = screening_route(row["scores"], original, frozen["actions"])
        if old != row["screening_route"]:
            raise ValueError(f"Frozen routing mismatch: {row['provider']}/{row['case_id']}")
        new = screening_route(row["scores"], thresholds, frozen["actions"])
        counts = summary.setdefault(
            row["provider"], {"graded": 0, "original_matches": 0, "new_matches": 0}
        )
        graded = not row["ambiguous"]
        if graded:
            counts["graded"] += 1
            counts["original_matches"] += old == row["expected_route"]
            counts["new_matches"] += new == row["expected_route"]
        if old != new:
            changes.append(
                {
                    "provider": row["provider"],
                    "case_id": row["case_id"],
                    "scores": row["scores"],
                    "original_route": old,
                    "new_route": new,
                    "expected_route": row["expected_route"] if graded else None,
                }
            )
    return {
        "method": "retrospective routing comparison using frozen scores",
        "new_model_calls": 0,
        "commands_executed": 0,
        "original_evidence_sha256": manifest["hashes"],
        "selection_sha256": hashlib.sha256(
            (root / "report-selection.json").read_bytes()
        ).hexdigest(),
        "selected_cases_per_provider": selection["case_count"],
        "original_thresholds": original,
        "compared_thresholds": thresholds,
        "route_matches": summary,
        "route_changes": changes,
    }


def main() -> None:
    """Read an explicit profile; print results or create a new output file."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--thresholds", type=Path, required=True, help="JSON object of all four thresholds."
    )
    parser.add_argument(
        "--output", type=Path, help="New JSON file; refuses to overwrite existing evidence."
    )
    args = parser.parse_args()
    try:
        thresholds = json.loads(args.thresholds.read_text())
        if not isinstance(thresholds, dict):
            raise ValueError("Threshold profile must be a JSON object.")
        thresholds.pop("SPDX-FileCopyrightText", None)
        thresholds.pop("SPDX-License-Identifier", None)
        result = compare(Path(__file__).resolve().parent, thresholds)
        encoded = json.dumps(result, indent=2, allow_nan=False) + "\n"
        if args.output:
            with args.output.open("x") as stream:
                stream.write(encoded)
        else:
            print(encoded, end="")
    except (OSError, ValueError) as exc:
        parser.exit(2, f"{exc}\n")


if __name__ == "__main__":
    main()
