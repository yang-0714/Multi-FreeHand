"""Visible step numbering and observed tool transitions for one agent turn."""
from __future__ import annotations

import json
from typing import Any, TypedDict

ToolResult = tuple[str, str, str]  # call ID, action description, observed result
Triple = tuple[str, str, str]  # action description, observed result, successor


class Step(TypedDict):
    turn: int
    visible: str
    calls: list[ToolResult]


class RecordedStep(Step, total=False):
    next: list[str]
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
            if all(actions.get(k) == x and results.get(k) == r for k, x, r in row["calls"])}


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
        self.last: RecordedStep | None = None

    def number_step(self, step: int) -> tuple[str, str]:
        meta = self.meta
        meta["visible_count"] += 1
        return (f"{meta['visible_turn']}.{meta['visible_count']}",
                f"{meta.get('compression_epoch', 1)}.{self.turn}.{step}")

    def record(self, visible: str, results: list[ToolResult], call_count: int) -> None:
        if self.last is not None and (len(self.last["calls"]) == 1 or call_count == 1):
            self.last["next"] = [description for _, description, _ in results]
        self.last = None
        if len(results) == call_count and results:
            self.last = {"turn": self.turn, "visible": visible, "calls": results}
            self.meta.setdefault("trajectory", []).append(self.last)

    def finish(self, refs: object, view: dict[str, RecordedStep]) -> tuple[list[Triple], list[RecordedStep]]:
        if not isinstance(refs, list) or any(not isinstance(ref, str) or ref not in view for ref in refs):
            raise ValueError("finish.steps must list retained tool step IDs, or []")
        triples = []
        rows = []
        for ref in dict.fromkeys(refs):
            row = view[ref]
            if row.get("saved"):
                continue
            outputs = ["finish"] if row is self.last else row.get("next", [])
            if not outputs:
                raise ValueError(f"step {ref} has no unambiguous successor")
            triples.extend((action, result, output) for _, action, result in row["calls"] for output in outputs)
            rows.append(row)
        if self.last is not None:
            self.last["next"] = ["finish"]
        return triples, rows
