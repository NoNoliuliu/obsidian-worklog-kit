"""Cross-project duplicate detection: one business item recorded under two projects.

The same work (for example a platform requirement raised for a campaign) is easily
recorded both in the project that owns it and in the project that triggered it.
Each copy then evolves on its own, and weekly / monthly reports list it twice with
diverging progress. Everything here is read-only: it finds candidate pairs for the
write guard (``possible_cross_project_duplicate``), the weekly draft notes and the
``audit-duplicates`` check. Deciding which record is primary stays with the user.
"""
from __future__ import annotations

import difflib
import re
from datetime import date, datetime
from itertools import combinations
from typing import Any, Iterable

from worklog_base import _search_normalize


# 7-digit ticket numbers (TFS 需求单), REQ/OPT/DEF labels, courseId.
ID_PATTERN = re.compile(
    r"(?<![\d.])(\d{7})(?![\d])|(?<![A-Za-z])((?:REQ|OPT|DEF)-\d{1,4})(?!\d)|courseId=(\d{8,})", re.I,
)
PERIOD_PATTERN = re.compile(r"第\s*([一二三四五六七八九十百零〇两\d]+)\s*[期场季轮批]")
STRONG_RATIO = 0.75          # near-identical wording
SHARED_ID_RATIO = 0.45       # same ticket/label and clearly related wording
GUARD_WINDOW_DAYS = 7
PAIR_WINDOW_DAYS = 3


def distinctive_ids(text: str) -> set[str]:
    found = set()
    for match in ID_PATTERN.finditer(str(text or "")):
        ticket, label, course = match.groups()
        if ticket:
            found.add(ticket)
        elif label:
            prefix, number = label.upper().split("-", 1)
            found.add(f"{prefix}-{int(number)}")  # REQ-002 and REQ-02 are the same label
        elif course:
            found.add(f"course:{course}")
    return found


def _day(value: Any) -> date | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).date()
    except ValueError:
        try:
            return date.fromisoformat(raw[:10])
        except ValueError:
            return None


def _ratio(left: str, right: str) -> float:
    if not left or not right:
        return 0.0
    if left == right:
        return 1.0
    matcher = difflib.SequenceMatcher(None, left, right, autojunk=False)
    if matcher.real_quick_ratio() < SHARED_ID_RATIO or matcher.quick_ratio() < SHARED_ID_RATIO:
        return 0.0
    return matcher.ratio()


def _shorter_side_ratio(left: str, right: str) -> float:
    """Similarity measured against the shorter text, so a short copy inside a long record still counts."""
    if not left or not right:
        return 0.0
    short, long_ = (left, right) if len(left) <= len(right) else (right, left)
    matcher = difflib.SequenceMatcher(None, short, long_, autojunk=False)
    matched = sum(block.size for block in matcher.get_matching_blocks())
    return matched / len(short)


def match_evidence(left: str, right: str) -> dict[str, Any] | None:
    """Return why two summaries look like the same item, or None."""
    left_norm, right_norm = _search_normalize(left), _search_normalize(right)
    if len(left_norm) < 8 or len(right_norm) < 8:
        return None
    left_periods, right_periods = set(PERIOD_PATTERN.findall(left)), set(PERIOD_PATTERN.findall(right))
    if left_periods and right_periods and not left_periods & right_periods:
        return None  # 第三十九期 vs 第四十期: same template, different sessions
    shared = sorted(distinctive_ids(left) & distinctive_ids(right))
    ratio = max(_ratio(left_norm, right_norm), _shorter_side_ratio(left_norm, right_norm) if shared else 0.0)
    if ratio >= STRONG_RATIO or (shared and ratio >= SHARED_ID_RATIO) or len(shared) >= 2:
        return {"similarity": round(ratio, 3), "shared_ids": shared[:6]}
    return None


