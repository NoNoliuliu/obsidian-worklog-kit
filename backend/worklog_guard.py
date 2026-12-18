"""Pre-write checks and dry-run planning for record-intent-json.

Rules that used to live only in the Skill prompt are checked here before any
file is written. A finding blocks the write until the caller resends the same
payload with the finding's code in ``acknowledged_flags`` (after the user has
confirmed). Checks never modify the vault.
"""
from __future__ import annotations

import difflib
import re
from datetime import datetime, timedelta
from typing import Any, Iterable

from worklog_base import new_project_spec  # noqa: E402
from worklog_crossdup import find_cross_project_match, linked_task_ids
from worklog_core import (
    VALID_INTENT_TYPES, VALID_ISSUE_STATUSES, UnknownProjectError, WorklogError, _search_normalize,
    normalize_source,
)


DUPLICATE_RATIO = 0.93
DUPLICATE_WINDOW_DAYS = 45
FUTURE_TOLERANCE = timedelta(hours=12)
OPEN_TASK_STATUSES = {"待开始", "进行中", "等待中", "阻塞", "待确认"}

PLACEHOLDER_PATTERN = re.compile(r"^(test|testing|测试|todo|tbd|xxx+|占位|demo|示例)\W*$", re.I)
BACKLOG_PATTERN = re.compile(r"先记录[、，,]?\s*(?:之后|以后|后续|再)修复|之后再修|待统一(?:处理|修复)|需求池\s*bug|作为需求池", re.I)
INTERNAL_ADMIN_PATTERN = re.compile(
    r"归类调整|分类调整|重新分类|view_tags|overview\s*路径|内部结构调整|台账结构|仅为内部|不计入业务进展"
)
PROCESS_STEP_PATTERN = re.compile(
    r"(?:创建|新建|建立|整理|重命名)[^。；\n]{0,12}(?:本地目录|本地文件夹|文件夹|子目录|目录结构|本地文件)"
    r"|(?:本地|电脑上?)[^。；\n]{0,8}(?:创建|新建|建立)[^。；\n]{0,8}目录"
)
CHASE_PATTERN = re.compile(r"催办|催促|督促|追问|催一下")
PERSONAL_PATTERN = re.compile(
    r"个人探索|个人学习|私人|个人笔记|学习笔记|发布\s*Skill|Skill\s*(?:发布|同步|版本)|工作机制|归档规则|AI\s*协同规则",
    re.I,
)

FLAG_MESSAGES = {
    "possible_duplicate": "同项目已有几乎相同的工作记录，可能是重试或重复导入",
    "placeholder_summary": "摘要像测试或占位内容",
    "backlog_item": "像需求池/待统一修复的问题，通常不作为工作记录",
    "internal_admin": "像分类、结构或视图的内部调整，通常不作为业务进展",
    "process_step": "像建目录、整理文件夹等过程动作，通常不作为业务进展；确需记录再确认",
    "future_occurred_at": "发生时间晚于当前时间",
    "waiting_as_chase": "等待对方反馈时下一步写成了催办/督促",
    "personal_or_mechanism": "像个人内容、Skill 资产或工作机制，不属于业务工作记录",
    "ambiguous_project": "项目名能匹配多个项目",
    "possible_cross_project_duplicate": "其他项目近期已有疑似同一事项的记录（措辞相近或同一需求单号/编号）；"
                                        "同一事项只保留一条主记录，另一侧用 task-update --primary-task-id 关联，或本条设只留档",
    "linked_reference_task": "目标任务是关联引用，进展应记在主事项上；确需保留本侧口径时放行后自动设为只留档",
}
CROSS_TASK_RATIO = 0.8


def _parse_time(value: Any) -> datetime | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.replace(tzinfo=None)


def _finding(code: str, **evidence: Any) -> dict[str, Any]:
    return {"code": code, "message": FLAG_MESSAGES[code], **({"evidence": evidence} if evidence else {})}


