#!/usr/bin/env python3
"""Retire the cards a plan left behind — the one-shot backfill.

The problem
-----------
Every time a plan was started again, the notifier sent a NEW card and
left the OLD one in the chat, frozen on whatever frame it happened to
be on — most often a blue 「🔧 修复执行中」, which reads as "this plan
is running".  One plan had 51 cards in the chat; 846 cards had been
left across the tree, and the operator had no way to tell which card
was the live one.

The live rotation path now retires the old card before it sends the
new one (``feishu_notifier.FeishuNotifier._retire_replaced_card``).
This tool is the backfill for the cards that are ALREADY in the chat:
it finds every card a plan ever pushed — except the one that is live
now — and patches each of them into the retired form (grey
「🗄 旧卡片」, the same card ``notifications.cards.build_retired_card``
builds).

Usage
-----
    python3 scripts/retire_orphan_cards.py                     # dry run
    python3 scripts/retire_orphan_cards.py --plan 20261023-…   # dry run
    python3 scripts/retire_orphan_cards.py --apply              # do it
    python3 scripts/retire_orphan_cards.py --apply --limit 20

**Dry run is the default.**  The tool prints how many cards it would
retire and which ones, and calls no API at all.  ``--apply`` is what
makes it write.

The exit code does not explode over individual failures: a card that
expired (``gone``) or a card whose fate is unknown (``transient``)
is counted and reported, and the sweep continues.  Only a sweep that
could not start at all (no credentials, no client) exits non-zero.

Credentials come from the same place the notifier's do — the
``FeishuClient`` reads the app id from the environment and the secret
through ``credentials``.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import List, Optional, Sequence

_REPO_ROOT = Path(__file__).resolve().parent.parent
_BACKEND_DIR = _REPO_ROOT / "backend"
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from config_paths import resolve_plans_dir  # noqa: E402  (needs sys.path above)
from notifications.card_retirement import (  # noqa: E402  (needs sys.path above)
    collect_orphan_cards,
    flatten,
    retire_cards,
)


def _parse_args(argv: Optional[Sequence[str]]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Retire the cards a plan left behind (dry run unless "
            "--apply is given)."
        ),
    )
    parser.add_argument(
        "--plans-dir",
        default=None,
        help=(
            "the plans root to sweep (default: the resolved plans dir, "
            "PDT_PLANS_DIR or <repo>/plans)"
        ),
    )
    parser.add_argument(
        "--plan",
        default=None,
        help="only this plan's cards (default: every plan)",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="stop after this many cards",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=0.5,
        help="seconds between two cards (default: 0.5)",
    )
    parser.add_argument(
        "--apply",
        dest="apply",
        action="store_true",
        help="actually retire the cards (default: dry run — no API call)",
    )
    parser.add_argument(
        "--dry-run",
        dest="apply",
        action="store_false",
        help="print what would be retired and call no API (the default)",
    )
    parser.set_defaults(apply=False)
    return parser.parse_args(list(argv) if argv is not None else None)


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _parse_args(argv)

    plans_dir = (
        Path(args.plans_dir).expanduser()
        if args.plans_dir
        else resolve_plans_dir()
    )
    orphans = collect_orphan_cards(plans_dir, plan_filter=args.plan)

    cards = flatten(orphans)
    if args.limit is not None:
        cards = cards[: args.limit]

    if not cards:
        print("nothing to retire: no orphaned cards found")
        return 0

    if not args.apply:
        print(
            f"dry run: {len(cards)} card(s) would be retired "
            f"across {len(orphans)} plan(s)"
        )
        for plan_id, message_id in cards:
            print(f"  {plan_id}  {message_id}")
        print("re-run with --apply to retire them")
        return 0

    from notifications.feishu_client import FeishuClient, FeishuUnavailable

    try:
        client = FeishuClient()
    except FeishuUnavailable as exc:
        print(f"cannot sweep: the Feishu client is unavailable: {exc}",
              file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001 — the sweep reports, never crashes
        print(f"cannot sweep: {exc}", file=sys.stderr)
        return 2

    report = retire_cards(
        client, orphans, limit=args.limit, delay=args.delay,
    )
    counts = report.as_dict()
    print(
        f"retired {counts.get('ok', 0)} card(s); "
        f"{counts.get('gone', 0)} were already gone; "
        f"{counts.get('transient', 0)} could not be retired"
    )
    # A card that failed does not make the sweep a failure: the card is
    # history either way, and the counts say what is left.
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
