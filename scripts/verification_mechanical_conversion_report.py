#!/usr/bin/env python3
"""Dry-run report: how much of the stored ``code_review`` prose is mechanical?

What this script measures
-------------------------
The stored plans (``plans/*/verification_plan.json``) were written before
``repo_check`` existed, so their mechanical criteria stayed prose. This
script answers three questions, **read-only** — it never writes a plan
back:

1. How many ``code_review`` points are there, and how many of them does the
   repository's own ruler (:func:`detect_mechanical_criteria_violations`)
   call "mechanically decidable but written as prose"?
2. How many of those convert into a whole ``repo_check`` point?
3. For the ones that do not, how much is still mechanically expressible
   (the part the mixed ``mechanical_checks`` channel could take)?

Nothing is measured here that the converter cannot show for itself: the
counts come from :mod:`verification_mechanical_conversion`, the same module
the tests pin.

Usage::

    python3 scripts/verification_mechanical_conversion_report.py \\
        --plans-root <repo>/plans --project-root <repo>

Both roots default to the repository this script lives in. The stored plans
live in the main checkout (``plans/`` is git-ignored), so a worktree usually
needs both flags.
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

_REPO_ROOT = Path(__file__).resolve().parents[1]
_BACKEND_DIR = _REPO_ROOT / "backend"
for _entry in (_BACKEND_DIR, _REPO_ROOT):
    if str(_entry) not in sys.path:
        sys.path.insert(0, str(_entry))

from verification_mechanical_conversion import (  # noqa: E402
    convert_vp_to_repo_check,
    describe_conversion,
)
from verification_mechanical_criteria import (  # noqa: E402
    detect_mechanical_criteria_violations,
)

#: The method whose prose this report is about.
SOURCE_METHOD = "code_review"


@dataclass
class PlanSummary:
    """What one plan holds."""

    plan_id: str
    total_code_review: int = 0
    flagged: int = 0
    converted: int = 0
    converted_by_kind: Counter = field(default_factory=Counter)
    unconverted: int = 0
    unconverted_categories: Counter = field(default_factory=Counter)
    primary_blockers: Counter = field(default_factory=Counter)
    half_by_kind: Counter = field(default_factory=Counter)
    expressible_half: int = 0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "plan_id": self.plan_id,
            "total_code_review": self.total_code_review,
            "flagged": self.flagged,
            "converted": self.converted,
            "converted_by_kind": dict(self.converted_by_kind),
            "unconverted": self.unconverted,
            "unconverted_categories": dict(self.unconverted_categories),
            "primary_blockers": dict(self.primary_blockers),
            "half_by_kind": dict(self.half_by_kind),
            "expressible_half": self.expressible_half,
        }


@dataclass
class Report:
    """The whole dry run."""

    plans: List[PlanSummary] = field(default_factory=list)
    total_code_review: int = 0
    flagged: int = 0
    converted: int = 0
    converted_by_kind: Counter = field(default_factory=Counter)
    unconverted: int = 0
    unconverted_categories: Counter = field(default_factory=Counter)
    primary_blockers: Counter = field(default_factory=Counter)
    half_by_kind: Counter = field(default_factory=Counter)
    expressible_half: int = 0
    plans_without_flagged: int = 0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "plans": [plan.to_dict() for plan in self.plans],
            "totals": {
                "total_code_review": self.total_code_review,
                "flagged": self.flagged,
                "converted": self.converted,
                "converted_by_kind": dict(self.converted_by_kind),
                "unconverted": self.unconverted,
                "unconverted_categories": dict(self.unconverted_categories),
                "expressible_half": self.expressible_half,
                "plans_without_flagged": self.plans_without_flagged,
            },
        }


def _is_flagged(vp: Dict[str, Any]) -> bool:
    """Does the repository's ruler call this point mechanical-but-prose?

    The point is judged on its own — the way the plan guard judges it, one
    point at a time.
    """
    return bool(detect_mechanical_criteria_violations({"verification_points": [vp]}))


def summarise_plan(
    plan_path: Path, *, project_root: Optional[Path] = None,
) -> PlanSummary:
    """Count one plan's ``code_review`` points and their conversions."""
    plan_id = Path(plan_path).parent.name
    summary = PlanSummary(plan_id=plan_id)
    try:
        plan = json.loads(Path(plan_path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return summary
    if not isinstance(plan, dict):
        return summary

    points = plan.get("verification_points")
    if not isinstance(points, list):
        return summary

    for vp in points:
        if not isinstance(vp, dict):
            continue
        if str(vp.get("verification_method") or "") != SOURCE_METHOD:
            continue
        summary.total_code_review += 1
        if not _is_flagged(vp):
            continue
        summary.flagged += 1

        outcome = describe_conversion(vp, project_root=project_root)
        if outcome.converted and convert_vp_to_repo_check(
            vp, project_root=project_root
        ) is not None:
            summary.converted += 1
            for check in outcome.checks:
                summary.converted_by_kind[str(check.get("kind"))] += 1
            continue

        summary.unconverted += 1
        if outcome.checks:
            summary.expressible_half += 1
            for check in outcome.checks:
                summary.half_by_kind[str(check.get("kind"))] += 1
        # The first reason is the one that decided it — the rest are the
        # other claims of the same criterion.
        primary = (outcome.categories or ["（没有给出原因）"])[0]
        summary.primary_blockers[primary] += 1
        for category in outcome.categories or ["（没有给出原因）"]:
            summary.unconverted_categories[category] += 1

    return summary


def summarise(
    plans_root: Path, *, project_root: Optional[Path] = None,
) -> Report:
    """Count every plan under ``plans_root``."""
    report = Report()
    root = Path(plans_root)
    if not root.is_dir():
        return report
    for plan_path in sorted(root.glob("*/verification_plan.json")):
        summary = summarise_plan(plan_path, project_root=project_root)
        report.plans.append(summary)
        report.total_code_review += summary.total_code_review
        report.flagged += summary.flagged
        report.converted += summary.converted
        report.unconverted += summary.unconverted
        report.expressible_half += summary.expressible_half
        report.converted_by_kind.update(summary.converted_by_kind)
        report.unconverted_categories.update(summary.unconverted_categories)
        report.primary_blockers.update(summary.primary_blockers)
        report.half_by_kind.update(summary.half_by_kind)
        if not summary.flagged:
            report.plans_without_flagged += 1
    return report


def format_report(report: Report) -> str:
    """The human-readable report."""
    lines: List[str] = []
    header = (
        f"{'plan':<44} {'code_review':>11} {'flagged':>8} "
        f"{'converted':>10} {'unconverted':>12} {'half':>6}"
    )
    lines.append(header)
    lines.append("-" * len(header))
    for plan in report.plans:
        if not plan.flagged:
            continue
        lines.append(
            f"{plan.plan_id:<44} {plan.total_code_review:>11} "
            f"{plan.flagged:>8} {plan.converted:>10} "
            f"{plan.unconverted:>12} {plan.expressible_half:>6}"
        )
    totals = (
        f"{'TOTAL':<44} {report.total_code_review:>11} "
        f"{report.flagged:>8} {report.converted:>10} "
        f"{report.unconverted:>12} {report.expressible_half:>6}"
    )
    lines.append("-" * len(header))
    lines.append(totals)
    lines.append("")
    lines.append(f"plans scanned: {len(report.plans)} "
                 f"(without a flagged point: {report.plans_without_flagged})")
    if report.converted_by_kind:
        kinds = "，".join(
            f"{kind}={count}" for kind, count in sorted(report.converted_by_kind.items())
        )
        lines.append(f"converted by kind: {kinds}")
    lines.append(
        f"expressible half (mechanical_checks candidates): {report.expressible_half}"
    )
    if report.half_by_kind:
        kinds = "，".join(
            f"{kind}={count}"
            for kind, count in sorted(report.half_by_kind.items())
        )
        lines.append(f"expressible half by kind: {kinds}")
    if report.primary_blockers:
        lines.append("why not converted (the deciding reason of each point):")
        for reason, count in report.primary_blockers.most_common():
            lines.append(f"  {count:>4}  {reason}")
    if report.unconverted_categories:
        lines.append("why not converted (by reason):")
        for reason, count in report.unconverted_categories.most_common():
            lines.append(f"  {count:>4}  {reason}")
    return "\n".join(lines)


def main(argv: Optional[List[str]] = None) -> int:
    """Run the dry run; print the report; exit 0."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--plans-root", type=Path, default=_REPO_ROOT / "plans",
        help="the directory holding <plan-id>/verification_plan.json",
    )
    parser.add_argument(
        "--project-root", type=Path, default=_REPO_ROOT,
        help="the tree the checks would be judged against",
    )
    parser.add_argument(
        "--json", action="store_true",
        help="print the report as JSON instead of a table",
    )
    args = parser.parse_args(argv)

    plans_root = Path(args.plans_root).expanduser()
    project_root = Path(args.project_root).expanduser()
    if not plans_root.is_dir():
        print(
            f"no plans under {plans_root} — pass --plans-root "
            "(the stored plans live in the main checkout; plans/ is git-ignored)",
            file=sys.stderr,
        )
        return 2

    report = summarise(plans_root, project_root=project_root)
    if not report.plans:
        print(
            f"no verification_plan.json found under {plans_root} — the stored "
            "plans live in the main checkout (plans/ is git-ignored); pass "
            "--plans-root and --project-root",
            file=sys.stderr,
        )
    if args.json:
        print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
    else:
        print(format_report(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