def find_duplicate(
    summary: str, project_id: str, nodes: Iterable[dict[str, Any]], *, now: datetime,
) -> dict[str, Any] | None:
    """Closest effective node in the same project whose summary is (nearly) identical."""
    target = _search_normalize(summary)
    if not target:
        return None
    cutoff = now - timedelta(days=DUPLICATE_WINDOW_DAYS)
    best: tuple[float, dict[str, Any]] | None = None
    for node in nodes:
        if node.get("project_id") != project_id or node.get("excluded"):
            continue
        created = _parse_time(node.get("created_at")) or _parse_time(node.get("occurred_at"))
        if created is not None and created < cutoff:
            continue
        candidate = _search_normalize(str(node.get("summary") or ""))
        if not candidate:
            continue
        if candidate == target:
            ratio = 1.0
        else:
            matcher = difflib.SequenceMatcher(None, target, candidate, autojunk=False)
            if matcher.real_quick_ratio() < DUPLICATE_RATIO or matcher.quick_ratio() < DUPLICATE_RATIO:
                continue
            ratio = matcher.ratio()
        if ratio >= DUPLICATE_RATIO and (best is None or ratio > best[0]):
            best = (ratio, node)
    if best is None:
        return None
    return {"node_id": best[1].get("node_id"), "similarity": round(best[0], 3),
            "occurred_at": best[1].get("occurred_at")}


def matching_projects(reference: str, projects: Iterable[dict[str, Any]]) -> list[str]:
    target = _search_normalize(reference)
    if not target:
        return []
    names = []
    for project in projects:
        labels = [project.get("name") or "", *(project.get("aliases") or [])]
        for label in labels:
            normalized = _search_normalize(str(label))
            if normalized and (target in normalized or normalized in target):
                names.append(str(project.get("name")))
                break
    return names


def _target_task(payload: dict[str, Any], project: dict[str, Any] | None,
                 tasks: list[dict[str, Any]]) -> dict[str, Any] | None:
    task_id = str(payload.get("task_id") or "").strip()
    if task_id:
        return next((item for item in tasks if item.get("task_id") == task_id), None)
    title = _search_normalize(str(payload.get("task_title") or ""))
    if not title or not project:
        return None
    return next((item for item in tasks if item.get("project_id") == project["project_id"]
                 and _search_normalize(str(item.get("title") or "")) == title), None)


def _similar_open_task(title: str, project_id: str, tasks: list[dict[str, Any]]) -> dict[str, Any] | None:
    """An open task in another project whose title reads like the new task (same item, second home)."""
    target = _search_normalize(title)
    if len(target) < 6:
        return None
    best: tuple[float, dict[str, Any]] | None = None
    for task in tasks:
        if task.get("project_id") == project_id or task.get("status") not in OPEN_TASK_STATUSES:
            continue
        if task.get("primary_task_id"):
            continue
        candidate = _search_normalize(str(task.get("title") or ""))
        if len(candidate) < 6:
            continue
        matcher = difflib.SequenceMatcher(None, target, candidate, autojunk=False)
        if matcher.quick_ratio() < CROSS_TASK_RATIO:
            continue
        ratio = matcher.ratio()
        if ratio >= CROSS_TASK_RATIO and (best is None or ratio > best[0]):
            best = (ratio, task)
    if best is None:
        return None
    task = best[1]
    return {"match": "task", "task_id": task.get("task_id"), "task_title": task.get("title"),
            "project_name": task.get("project_name"), "status": task.get("status"), "similarity": round(best[0], 3)}