def effective_nodes(nodes: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Latest, non-excluded revision of every node (list_nodes(effective_only=False) keeps history)."""
    nodes = list(nodes)
    superseded = {str(item.get("supersedes")) for item in nodes if item.get("supersedes")}
    return [item for item in nodes if not item.get("excluded") and item.get("node_id") not in superseded]


def reportable(node: dict[str, Any]) -> bool:
    """Would feed a weekly / monthly report (visibility 正常, not a plan entry)."""
    if node.get("excluded") or node.get("muted"):
        return False
    if node.get("include_in_report") is False:
        return False
    visibility = str(node.get("visibility") or "")
    if visibility and visibility != "正常":
        return False
    return node.get("kind") != "计划"


def linked_task_ids(tasks: Iterable[dict[str, Any]], task_id: str) -> set[str]:
    """task_id plus every task linked to it as primary or reference (one level, no chains)."""
    tasks = list(tasks)
    by_id = {str(item.get("task_id")): item for item in tasks}
    primary = str(by_id.get(task_id, {}).get("primary_task_id") or "") or task_id
    group = {task_id, primary}
    group.update(str(item.get("task_id")) for item in tasks if str(item.get("primary_task_id") or "") == primary)
    group.discard("")
    return group


def _brief(node: dict[str, Any], limit: int = 80) -> dict[str, Any]:
    summary = re.sub(r"\s+", " ", str(node.get("summary") or "")).strip()
    return {
        "node_id": node.get("node_id"),
        "project_id": node.get("project_id"),
        "project_name": node.get("project_name"),
        "task_id": node.get("task_id"),
        "occurred_at": str(node.get("occurred_at") or "")[:16],
        "summary": summary[:limit] + ("…" if len(summary) > limit else ""),
    }


def find_cross_project_match(
    summary: str, project_id: str, occurred: Any, nodes: Iterable[dict[str, Any]], *,
    exclude_task_ids: set[str] | None = None, window_days: int = GUARD_WINDOW_DAYS,
) -> dict[str, Any] | None:
    """Closest reportable node in *another* project that looks like the same item."""
    anchor = _day(occurred) or date.today()
    skip_tasks = exclude_task_ids or set()
    best: tuple[float, dict[str, Any], dict[str, Any]] | None = None
    for node in effective_nodes(nodes):
        if node.get("project_id") == project_id or not reportable(node):
            continue
        if str(node.get("task_id") or "") in skip_tasks:
            continue
        day = _day(node.get("occurred_at"))
        if day is None or abs((day - anchor).days) > window_days:
            continue
        evidence = match_evidence(summary, str(node.get("summary") or ""))
        if not evidence:
            continue
        score = evidence["similarity"] + 0.1 * len(evidence["shared_ids"])
        if best is None or score > best[0]:
            best = (score, node, evidence)
    if best is None:
        return None
    return {**_brief(best[1]), **best[2]}


def cross_project_pairs(
    nodes: Iterable[dict[str, Any]], tasks: Iterable[dict[str, Any]] = (), *,
    window_days: int = PAIR_WINDOW_DAYS, limit: int = 200,
) -> list[dict[str, Any]]:
    """Pairs of reportable nodes from different projects that look like one item.

    ``tasks_linked`` marks pairs whose tasks are already linked (primary/reference):
    the reference side should have been 只留档, so such a pair still needs fixing.
    """
    tasks = list(tasks)
    primary_of = {str(item.get("task_id")): str(item.get("primary_task_id") or "") for item in tasks}

    def group(task_id: str) -> str:
        return primary_of.get(task_id) or task_id

    candidates = [item for item in effective_nodes(nodes) if reportable(item)]
    pairs = []
    for left, right in combinations(candidates, 2):
        if left.get("project_id") == right.get("project_id"):
            continue
        left_day, right_day = _day(left.get("occurred_at")), _day(right.get("occurred_at"))
        if left_day is None or right_day is None or abs((left_day - right_day).days) > window_days:
            continue
        evidence = match_evidence(str(left.get("summary") or ""), str(right.get("summary") or ""))
        if not evidence:
            continue
        linked = bool(left.get("task_id")) and group(str(left.get("task_id"))) == group(str(right.get("task_id") or ""))
        pairs.append({"nodes": [_brief(left), _brief(right)], **evidence, "tasks_linked": linked})
    pairs.sort(key=lambda item: (-item["similarity"], -len(item["shared_ids"])))
    return pairs[:limit]
