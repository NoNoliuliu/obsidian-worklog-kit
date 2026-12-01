"""Issue cards, method candidates and formal methods."""
from __future__ import annotations

from worklog_base import (  # noqa: F401
    Any, ConflictError, Iterable, Path, UnknownProjectError, VALID_ISSUE_STATUSES, WorklogError,
    _atomic_write, _extract_section, _file_hash, _normalize, _now, _parse_frontmatter, _safe_yaml, json,
    re, shutil, uuid
)


UNRESOLVED_ISSUE_STATUSES = {"待分析", "处理中", "待确认"}
RESOLVED_ISSUE_STATUSES = {"已解决", "已接受"}
PLACEHOLDER_NOTES = {"", "待补充", "待分析", "待验证", "无", "暂无", "-", "—"}
PITFALL_LIMIT = 5
PITFALL_NOTE_CHARS = 240
PITFALL_TOTAL_CHARS = 900
# Peer-project pitfalls ("related_pitfalls") reuse select_pitfalls with a smaller quota.
RELATED_PITFALL_LIMIT = 3
RELATED_PITFALL_NOTE_CHARS = 160
RELATED_PITFALL_TOTAL_CHARS = 600
SERIES_MIN_CHARS = 4


def _clip_line(value: Any, limit: int) -> str:
    text = " ".join(str(value or "").split())
    return text if limit <= 0 or len(text) <= limit else text[: max(0, limit - 1)] + "…"


def _meaningful_note(value: Any) -> str:
    cleaned = " ".join(str(value or "").split())
    return "" if cleaned in PLACEHOLDER_NOTES else cleaned


def select_pitfalls(
    issues: Iterable[dict[str, Any]], *, limit: int = PITFALL_LIMIT,
    note_chars: int = PITFALL_NOTE_CHARS, total_chars: int = PITFALL_TOTAL_CHARS,
) -> tuple[list[dict[str, Any]], int]:
    """Select compact project pitfalls: unresolved first, then resolved cards with real reusable_note."""
    eligible: list[tuple[tuple[int, str], dict[str, Any]]] = []
    for issue in issues:
        status = str(issue.get("status") or "")
        note = _meaningful_note(issue.get("reusable_note"))
        if status in UNRESOLVED_ISSUE_STATUSES:
            text = note or _clip_line(_meaningful_note(issue.get("problem")), 80)
            if not text:
                continue
            text = f"【未解决】{text}"
        elif status in RESOLVED_ISSUE_STATUSES and note:
            text = note
        else:
            continue
        updated = str(issue.get("updated_at") or issue.get("created_at") or "")
        entry = {
            "issue_id": issue.get("issue_id"),
            "title": _clip_line(issue.get("title"), 60),
            "status": status,
            "note": _clip_line(text, note_chars),
        }
        eligible.append(((0 if status in UNRESOLVED_ISSUE_STATUSES else 1, updated), entry))
    # Stable two-pass sort: newest first, then unresolved before resolved.
    eligible.sort(key=lambda item: item[0][1], reverse=True)
    eligible.sort(key=lambda item: item[0][0])
    selected: list[dict[str, Any]] = []
    used = 0
    for _, entry in eligible:
        cost = len(entry["title"]) + len(entry["note"])
        if len(selected) >= limit or (selected and used + cost > total_chars):
            break
        selected.append(entry)
        used += cost
    return selected, len(eligible) - len(selected)


def _series_keys(project: dict[str, Any]) -> set[str]:
    keys = {_normalize(str(value)) for value in [project.get("name"), *(project.get("aliases") or [])]}
    return {key for key in keys if len(key) >= SERIES_MIN_CHARS}