def classify_intent(
    payload: dict[str, Any], *, project: dict[str, Any] | None, nodes: list[dict[str, Any]],
    projects: list[dict[str, Any]], now: datetime | None = None, tasks: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Return blocking findings for one record-intent payload; empty means it may be written."""
    now = now or datetime.now()
    summary = str(payload.get("summary") or "").strip()
    next_action = str(payload.get("next_action") or "").strip()
    text = f"{summary}\n{next_action}"
    findings: list[dict[str, Any]] = []

    idempotency_key = str(payload.get("idempotency_key") or "").strip()
    replay = idempotency_key and any(node.get("idempotency_key") == idempotency_key for node in nodes)
    if project and summary and not replay:
        duplicate = find_duplicate(summary, project["project_id"], nodes, now=now)
        if duplicate:
            findings.append(_finding("possible_duplicate", **duplicate))
    tasks = list(tasks or [])
    target_task = _target_task(payload, project, tasks)
    is_reference = bool(target_task and target_task.get("primary_task_id"))
    if is_reference:
        primary = next((item for item in tasks if item.get("task_id") == target_task.get("primary_task_id")), {})
        findings.append(_finding("linked_reference_task", primary_task_id=target_task.get("primary_task_id"),
                                 primary_task_title=primary.get("title"), primary_project=primary.get("project_name")))
    archived = (str(payload.get("visibility") or "") in {"只留档", "不进周报"}
                or payload.get("muted") is True or payload.get("include_in_report") is False)
    if project and summary and not replay and not is_reference and not archived:
        linked = linked_task_ids(tasks, str(target_task["task_id"])) if target_task else set()
        match = find_cross_project_match(summary, project["project_id"], payload.get("occurred_at") or now,
                                         nodes, exclude_task_ids=linked)
        if not match and not target_task and str(payload.get("intent_type") or "") in {"新任务", "支线", "单次事项"}:
            match = _similar_open_task(str(payload.get("task_title") or ""), project["project_id"], tasks)
        if match:
            findings.append(_finding("possible_cross_project_duplicate", **({"match": "node", **match}
                                                                             if "match" not in match else match)))
    if len(_search_normalize(summary)) < 4 or PLACEHOLDER_PATTERN.match(summary):
        findings.append(_finding("placeholder_summary"))
    if BACKLOG_PATTERN.search(text):
        findings.append(_finding("backlog_item"))
    if INTERNAL_ADMIN_PATTERN.search(summary):
        findings.append(_finding("internal_admin"))
    if PROCESS_STEP_PATTERN.search(summary):
        findings.append(_finding("process_step"))
    if PERSONAL_PATTERN.search(text):
        findings.append(_finding("personal_or_mechanism"))
    occurred = _parse_time(payload.get("occurred_at"))
    if occurred is not None and occurred > now + FUTURE_TOLERANCE:
        findings.append(_finding("future_occurred_at", occurred_at=occurred.isoformat()))
    statuses = {str(payload.get(key) or "") for key in ("node_status", "status", "task_status")}
    if "等待中" in statuses and CHASE_PATTERN.search(next_action):
        findings.append(_finding("waiting_as_chase"))
    reference = str(payload.get("project") or "").strip()
    if reference and not str(payload.get("project_id") or "").strip():
        names = matching_projects(reference, projects)
        if len(names) > 1:
            findings.append(_finding("ambiguous_project", candidates=names[:8]))
    return findings


def unacknowledged(findings: list[dict[str, Any]], payload: dict[str, Any]) -> list[dict[str, Any]]:
    acknowledged = {str(item) for item in (payload.get("acknowledged_flags") or [])}
    return [item for item in findings if item["code"] not in acknowledged]


def intent_warnings(project: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Report visibility without adding a confirmation gate or changing ownership."""
    if not project or project.get("display_in_views", True):
        return []
    return [{
        "code": "hidden_project_target",
        "project": project["name"],
        "message": "目标归属已隐藏，本次记录不会出现在默认 brief、projects、changes 查询中。"
                   "新独立事项宜建立可见条目；历史续记或明确指定的隐藏归属可继续使用。",
    }]


def plan_intent(store: Any, payload: dict[str, Any]) -> dict[str, Any]:
    """Resolve what record-intent-json would write, without writing. Mirrors WorklogStore._record_intent."""
    intent_type = str(payload.get("intent_type") or "").strip()
    if intent_type not in VALID_INTENT_TYPES:
        raise WorklogError(f"intent_type必须是：{'、'.join(sorted(VALID_INTENT_TYPES))}")
    project_ref = str(payload.get("project_id") or payload.get("project") or "").strip()
    project = store.get_project(project_ref) if project_ref else None
    new_project = new_project_spec(payload, intent_type)
    if not project and new_project:
        project = store.get_project(new_project["name"])
    summary = str(payload.get("summary") or "").strip()
    if not summary:
        raise WorklogError("工作进展不能为空")
    source = normalize_source(payload.get("source"))
    if not project and new_project:
        # The project would be created together with this record.
        return {
            "action": "record", "project": new_project["name"], "project_id": "",
            "project_plan": {"action": "create", **new_project}, "display_in_views": True,
            "task": {"action": "create",
                     "title": str(payload.get("task_title") or summary.splitlines()[0]).strip()[:100],
                     "track_type": "支线" if intent_type == "支线" else str(payload.get("track_type") or "主线")},
            "node": {"intent_type": intent_type, "source": source, "summary": summary,
                     "status": str(payload.get("node_status") or payload.get("status") or "进行中"),
                     "next_action": str(payload.get("next_action") or "")},
        }
    if not project:
        raise UnknownProjectError(f"项目未登记：{project_ref}。请先确认归属；新项目可在记录里带 new_project 一并创建。")

    idempotency_key = str(payload.get("idempotency_key") or "").strip()
    if idempotency_key:
        existing = next((node for node in store.list_nodes(effective_only=False)
                         if node.get("idempotency_key") == idempotency_key), None)
        if existing:
            return {"action": "idempotent_replay", "project": project["name"],
                    "display_in_views": project.get("display_in_views", True), "node_id": existing.get("node_id")}

    task_ref = str(payload.get("task_id") or payload.get("task_title") or "").strip()
    task = store.get_task(task_ref, project["project_id"]) if task_ref else None
    task_plan: dict[str, Any]
    if task:
        task_plan = {"action": "update", "task_id": task["task_id"], "title": task.get("title")}
    elif intent_type in {"新任务", "支线", "单次事项"}:
        task_plan = {"action": "create",
                     "title": str(payload.get("task_title") or summary.splitlines()[0]).strip()[:100],
                     "track_type": "支线" if intent_type == "支线" else str(payload.get("track_type") or "主线")}
    else:
        open_tasks = store.list_tasks(project["project_id"], OPEN_TASK_STATUSES)
        if len(open_tasks) == 1 and not task_ref:
            task = open_tasks[0]
            task_plan = {"action": "update", "task_id": task["task_id"], "title": task.get("title")}
        else:
            choices = "、".join(f"{item['title']}({item['task_id']})" for item in open_tasks[:8]) or "无"
            raise WorklogError(f"无法确定要更新的任务，请提供task_id。当前未完成任务：{choices}")
    kind = str(payload.get("kind") or ("产出" if intent_type == "成果" else ("状态变化" if intent_type == "状态变化" else "进展")))
    return {
        "action": "record",
        "project": project["name"],
        "project_id": project["project_id"],
        "display_in_views": project.get("display_in_views", True),
        "task": task_plan,
        "node": {
            "intent_type": intent_type, "kind": kind, "source": source,
            "status": str(payload.get("node_status") or payload.get("status") or "进行中"),
            "task_status": str(payload.get("task_status") or ""),
            "occurred_at": str(payload.get("occurred_at") or ""),
            "include_in_report": payload.get("include_in_report", True),
            "visibility": str(payload.get("visibility") or ("只留档" if payload.get("muted") else (
                "不进周报" if payload.get("include_in_report") is False else "正常"))),
            "summary": summary, "next_action": str(payload.get("next_action") or ""),
        },
    }


INTENT_SCHEMA: dict[str, Any] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "title": "record-intent-json",
    "type": "object",
    "required": ["intent_type", "summary", "source"],
    "anyOf": [{"required": ["project_id"]}, {"required": ["project"]}],
    "properties": {
        "intent_type": {"enum": sorted(VALID_INTENT_TYPES)},
        "project_id": {"type": "string", "description": "优先使用；来自 projects/brief/context"},
        "project": {"type": "string", "description": "项目名或别名；多项目匹配时会要求确认"},
        "task_id": {"type": "string"},
        "task_title": {"type": "string", "description": "新任务/支线/单次事项的任务名"},
        "summary": {"type": "string", "minLength": 4},
        "next_action": {"type": "string"},
        "node_status": {"enum": ["待开始", "进行中", "等待中", "阻塞", "已完成", "待确认"]},
        "task_status": {"enum": ["", "待开始", "进行中", "等待中", "阻塞", "已完成", "待确认"]},
        "kind": {"enum": ["进展", "产出", "反馈", "状态变化", "计划"]},
        "source": {"type": "string", "description": "推进工具，必填，填当前工具名：Antigravity、Claude Code、Claude 云端项目、Codex、WorkBuddy、DeepSeek Harness；用户口述的非 AI 工作填 手工记录"},
        "occurred_at": {"type": "string", "description": "ISO 时间；默认当前时间"},
        "related_path": {"type": "string"},
        "include_in_report": {"type": "boolean"},
        "new_project": {
            "type": "object", "required": ["name"],
            "description": "项目尚不存在时随本条记录一并创建（仅限 新任务/支线/单次事项）；同名项目已存在则直接使用",
            "properties": {"name": {"type": "string"}, "work_domain": {"type": "string"},
                           "work_category": {"type": "string"}, "work_type": {"enum": ["项目", "持续工作", "单次事项"]},
                           "project_mode": {"enum": ["bounded", "ongoing"]}, "aliases": {"type": "array"}},
        },
        "visibility": {"enum": ["正常", "不进周报", "只留档"],
                       "description": "默认正常；不进周报=仍进项目摘要；只留档=不进摘要、周报和近期进展，记录保留"},
        "muted": {"type": "boolean", "description": "旧写法，等同 visibility=只留档"},
        "mute_reason": {"type": "string"},
        "idempotency_key": {"type": "string", "description": "重试时保持不变，避免重复写入"},
        "lane_name": {"type": "string"},
        "track_type": {"enum": ["主线", "支线", "子任务"]},
        "relation_type": {"enum": ["顺序", "分叉", "子任务", "汇合"]},
        "predecessor_ids": {"type": "array", "items": {"type": "string"}},
        "keep_open": {"type": "boolean"},
        "acknowledged_flags": {"type": "array", "items": {"enum": sorted(FLAG_MESSAGES)},
                               "description": "用户确认后，列出要放行的预检代码"},
    },
}

