"""Run a versioned, deterministic ATLAS agent evaluation manifest."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import yaml


class ManifestError(ValueError):
    """Raised when an evaluation manifest cannot be safely executed."""


def load_manifest(path: Path) -> dict[str, Any]:
    """Load and validate a deterministic evaluation manifest."""
    try:
        loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise ManifestError(f"Unable to read evaluation manifest: {type(exc).__name__}") from exc

    if not isinstance(loaded, dict) or loaded.get("version") != 1:
        raise ManifestError("Evaluation manifest must be a mapping with version: 1.")
    scenarios = loaded.get("scenarios")
    if not isinstance(scenarios, list) or not scenarios:
        raise ManifestError("Evaluation manifest must declare at least one scenario.")

    known_ids: set[str] = set()
    for scenario in scenarios:
        if not isinstance(scenario, dict):
            raise ManifestError("Each scenario must be a mapping.")
        scenario_id = scenario.get("id")
        command = scenario.get("command")
        if not isinstance(scenario_id, str) or not scenario_id or scenario_id in known_ids:
            raise ManifestError("Scenario IDs must be unique non-empty strings.")
        if (
            not isinstance(command, list)
            or not command
            or not all(isinstance(part, str) and part for part in command)
        ):
            raise ManifestError(f"Scenario '{scenario_id}' must use a non-empty command list.")
        known_ids.add(scenario_id)
    return loaded


def select_scenarios(manifest: dict[str, Any], requested: set[str]) -> list[dict[str, Any]]:
    """Select all or explicitly requested scenarios, rejecting unknown IDs."""
    scenarios = manifest["scenarios"]
    available = {scenario["id"] for scenario in scenarios}
    unknown = requested - available
    if unknown:
        raise ManifestError(f"Unknown scenario ID(s): {', '.join(sorted(unknown))}.")
    return [scenario for scenario in scenarios if not requested or scenario["id"] in requested]


def run_scenarios(scenarios: list[dict[str, Any]], cwd: Path) -> list[dict[str, Any]]:
    """Run every scenario without a shell and return secret-free result metadata."""
    results: list[dict[str, Any]] = []
    for scenario in scenarios:
        started = time.perf_counter()
        completed = subprocess.run(
            scenario["command"],
            cwd=cwd,
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        results.append(
            {
                "id": scenario["id"],
                "passed": completed.returncode == 0,
                "return_code": completed.returncode,
                "duration_seconds": round(time.perf_counter() - started, 3),
            }
        )
    return results


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--manifest",
        type=Path,
        default=Path("config/evaluations/agent_baseline.yaml"),
        help="Path to the versioned evaluation manifest.",
    )
    parser.add_argument(
        "--scenario",
        action="append",
        default=[],
        help="Run only this scenario ID; may be supplied more than once.",
    )
    parser.add_argument("--report", type=Path, help="Write secret-free JSON result metadata here.")
    args = parser.parse_args()

    try:
        manifest = load_manifest(args.manifest)
        results = run_scenarios(select_scenarios(manifest, set(args.scenario)), Path.cwd())
    except ManifestError as exc:
        print(f"Evaluation configuration error: {exc}", file=sys.stderr)
        return 2

    report = {"manifest": manifest["name"], "version": manifest["version"], "results": results}
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")

    for result in results:
        state = "PASS" if result["passed"] else "FAIL"
        print(f"{state} {result['id']} ({result['duration_seconds']}s)")
    return 0 if all(result["passed"] for result in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
