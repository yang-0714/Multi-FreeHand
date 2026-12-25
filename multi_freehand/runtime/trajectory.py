"""Visible step numbering and observed tool transitions for one agent turn."""
from __future__ import annotations

import json
from typing import Any, TypedDict

ToolResult = tuple[str, str, str]  # call ID, action description, observed result
Triple = tuple[str, str, str]  # origin description, evidence at decision time, selected action
Observation = tuple[str, str]  # description and evidence available before the model call


def step_origin(previous: list[ToolResult], incoming: list[Observation]) -> list[Observation]:
    """One decision can depend jointly on parallel calls and newly delivered messages."""
    parts = [(x, r) for _, x, r in previous] + incoming
    if not parts:
        return []
    return [("\n".join(x for x, _ in parts), "\n".join(r for _, r in parts))]


class Step(TypedDict):
    turn: int
    visible: str
    calls: list[ToolResult]
    origin: list[Observation]


class RecordedStep(Step, total=False):
    saved: bool


def visible_steps(meta: dict, items: list[dict]) -> dict[str, RecordedStep]:
    """Only complete, unchanged call/result pairs in the current transcript are selectable."""
    actions, results = {}, {}
    for item in items:
        key = item.get("call_id")
        if item.get("type") == "function_call":
            try:
                args = json.loads(item.get("arguments") or "{}")
            except (TypeError, ValueError):
                continue
            if isinstance(args, dict):
                actions[key] = args.get("description")
        elif item.get("type") == "function_call_output":
            results[key] = item.get("output")
    return {row["visible"]: row for row in meta.get("trajectory", [])
            if "origin" in row and all(actions.get(k) == x and results.get(k) == r for k, x, r in row["calls"])}


def rebase(meta: dict, retained: dict[str, RecordedStep]) -> None:
    """Renumber the retained view after a successful compaction. Trace IDs never change."""
    rows = meta["trajectory"] = list(retained.values())
    counts = {}
    for row in rows:
        turn = row["turn"]
        counts[turn] = counts.get(turn, 0) + 1
        row["visible"] = f"{len(counts)}.{counts[turn]}"
    current = meta.get("trajectory_turn")
    meta["visible_turn"] = len(counts) + int(current not in counts)
    meta["visible_count"] = counts.get(current, 0)
    meta["compression_epoch"] = meta.get("compression_epoch", 1) + 1


class TurnTrajectory:
    def __init__(self, meta: dict[str, Any]):
        self.meta = meta
        self.turn = meta["trajectory_turn"] = meta.get("trajectory_turn", 0) + 1
        meta["visible_turn"] = meta.get("visible_turn", 0) + 1
        meta["visible_count"] = 0

    def number_step(self, step: int) -> tuple[str, str]:
        meta = self.meta
        meta["visible_count"] += 1
        return (f"{meta['visible_turn']}.{meta['visible_count']}",
                f"{meta.get('compression_epoch', 1)}.{self.turn}.{step}")

    def record(self, visible: str, origin: list[Observation], results: list[ToolResult], call_count: int) -> None:
        if len(results) == call_count and results:
            self.meta.setdefault("trajectory", []).append(
                {"turn": self.turn, "visible": visible, "calls": results, "origin": origin})

    def finish(self, refs: object, view: dict[str, RecordedStep]) -> tuple[list[Triple], list[RecordedStep]]:
        error = ""
        if not isinstance(refs, list) or any(not isinstance(ref, str) for ref in refs):
            error = "finish.steps must be an array of step IDs."
        else:
            for ref in refs:
                if ref not in view:
                    error = f"Unknown step {ref!r}."
                    break
        if error:
            guidance = (f"Available: {', '.join(view)}. Retry with valid IDs or []." if view
                        else "Use steps: [].")
            raise ValueError(f"{error} {guidance}")
        triples = []
        rows = []
        for ref in dict.fromkeys(refs):
            row = view[ref]
            if row.get("saved"):
                continue
            triples.extend((action, result, output) for action, result in row["origin"]
                           for _, output, _ in row["calls"])
            rows.append(row)
        return triples, rows
