"""The framework-fix lane's own facts, read out of the state database.

Where this module belongs
-------------------------
The facts are **read** here, and only here.

The read model (:mod:`plan_scheduler.snapshot`) is a projection of the
state: it is handed the facts and it consumes them.  It opens no
connection, and it must not — the panel polls it, and a read that
opens a connection of its own can block the tick it is supposed to
describe.  So the ownership is:

* the layer that owns the connection — the engine — reads the facts
  **once per panel request** and hands them over on the state;
* this module is that read;
* the read model consumes ``state["framework_fix_facts"]`` and answers
  an empty partition when the state carries none.

What the facts are
------------------
The lane's own tables: the routing layer's answer to "which plans are
the lane's own" (``plan_routing``), the registry's answer to "what
defect does each one repair", the attach table's counts, and the merge
lease's PR link.

A database that cannot be read answers an **empty set of facts**: the
partition is then empty and the ordinary lists are not filtered.  A
reader that cannot see the lane's plans must not pretend it has seen
them, and it must not take the whole snapshot down over it either.

This module reads by **table and column**.  It never decides anything
about a plan by its name: the lane's plans are the rows whose kind
says so, and nothing else.
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any, Dict, List, Mapping, Sequence

from config_paths import resolve_state_db_path

from state_machine.db.connection import open as open_state_db

from .queue import FRAMEWORK_FIX_KIND

__all__ = [
    "framework_fix_facts",
]


#: The attach statuses the partition counts.  A **blocked** attachment
#: is a plan whose work waits for this defect; a **registered** one is
#: a plan that will be re-run once the fix lands.  The two numbers are
#: the panel's "how much is waiting" and "how much is coming back".
_ATTACH_COUNTED_STATUSES = ("blocked", "registered")


def _query(conn: Any, sql: str, parameters: Sequence[Any] = ()) -> List[Any]:
    """Run one read and return its rows.

    A query that cannot run — a database that has not been migrated, a
    table that is not there — answers **no rows** rather than raising.
    The partition is then empty, which is the safe direction: a read
    that cannot see the lane's plans says so, and it does not take the
    whole snapshot down over it.
    """
    try:
        return list(conn.execute(sql, parameters))
    except Exception:  # noqa: BLE001 — a read must not take the snapshot down
        return []


def _json_object(value: Any) -> Dict[str, Any]:
    """Read a JSON column as an object.

    Anything that is not an object — a column that was never written, a
    column that holds a list, a column that holds broken JSON — is an
    empty object.  A field that cannot be read is "not known", and
    guessing a shape for it would be a second answer to whatever it
    was supposed to say.
    """
    if isinstance(value, Mapping):
        return dict(value)
    if not isinstance(value, str) or not value.strip():
        return {}
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        return {}
    return dict(parsed) if isinstance(parsed, dict) else {}


def _in_clause(values: Sequence[str]) -> str:
    """The ``IN`` clause for a list of values, as SQL text."""
    return ", ".join("?" for _ in values)


def framework_fix_facts() -> Dict[str, Any]:
    """Read the framework-fix lane's own facts from the state database.

    The facts are the lane's own tables: the routing layer's answer to
    "which plans are the lane's own" (``plan_routing``), the registry's
    answer to "what defect does each one repairs", the attach table's
    counts and the merge lease's PR link.

    A database that cannot be read answers an empty set of facts: the
    partition is then empty and the ordinary lists are not filtered.  A
    read model that cannot see the lane's plans must not pretend it has
    seen them, and it must not take the whole snapshot down over it
    either.

    Returns:
        A mapping with five keys:

        * ``plans`` — the routing rows of the lane's plans, each with
          its ``plan_id``, its ``current_phase`` and its
          ``framework_fix`` block;
        * ``registry`` — the registry row of each plan, by plan id;
        * ``attaches`` — the attach counts of each fingerprint, by
          status;
        * ``leases`` — the merge lease of each repository, by
          repository;
        * ``hits`` — the first hit of each fingerprint, by fingerprint.
    """
    facts: Dict[str, Any] = {
        "plans": [],
        "registry": {},
        "attaches": {},
        "leases": {},
        "hits": {},
    }

    try:
        path = resolve_state_db_path()
        if not path.exists():
            return facts
        conn = open_state_db(path)
    except Exception:  # noqa: BLE001 — a read must not take the snapshot down
        return facts

    try:
        conn.row_factory = sqlite3.Row

        plans = _query(
            conn,
            "SELECT plan_id, current_phase, framework_fix FROM plan_routing "
            "WHERE plan_kind = ?",
            (FRAMEWORK_FIX_KIND,),
        )
        facts["plans"] = [
            {
                "plan_id": str(row["plan_id"] or ""),
                "current_phase": row["current_phase"],
                "block": _json_object(row["framework_fix"]),
            }
            for row in plans
            if str(row["plan_id"] or "")
        ]

        plan_ids = [str(plan["plan_id"]) for plan in facts["plans"]]
        if not plan_ids:
            return facts

        registry: Dict[str, Any] = {}
        for row in _query(
            conn,
            "SELECT fingerprint, fix_plan_id, repo, status, key_json, "
            "first_seen_at, created_at, merged_at, merge_commit "
            "FROM framework_fix_registry WHERE fix_plan_id IN ("
            + _in_clause(plan_ids)
            + ")",
            plan_ids,
        ):
            registry.setdefault(str(row["fix_plan_id"] or ""), dict(row))
        facts["registry"] = registry

        fingerprints = sorted(
            {
                str(row.get("fingerprint") or "")
                for row in registry.values()
                if str(row.get("fingerprint") or "")
            }
        )
        repos = sorted(
            {
                str(row.get("repo") or "")
                for row in registry.values()
                if str(row.get("repo") or "")
            }
        )

        if fingerprints:
            marks = _in_clause(fingerprints)
            counts: Dict[str, Dict[str, int]] = {}
            for row in _query(
                conn,
                "SELECT fingerprint, status FROM framework_fix_attach "
                "WHERE fingerprint IN (" + marks + ")",
                fingerprints,
            ):
                fingerprint = str(row["fingerprint"] or "")
                status = str(row["status"] or "")
                if status not in _ATTACH_COUNTED_STATUSES:
                    continue
                counted = counts.setdefault(fingerprint, {})
                counted[status] = counted.get(status, 0) + 1
            facts["attaches"] = counts

            hits: Dict[str, Any] = {}
            for row in _query(
                conn,
                "SELECT fingerprint, plan_id, round FROM framework_fix_hit "
                "WHERE fingerprint IN (" + marks + ") ORDER BY created_at, hit_id",
                fingerprints,
            ):
                hits.setdefault(
                    str(row["fingerprint"] or ""),
                    {
                        "plan_id": str(row["plan_id"] or ""),
                        "round": int(row["round"] or 0),
                    },
                )
            facts["hits"] = hits

        if repos:
            for row in _query(
                conn,
                "SELECT repo, fix_plan_id, pr_url FROM framework_fix_merge_lease "
                "WHERE repo IN (" + _in_clause(repos) + ")",
                repos,
            ):
                facts["leases"].setdefault(str(row["repo"] or ""), dict(row))
    finally:
        conn.close()

    return facts