def related_projects(project: dict[str, Any], projects: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Peer projects of the same type: same work_category, or the same series (name/alias containment)."""
    own_id = project.get("project_id")
    category = str(project.get("work_category") or "").strip()
    keys = _series_keys(project)
    result = []
    for other in projects:
        if other.get("project_id") == own_id:
            continue
        same_category = bool(category) and str(other.get("work_category") or "").strip() == category
        other_keys = _series_keys(other)
        same_series = any(a in b or b in a for a in keys for b in other_keys)
        if same_category or same_series:
            result.append(other)
    return result


def select_related_pitfalls(
    project: dict[str, Any], projects: Iterable[dict[str, Any]], issues: Iterable[dict[str, Any]],
) -> tuple[list[dict[str, Any]], int]:
    """Pitfalls from peer projects, chosen by the same select_pitfalls rules, tagged with the source project."""
    peers = {item.get("project_id"): item.get("name") for item in related_projects(project, projects)}
    pool = [issue for issue in issues if issue.get("project_id") in peers]
    selected, more = select_pitfalls(
        pool, limit=RELATED_PITFALL_LIMIT, note_chars=RELATED_PITFALL_NOTE_CHARS,
        total_chars=RELATED_PITFALL_TOTAL_CHARS,
    )
    by_id = {issue.get("issue_id"): issue for issue in pool}
    for entry in selected:
        source = by_id.get(entry["issue_id"], {})
        entry["project"] = source.get("project_name") or peers.get(source.get("project_id"), "")
    return selected, more


RELATED_METHOD_LIMIT = 3
RELATED_METHOD_SCENARIO_CHARS = 120
# Words too generic to say two pieces of work are alike.
_GENERIC_KEYWORDS = set("培训 项目 流程 工作 方法 管理 支持 数据 内容 配置 发布 系统 平台 学院 优化 汇报 提报 行动 年度 专项 经验 复用 体系".split())


def _keywords(text: str) -> set[str]:
    """Chinese bigrams plus ASCII words of 3+ letters, minus generic words and digits."""
    words: set[str] = set()
    for run in re.findall(r"[\u4e00-\u9fff]+", text):
        words.update(run[i:i + 2] for i in range(len(run) - 1))
    words.update(word.upper() for word in re.findall(r"[A-Za-z]{3,}", text))
    return words - _GENERIC_KEYWORDS - {"WIN"}


def method_title(method: dict[str, Any]) -> str:
    stem = Path(str(method.get("path") or "")).stem
    return re.sub(r"^method-[0-9a-f]+-", "", stem) or str(method.get("method_id") or "")


def select_related_methods(
    project: dict[str, Any], projects: Iterable[dict[str, Any]], methods: Iterable[dict[str, Any]],
    *, limit: int = RELATED_METHOD_LIMIT,
) -> tuple[list[dict[str, Any]], int]:
    """Formal methods worth knowing before working on ``project``.

    Ranked: methods distilled from this project, then from peer projects (same
    category or series, as related_pitfalls), then methods whose title or
    applicable_scenarios share specific keywords with the project name.
    """
    peers = {item.get("project_id") for item in related_projects(project, projects)}
    own_words = _keywords(" ".join([str(project.get("name") or ""), *(project.get("aliases") or [])]))
    ranked: list[tuple[int, str, dict[str, Any]]] = []
    for method in methods:
        title = method_title(method)
        scenarios = str(method.get("applicable_scenarios") or "")
        if method.get("project_id") == project.get("project_id"):
            relation, tier = "本项目", 3
        elif method.get("project_id") in peers:
            relation, tier = "同类项目", 2
        else:
            shared = own_words & _keywords(title + " " + scenarios)
            if not (len(shared) >= 2 or own_words & _keywords(title)):
                continue
            relation, tier = "场景相近", 1
        ranked.append((tier, str(method.get("confirmed_at") or method.get("created_at") or ""), {
            "method_id": method.get("method_id"),
            "title": _clip_line(title, 60),
            "applicable_scenarios": _clip_line(scenarios, RELATED_METHOD_SCENARIO_CHARS),
            "relation": relation,
            "project": method.get("project_name") or "",
        }))
    ranked.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return [entry for _, _, entry in ranked[:limit]], max(0, len(ranked) - limit)


class KnowledgeMixin:
    def related_pitfalls(self, project: dict[str, Any]) -> tuple[list[dict[str, Any]], int]:
        return select_related_pitfalls(project, self.list_projects(), self.list_issues())

    def related_methods(self, project: dict[str, Any]) -> tuple[list[dict[str, Any]], int]:
        return select_related_methods(project, self.list_projects(), self.list_methods(status="正式"))

    def _read_experience_card(self, path: Path) -> dict[str, Any] | None:
        try:
            meta, body = _parse_frontmatter(path)
        except (OSError, UnicodeDecodeError):
            return None
        if meta.get("type") not in {"project-issue", "method-candidate", "reusable-method"}:
            return None
        meta["path"] = str(path)
        meta["hash"] = _file_hash(path)
        meta["body"] = body.strip()
        if meta.get("type") in {"method-candidate", "reusable-method"}:
            for key, heading in {"summary": "核心做法", "steps": "操作步骤", "anti_pattern": "不适用情形"}.items():
                meta[key] = _extract_section(body, heading)
        if meta.get("type") == "project-issue":
            # Expose the reusable lesson so continuation can surface it without reading the body.
            title_match = re.search(r"^#\s+(.+)$", body, re.M)
            meta.setdefault("title", title_match.group(1).strip() if title_match else path.stem)
            meta["problem"] = _extract_section(body, "触发问题")
            meta["reusable_note"] = _extract_section(body, "下次注意")
        return meta

    def list_issues(self, project: str = "", statuses: Iterable[str] | None = None) -> list[dict[str, Any]]:
        if project:
            project_meta = self.get_project(project)
            roots = [self._project_folder(project_meta) / "问题与决策"] if project_meta else []
        else:
            roots = [self._project_folder(meta) / "问题与决策" for meta in self.list_projects()]
        wanted = set(statuses or [])
        cards: list[dict[str, Any]] = []
        seen: set[Path] = set()
        vault_resolved = self.vault_root.resolve()
        backups_resolved = self.backups_dir.resolve()
        for root in roots:
            if not root.exists():
                continue
            root_resolved = root.resolve()
            if not root_resolved.is_relative_to(vault_resolved) or backups_resolved in root_resolved.parents:
                continue
            for path in sorted(root.glob("*.md")):
                if path.is_symlink():
                    continue
                resolved = path.resolve()
                if resolved in seen:
                    continue
                seen.add(resolved)
                card = self._read_experience_card(path)
                if not card or card.get("type") != "project-issue":
                    continue
                if wanted and card.get("status") not in wanted:
                    continue
                cards.append(card)
        return sorted(cards, key=lambda item: (item.get("updated_at", ""), item.get("created_at", "")), reverse=True)

    def record_issue(self, payload: dict[str, Any]) -> dict[str, Any]:
        project_ref = str(payload.get("project_id") or payload.get("project") or "").strip()
        project = self.get_project(project_ref)
        if not project:
            raise UnknownProjectError(f"项目未登记：{project_ref}。请先确认归属。")
        title = str(payload.get("title") or "").strip()
        problem = str(payload.get("problem") or "").strip()
        if not title or not problem:
            raise WorklogError("问题记录必须包含title和problem")
        status = str(payload.get("status") or "待分析")
        if status not in VALID_ISSUE_STATUSES:
            raise WorklogError(f"无效问题状态：{status}")
        self.initialize_project_experience(project["project_id"], str(payload.get("source_root") or ""))
        issue_id = str(payload.get("issue_id") or f"issue-{uuid.uuid4().hex[:12]}")
        issue_dir = self._project_folder(project) / "问题与决策"
        path = issue_dir / f"{issue_id}-{self._safe_name(title, '问题')}.md"
        if path.exists():
            raise WorklogError(f"问题卡已存在：{issue_id}")
        created = _now().isoformat()
        meta = {
            "type": "project-issue", "issue_id": issue_id,
            "project_id": project["project_id"], "project_name": project["name"],
            "stage": str(payload.get("stage") or "未分类"), "status": status,
            "source_node_ids": list(payload.get("source_node_ids") or []),
            "evidence_paths": list(payload.get("evidence_paths") or []),
            "created_at": created, "updated_at": created,
        }
        body = "\n".join([
            f"# {title}", "", "## 触发问题", "", problem, "",
            "## 决策与处理", "", str(payload.get("decision") or "待分析"), "",
            "## 处理结果", "", str(payload.get("result") or "待验证"), "",
            "## 下次注意", "", str(payload.get("reusable_note") or "待补充"), "",
            "## 关联证据", "",
            *( [f"- `{item}`" for item in meta["evidence_paths"]] or ["- 待补充"] ), "",
        ])
        _atomic_write(path, f"---\n{_safe_yaml(meta)}\n---\n\n{body}")
        self.sync_overview(project["project_id"])
        return self._read_experience_card(path) or meta

    def resolve_issue(self, issue_id: str, changes: dict[str, Any]) -> dict[str, Any]:
        issue = next((item for item in self.list_issues() if item.get("issue_id") == issue_id), None)
        if not issue:
            raise WorklogError(f"问题卡不存在：{issue_id}")
        status = str(changes.get("status") or issue.get("status") or "待分析")
        if status not in VALID_ISSUE_STATUSES:
            raise WorklogError(f"无效问题状态：{status}")
        path = Path(issue["path"])
        meta, body = _parse_frontmatter(path)
        title_match = re.search(r"^#\s+(.+)$", body, re.M)
        title = title_match.group(1).strip() if title_match else path.stem
        problem = _extract_section(body, "触发问题")
        decision = str(changes.get("decision") or _extract_section(body, "决策与处理") or "待分析")
        result = str(changes.get("result") or _extract_section(body, "处理结果") or "待验证")
        reusable_note = str(changes.get("reusable_note") or _extract_section(body, "下次注意") or "待补充")
        evidence_paths = list(changes.get("evidence_paths") or meta.get("evidence_paths") or [])
        meta.update({
            "status": status, "updated_at": _now().isoformat(), "evidence_paths": evidence_paths,
            "source_node_ids": list(changes.get("source_node_ids") or meta.get("source_node_ids") or []),
        })
        rewritten = "\n".join([
            f"# {title}", "", "## 触发问题", "", problem, "", "## 决策与处理", "", decision,
            "", "## 处理结果", "", result, "", "## 下次注意", "", reusable_note,
            "", "## 关联证据", "", *( [f"- `{item}`" for item in evidence_paths] or ["- 待补充"] ), "",
        ])
        _atomic_write(path, f"---\n{_safe_yaml(meta)}\n---\n\n{rewritten}")
        self.sync_overview(meta["project_id"])
        return self._read_experience_card(path) or meta

    def list_methods(self, *, status: str = "正式", query: str = "") -> list[dict[str, Any]]:
        cards: list[dict[str, Any]] = []
        for path in self.method_dir.rglob("*.md"):
            card = self._read_experience_card(path)
            if not card or card.get("type") != "reusable-method":
                continue
            if status and card.get("status") != status:
                continue
            text = " ".join([path.stem, card.get("summary", ""), card.get("applicable_scenarios", ""), card.get("body", "")])
            if query and _normalize(query) not in _normalize(text):
                continue
            cards.append(card)
        return sorted(cards, key=lambda item: item.get("confirmed_at", item.get("created_at", "")), reverse=True)

    def propose_method(self, payload: dict[str, Any]) -> dict[str, Any]:
        project_ref = str(payload.get("project_id") or payload.get("project") or "").strip()
        project = self.get_project(project_ref)
        if not project:
            raise UnknownProjectError(f"项目未登记：{project_ref}")
        title = str(payload.get("title") or "").strip()
        summary = str(payload.get("summary") or "").strip()
        if not title or not summary:
            raise WorklogError("方法论候选必须包含title和summary")
        self.initialize_project_experience(project["project_id"])
        candidate_id = str(payload.get("candidate_id") or f"method-{uuid.uuid4().hex[:12]}")
        if any(c.get("candidate_id") == candidate_id for c in self.list_candidates()):
            raise ConflictError("候选ID已存在，不允许覆盖")
        candidate_dir = self._project_folder(project) / "复盘" / "方法论候选"
        candidate_dir.mkdir(parents=True, exist_ok=True)
        path = candidate_dir / f"{candidate_id}-{self._safe_name(title, '方法论候选')}.md"
        created = _now().isoformat()
        meta = {
            "type": "method-candidate", "candidate_id": candidate_id, "status": "候选",
            "project_id": project["project_id"], "project_name": project["name"],
            "source_issue_ids": list(payload.get("source_issue_ids") or []),
            "evidence_paths": list(payload.get("evidence_paths") or []),
            "applicable_scenarios": str(payload.get("applicable_scenarios") or ""),
            "created_at": created, "updated_at": created,
        }
        body = "\n".join([
            f"# {title}", "", "## 核心做法", "", summary, "",
            "## 适用条件", "", meta["applicable_scenarios"] or "待确认", "",
            "## 操作步骤", "", str(payload.get("steps") or "待补充"), "",
            "## 不适用情形", "", str(payload.get("anti_pattern") or "待补充"), "",
            "> 这是候选做法，需经用户确认后才进入正式方法论库。", "",
        ])
        _atomic_write(path, f"---\n{_safe_yaml(meta)}\n---\n\n{body}")
        return self._read_experience_card(path) or meta

    def list_candidates(self, project: str = "") -> list[dict[str, Any]]:
        projects = [self.get_project(project)] if project else self.list_projects()
        if project and not projects[0]:
            raise UnknownProjectError(f"项目未登记：{project}")
        cards, seen = [], set()
        for meta in projects:
            root = self._project_folder(meta) / "复盘" / "方法论候选"
            if not root.resolve().is_relative_to(self.vault_root.resolve()) or self.backups_dir.resolve() in root.resolve().parents:
                continue
            for path in sorted(root.glob("*.md")):
                if path.is_symlink() or path.resolve() in seen:
                    continue
                seen.add(path.resolve())
                card = self._read_experience_card(path)
                if card and card.get("type") == "method-candidate":
                    if card.get("project_id") != meta["project_id"]:
                        raise WorklogError(f"候选项目归属不匹配：{path.name}")
                    cards.append(card)
        return sorted(cards, key=lambda c: c.get("created_at", ""), reverse=True)

    def _method_index_text(self) -> tuple[Path, str]:
        path = self.method_dir / "00-方法论库索引.md"
        text = path.read_text(encoding="utf-8") if path.exists() else "# 方法论库索引\n"
        start, end = "<!-- reusable-method:start -->", "<!-- reusable-method:end -->"
        if text.count(start) != text.count(end) or text.count(start) > 1 or (start in text and text.index(start) > text.index(end)):
            raise WorklogError("方法索引受控区标记异常，请先核对；未覆盖索引")
        return path, text

    def refresh_method_index(self) -> dict[str, Any]:
        with self.mutation_lock():
            path, text = self._method_index_text()
            start, end = "<!-- reusable-method:start -->", "<!-- reusable-method:end -->"
            def cell(value):
                return re.sub(r"\s+", " ", str(value)).replace("|", "&#124;").replace("[", "&#91;").replace("]", "&#93;")[:180]
            methods = self.list_methods()
            lines = [start, "## 正式方法卡（自动维护）", "", "| 方法 | 来源项目 | 适用条件 | 核心做法 |", "|---|---|---|---|"]
            for card in methods:
                title = re.search(r"^#\s+(.+)$", card["body"], re.M)
                title = title.group(1) if title else Path(card["path"]).stem
                link = Path(card["path"]).relative_to(self.vault_root).with_suffix("").as_posix()
                lines.append(f"| [[{link}|{cell(title)}]] | {cell(card.get('project_name', ''))} | {cell(card.get('applicable_scenarios') or _extract_section(card['body'], '适用条件'))} | {cell(_extract_section(card['body'], '核心做法'))} |")
            lines.extend(["", end])
            block = "\n".join(lines)
            updated = re.sub(re.escape(start) + r".*?" + re.escape(end), lambda _: block, text, flags=re.S) if start in text else text.rstrip() + "\n\n" + block + "\n"
            if updated != text:
                _atomic_write(path, updated)
            return {"path": str(path), "count": len(methods), "changed": updated != text}

    def confirm_method(self, candidate_id: str, expected_hash: str = "") -> dict[str, Any]:
        with self.mutation_lock():
            matches = [c for c in self.list_candidates() if c.get("candidate_id") == candidate_id]
            if len(matches) != 1:
                raise WorklogError(f"候选不存在或ID不唯一：{candidate_id}")
            candidate = matches[0]
            existing = [m for m in self.list_methods(status="") if m.get("source_candidate_id") == candidate_id]
            if len(existing) > 1:
                raise WorklogError("同一候选存在多个正式方法，请先核对")
            if existing and candidate.get("status") == "已确认" and candidate.get("method_id") == existing[0].get("method_id"):
                self.refresh_method_index()
                return {**existing[0], "idempotent_replay": True}
            if expected_hash and candidate["hash"] != expected_hash:
                raise ConflictError("候选内容已变化，请重新审阅")
            if candidate.get("status") != "候选":
                raise WorklogError("候选状态与正式方法不一致，请核对")
            self._method_index_text()
            if existing:
                # Resume only a matching first write after interruption.
                method = existing[0]
                if method.get("source_candidate_hash") != candidate["hash"]:
                    raise ConflictError("候选与已有正式方法来源不一致")
            else:
                method_id = f"method-{uuid.uuid4().hex[:12]}"
                title = Path(candidate["path"]).stem.split("-", 2)[-1]
                destination = self.method_dir / f"{method_id}-{self._safe_name(title, '方法论')}.md"
                meta = {k: v for k, v in candidate.items() if k not in {"path", "hash", "body", "candidate_id", "summary", "steps", "anti_pattern"}}
                meta.update(type="reusable-method", method_id=method_id, status="正式", confirmed_at=_now().isoformat(), source_candidate_id=candidate_id, source_candidate_hash=candidate["hash"])
                body = candidate['body'].replace('> 这是候选做法，需经用户确认后才进入正式方法论库。', '')
                _atomic_write(destination, f"---\n{_safe_yaml(meta)}\n---\n\n{body}\n")
                method = self._read_experience_card(destination)
            old_meta, old_body = _parse_frontmatter(Path(candidate["path"]))
            old_meta.update(status="已确认", method_id=method["method_id"], confirmed_at=method["confirmed_at"])
            _atomic_write(Path(candidate["path"]), f"---\n{_safe_yaml(old_meta)}\n---\n\n{old_body.lstrip()}")
            self.refresh_method_index()
            return method

    def revise_method(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self.mutation_lock():
            matches = [m for m in self.list_methods(status="") if m.get("method_id") == payload.get("method_id")]
            if len(matches) != 1:
                raise WorklogError("正式方法不存在或ID不唯一")
            method = matches[0]
            if not payload.get("expected_hash") or payload['expected_hash'] != method['hash']:
                raise ConflictError("方法内容已变化，请重新读取并审阅")
            changes = payload.get("changes")
            allowed = {"summary": "核心做法", "applicable_scenarios": "适用条件", "steps": "操作步骤", "anti_pattern": "不适用情形"}
            if not str(payload.get("reason") or "").strip() or not isinstance(changes, dict) or not changes or set(changes) - allowed.keys():
                raise WorklogError("须提供修订原因及支持的字段：summary/applicable_scenarios/steps/anti_pattern")
            if any(not isinstance(v, str) or not v.strip() for v in changes.values()):
                raise WorklogError("修订内容须为非空字符串")
            path = Path(method['path'])
            meta, body = _parse_frontmatter(path)
            for key, value in changes.items():
                heading = allowed[key]
                pattern = r"(?m)^## " + re.escape(heading) + r"\s*\n.*?(?=^## |\Z)"
                if len(re.findall(pattern, body, flags=re.S)) != 1:
                    raise ConflictError(f"方法章节不唯一或缺失：{heading}")
                body = re.sub(pattern, lambda _: f"## {heading}\n\n{value.strip()}\n\n", body, flags=re.S)
                if key == 'applicable_scenarios':
                    meta[key] = value.strip()
            self._method_index_text()
            backup_dir = self.backups_dir / ("method-revision-" + uuid.uuid4().hex)
            backup_dir.mkdir(parents=True)
            backup = backup_dir / path.name
            shutil.copy2(path, backup)
            _atomic_write(backup_dir / 'revision.json', json.dumps({"method_id": method['method_id'], "source": str(path), "expected_hash": method['hash'], "reason": payload['reason'], "changes": changes}, ensure_ascii=False, indent=2))
            meta.update(revision=int(meta.get('revision', 0)) + 1, previous_hash=method['hash'], updated_at=_now().isoformat(), revision_reason=payload['reason'], revision_backup=str(backup))
            _atomic_write(path, f"---\n{_safe_yaml(meta)}\n---\n\n{body.lstrip()}")
            self.refresh_method_index()
            return {**self._read_experience_card(path), "backup": str(backup)}