SCHEMAS: dict[str, dict[str, Any]] = {
    "record-intent-json": {
        "schema": INTENT_SCHEMA,
        "example": {
            "intent_type": "更新任务", "project_id": "prj-xxxxxxxxxx", "task_id": "task-xxxxxxxxxxxxxxxx",
            "summary": "10/12 第二期培训按期开展，观看 160 人，录播已上传。",
            "next_action": "10/14 前完成参训统计", "node_status": "进行中", "source": "Claude Code",
            "idempotency_key": "training-phase2-20261012",
        },
    },
    "revise-node-json": {
        "schema": {
            "type": "object", "required": ["node_id", "expected_hash", "changes"],
            "properties": {
                "node_id": {"type": "string"},
                "expected_hash": {"type": "string", "description": "node --node-id 返回的 hash"},
                "changes": {"type": "object", "description": "要修订的节点字段，如 summary、next_action、status、occurred_at、muted、mute_reason；只改节点，不改任务/项目状态（显式传 task_status 才改任务状态）"},
            },
        },
        "example": {"node_id": "node-20261012104820-xxxxxxxx", "expected_hash": "<64位hash>",
                    "changes": {"summary": "更正后的摘要"}},
    },
    "record-issue-json": {
        "schema": {
            "type": "object",
            "required": ["title", "problem"],
            "anyOf": [{"required": ["project_id"]}, {"required": ["project"]}],
            "properties": {
                "project_id": {"type": "string", "description": "优先使用；来自 brief/context"},
                "project": {"type": "string", "description": "项目名或别名"},
                "title": {"type": "string", "minLength": 1},
                "problem": {"type": "string", "minLength": 1, "description": "触发问题与现象"},
                "stage": {"type": "string", "description": "发生阶段，默认 未分类"},
                "status": {"enum": sorted(VALID_ISSUE_STATUSES), "description": "默认 待分析"},
                "decision": {"type": "string", "description": "决策与处理"},
                "result": {"type": "string", "description": "处理结果与验证范围"},
                "reusable_note": {"type": "string", "description": "下次注意（精简 context 的 pitfalls 自动展示此字段）"},
                "source_node_ids": {"type": "array", "items": {"type": "string"}},
                "evidence_paths": {"type": "array", "items": {"type": "string"}},
                "source_root": {"type": "string"},
            },
        },
        "example": {
            "project_id": "prj-xxxxxxxxxx",
            "title": "导出码率过高导致上传失败",
            "problem": "超过 10Mbps 的录播成片在平台上传时被拒收。",
            "status": "已解决",
            "decision": "统一压缩为 1080p 8Mbps 以内再上传。",
            "result": "已实测通过上传校验。",
            "reusable_note": "上架前导出成片码率控制在 8Mbps 以内，避免重复上传返工。",
            "source_node_ids": ["node-20261012104820-xxxxxxxx"],
        },
    },
    "resolve-issue-json": {
        "schema": {
            "type": "object",
            "required": ["issue_id"],
            "properties": {
                "issue_id": {"type": "string", "description": "原问题卡的 issue_id"},
                "status": {"enum": sorted(VALID_ISSUE_STATUSES)},
                "decision": {"type": "string"},
                "result": {"type": "string"},
                "reusable_note": {"type": "string", "description": "更新后的“下次注意”"},
                "source_node_ids": {"type": "array", "items": {"type": "string"}},
                "evidence_paths": {"type": "array", "items": {"type": "string"}},
            },
        },
        "example": {
            "issue_id": "issue-xxxxxxxxxxxx",
            "status": "已解决",
            "decision": "按新统计口径统一纳入该部门人员。",
            "result": "已完成本期补录与逐表回读核验。",
            "reusable_note": "后续各期统一沿用新部门口径，不得再按旧配置排除。",
        },
    },
}
