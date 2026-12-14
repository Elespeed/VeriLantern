"""面向 Agent 的按需结构化上下文构建器：确定性提取、严格预算裁剪、传递失效缓存与全面脱敏。"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
from pathlib import Path, PurePosixPath

from . import scheduler, state_aggregator as agg, storage


SENSITIVE_ENV_NAMES = (
    "OPENAI_API_KEY",
    "CODEX_API_KEY",
    "AZURE_OPENAI_API_KEY",
    "OPENAI_ACCESS_TOKEN",
    "ANTHROPIC_API_KEY",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_SESSION_TOKEN",
    "GITHUB_TOKEN",
    "GH_TOKEN",
    "GITLAB_TOKEN",
    "NPM_TOKEN",
)

_SENSITIVE_FILENAME_RE = re.compile(
    r"(?i)(^\.env(\..+)?$|\.(pem|key|p12|pfx|jks)$|(?:^|[._-])(secret|secrets|credential|credentials|token|password|passwd)(?:$|[._-]))"
)

_SECRET_PATTERNS = (
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bAIza[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._~+/=-]{12,}"),
    re.compile(r"(?i)((?:api[_-]?key|access[_-]?token|auth[_-]?token|secret[_-]?key|password|passwd|private[_-]?token|token)\s*[:=]\s*['\"]?)([^\s'\",;}{]{6,})"),
)


def is_sensitive_filename(path_str: str) -> bool:
    parts = PurePosixPath(path_str.replace("\\", "/")).parts
    return any(_SENSITIVE_FILENAME_RE.search(part) for part in parts)


def redact_sensitive(text: str) -> str:
    """移除环境变量凭据、常见密钥令牌及私钥段，防止敏感信息传递给 Agent。"""
    if not isinstance(text, str) or not text:
        return text
    result = text
    for env_name in SENSITIVE_ENV_NAMES:
        val = os.environ.get(env_name)
        if val and len(val) >= 6:
            result = result.replace(val, "[REDACTED]")
    result = _SECRET_PATTERNS[0].sub("[REDACTED_PRIVATE_KEY]", result)
    for pattern in _SECRET_PATTERNS[1:6]:
        result = pattern.sub("[REDACTED]", result)
    result = _SECRET_PATTERNS[6].sub(r"\1[REDACTED]", result)
    result = _SECRET_PATTERNS[7].sub(r"\1[REDACTED]", result)
    return result


_SENSITIVE_KEY_RE = re.compile(
    r"(?i)(?:^|[._-])(password|passwd|secret|api[_-]?key|access[_-]?token|auth[_-]?token|private[_-]?key|private[_-]?token|token|credential|credentials)(?:$|[._-])"
)


def _redact_obj(value):
    """递归脱敏字符串、列表以及字典的键和值；对敏感字段名对应的整项值直接脱敏。"""
    if isinstance(value, str):
        return redact_sensitive(value)
    if isinstance(value, list):
        return [_redact_obj(item) for item in value]
    if isinstance(value, dict):
        redacted = {}
        for k, v in value.items():
            rk = redact_sensitive(k) if isinstance(k, str) else k
            if isinstance(k, str) and _SENSITIVE_KEY_RE.search(k):
                redacted[rk] = "[REDACTED]"
            else:
                redacted[rk] = _redact_obj(v)
        return redacted
    return value


def _sha_json(data) -> str:
    raw = json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _git_baseline(repo: Path) -> dict:
    """确定性采集当前 Git 基线与版本信息（只读，不修改仓库）。"""
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env.update(GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0")

    def run(*args: str) -> str | None:
        try:
            proc = subprocess.run(
                ["git", "-C", str(repo), *args],
                text=True, encoding="utf-8", errors="replace",
                capture_output=True, timeout=10, env=env,
            )
            return proc.stdout.strip() if proc.returncode == 0 else None
        except (OSError, subprocess.TimeoutExpired):
            return None

    head = run("rev-parse", "HEAD")
    branch = run("symbolic-ref", "--short", "HEAD") or "DETACHED"
    porcelain = run("status", "--porcelain=v1") or ""
    dirty_count = len([line for line in porcelain.splitlines() if line.strip()])
    return {
        "head_commit": head,
        "branch": branch,
        "dirty_files_count": dirty_count,
        "clean": dirty_count == 0,
    }


def _classify_evidence(path_str: str) -> str:
    lower = path_str.lower()
    if lower.endswith((".vcd", ".fst", ".wlf", ".fsdb")):
        return "waveform"
    if lower.endswith(".log") or "log" in lower:
        return "log"
    if lower.endswith(".xml") or "junit" in lower or "pytest" in lower:
        return "test"
    if "sim" in lower or "verilator" in lower or "matrix" in lower:
        return "simulation"
    if lower.endswith("report.md") or "review" in lower:
        return "report"
    return "evidence"


def _collect_evidence_index(managed_root: Path, task_rel: str,
                            state_doc: dict, runtime_task: Path | None) -> list[dict]:
    items: list[dict] = []
    seen: set[str] = set()

    for rel in state_doc.get("evidence", []) if isinstance(state_doc.get("evidence"), list) else []:
        if not isinstance(rel, str) or is_sensitive_filename(rel) or rel in seen:
            continue
        seen.add(rel)
        exists = False
        size = None
        try:
            base_parts = list(PurePosixPath(task_rel).parts)
            escaped = False
            for seg in PurePosixPath(rel).parts:
                if seg in ("", "."):
                    continue
                if seg == "..":
                    if not base_parts:
                        escaped = True
                        break
                    base_parts.pop()
                else:
                    base_parts.append(seg)
            if not escaped and base_parts:
                target = storage.safe_path(managed_root, "/".join(base_parts))
                if target.is_file():
                    exists = True
                    size = target.stat().st_size
        except ValueError:
            pass
        items.append({
            "path": redact_sensitive(rel),
            "scope": "managed",
            "kind": _classify_evidence(rel),
            "exists": exists,
            "bytes": size,
        })

    try:
        ev_dir = storage.safe_path(managed_root, f"{task_rel}/evidence")
        if ev_dir.is_dir():
            for child in sorted(ev_dir.iterdir(), key=lambda p: p.name):
                rel = f"evidence/{child.name}"
                if rel in seen or is_sensitive_filename(rel):
                    continue
                try:
                    checked = storage.safe_path(managed_root, f"{task_rel}/{rel}")
                    if checked.is_file():
                        seen.add(rel)
                        items.append({
                            "path": redact_sensitive(rel),
                            "scope": "managed",
                            "kind": _classify_evidence(rel),
                            "exists": True,
                            "bytes": checked.stat().st_size,
                        })
                except ValueError:
                    continue
    except ValueError:
        pass

    if runtime_task is not None and runtime_task.is_dir():
        for name in ("software/latest.json", "matrix/latest.json", "delivery/latest.json", "resources.json"):
            try:
                p = storage.safe_path(runtime_task, name)
                if p.is_file():
                    items.append({
                        "path": name,
                        "scope": "runtime",
                        "kind": _classify_evidence(name),
                        "exists": True,
                        "bytes": p.stat().st_size,
                    })
            except ValueError:
                continue
    return items


def _load_accepted_facts(managed_root: Path, project_rel: str, limit: int = 20) -> tuple[list[dict], str | None]:
    """按需读取项目已验收事实记忆（jsonl），返回脱敏列表与文件 SHA-256。"""
    facts: list[dict] = []
    try:
        path = storage.safe_path(managed_root, f"{project_rel}/memory/accepted-facts.jsonl")
    except ValueError:
        return facts, None
    if not path.is_file():
        return facts, None
    raw = path.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    for line in raw.decode("utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
            if isinstance(obj, dict):
                facts.append(_redact_obj(obj))
        except ValueError:
            continue
        if len(facts) >= limit:
            break
    return facts, digest


def _collect_semantic_summaries(managed_root: Path, task_rel: str,
                                current_task_fp: str,
                                transitive_upstream_fps: dict[str, str]) -> tuple[list[dict], list[dict]]:
    """加载 Agent 生成的语义摘要，严格按传递上游指纹与当前任务指纹校验，过期摘要绝不沿用。"""
    valid: list[dict] = []
    invalidated: list[dict] = []
    try:
        path = storage.safe_path(managed_root, f"{task_rel}/semantic_summaries.json")
    except ValueError:
        return valid, invalidated
    if not path.is_file():
        return valid, invalidated
    try:
        doc = storage.read_doc(path)
    except ValueError:
        return valid, [{"id": "file", "reason": "corrupted_semantic_summaries"}]

    entries = doc.get("summaries", [])
    if not isinstance(entries, list):
        return valid, [{"id": "schema", "reason": "invalid_summaries_list"}]

    for entry in entries:
        if not isinstance(entry, dict):
            continue
        sid = redact_sensitive(str(entry.get("id", "unknown")))
        src = entry.get("source")
        version_fp = entry.get("source_fingerprint")
        rec_upstreams = entry.get("upstream_fingerprints")
        text = entry.get("summary")
        if not isinstance(src, str) or not src.strip() or not isinstance(text, str) or not text.strip():
            invalidated.append({"id": sid, "reason": "missing_source_or_summary"})
            continue
        safe_src = redact_sensitive(src)
        if not isinstance(version_fp, str) or version_fp != current_task_fp:
            invalidated.append({"id": sid, "source": safe_src, "reason": "source_fingerprint_changed"})
            continue
        if isinstance(rec_upstreams, dict):
            drifted = [
                dep for dep, fp in transitive_upstream_fps.items()
                if rec_upstreams.get(dep) != fp
            ]
            if drifted:
                invalidated.append({"id": sid, "source": safe_src, "reason": f"upstream_changed:{','.join(sorted(drifted))}"})
                continue
        elif transitive_upstream_fps:
            invalidated.append({"id": sid, "source": safe_src, "reason": "missing_upstream_fingerprints"})
            continue
        valid.append({
            "id": sid,
            "source": safe_src,
            "source_fingerprint": version_fp,
            "created_by": redact_sensitive(str(entry.get("created_by", "agent"))),
            "summary": redact_sensitive(text),
        })
    return valid, invalidated


def save_semantic_summary(repo, project_id: str, task_id: str, *, summary_id: str,
                          source: str, summary: str, created_by: str = "agent",
                          workspace=None) -> dict:
    """以当前确定性指纹和传递上游指纹登记语义摘要，确保 A->B->C 中 A 变更即可令 C 摘要失效。"""
    repo_path = Path(repo).expanduser().resolve(strict=True)
    ws = Path(workspace).expanduser().resolve() if workspace else None
    managed = storage.managed_root(repo_path)
    project_dir = storage.managed_project_dir(repo_path, project_id)
    project_rel = project_dir.resolve(strict=True).relative_to(managed.resolve(strict=True)).as_posix()
    task_rel = f"{project_rel}/tasks/{storage._id(task_id)}"
    task_fp = scheduler._task_version_fingerprint(managed, task_rel, repo_root=repo_path, workspace=ws)
    upstream_fps = scheduler.capture_upstream_fingerprints(repo_path, project_id, task_id, transitive=True, workspace=ws)
    target = storage.safe_path(managed, f"{task_rel}/semantic_summaries.json")
    lock = storage.safe_path(managed, f"{task_rel}/.vl-task.lock")
    with storage.file_lock_retry(lock):
        doc = storage.read_doc(target) if target.is_file() else {"schema_version": 1, "summaries": []}
        summaries = [s for s in doc.get("summaries", []) if isinstance(s, dict) and s.get("id") != summary_id]
        entry = {
            "id": redact_sensitive(summary_id),
            "source": redact_sensitive(source),
            "source_fingerprint": task_fp,
            "upstream_fingerprints": upstream_fps,
            "created_by": redact_sensitive(created_by),
            "summary": redact_sensitive(summary),
        }
        summaries.append(entry)
        storage.write_doc(target, {"schema_version": 1, "summaries": summaries})
        return entry


def _json_len(obj: dict) -> int:
    return len(json.dumps(obj, ensure_ascii=False, separators=(",", ":")))


_MANDATORY_SECTIONS = (
    "schema_version", "cache_key", "cache_hit", "model_policy_source", "project.id",
    "task.id", "task.status", "task.exit_criteria", "task.required_gates",
    "current_execution.node_id", "current_execution.role", "files.protected_files",
    "allowed_actions", "forbidden_actions", "budget",
)


class ContextBudgetError(ValueError):
    """字符预算不足以容纳必须保留的上下文约束。"""

    def __init__(self, required_chars: int, max_chars: int) -> None:
        self.required_chars: int = required_chars
        self.max_chars: int = max_chars
        self.mandatory_sections: tuple[str, ...] = _MANDATORY_SECTIONS
        super().__init__(
            f"上下文预算不足：至少需要 {required_chars} 字符（min_safe_chars），"
            f"当前上限为 {max_chars} 字符（max_chars）。拒绝丢弃强制约束 "
            "（forbidden_actions / protected_files / allowed_actions / exit_criteria / required_gates）"
        )


def _measure_budget(bundle: dict, *, minimum: bool = False) -> int:
    budget = bundle["budget"]
    size = _json_len(bundle)
    # 字符计数也占用空间，跨位数时继续计算直至稳定。
    while budget["used_chars"] != size or (minimum and budget["min_safe_chars"] != size):
        budget["used_chars"] = size
        if minimum:
            budget["min_safe_chars"] = size
        size = _json_len(bundle)
    return size


def _apply_budget(bundle: dict, max_chars: int) -> dict:
    """按固定顺序裁剪背景信息，完整保留必须传递给 Agent 的约束。"""
    trims = []

    def add_trim(section: str, replacement, *, path: str | None = None) -> None:
        trims.append((section, (path or section).split("."), replacement))

    for section in ("semantic_summaries", "accepted_facts", "invalidated_summaries"):
        if bundle[section]:
            add_trim(section, [])
    if len(bundle["evidence_index"]) > 3:
        add_trim("evidence_index", bundle["evidence_index"][:3])
    if bundle["evidence_index"]:
        add_trim("evidence_index", [])
    if any("evidence" in item for item in bundle["upstream_results"]):
        add_trim(
            "upstream_results.evidence",
            [{key: value for key, value in item.items() if key != "evidence"}
             for item in bundle["upstream_results"]],
            path="upstream_results",
        )
    if bundle["upstream_results"]:
        add_trim("upstream_results", [])
    if bundle["files"]["design_files"]:
        add_trim("files.design_files", [])
    for section in (
        "task.objectives", "remaining_objectives", "project.scope", "project.title",
        "task.title", "current_execution.node", "current_execution.ready_nodes",
        "current_execution.completed_nodes", "current_execution.stale_nodes",
        "checkpoint", "git_baseline", "upstream_stale_reasons", "task.fingerprint",
    ):
        add_trim(section, None)

    def apply_trim(target: dict, section: str, path: list[str], replacement) -> None:
        parent = target[path[0]] if len(path) == 2 else target
        if replacement is None:
            del parent[path[-1]]
        else:
            parent[path[-1]] = replacement
        truncated = target["budget"]["truncated_sections"]
        if section not in truncated:
            truncated.append(section)

    bundle["budget"] = {
        "max_chars": max_chars, "used_chars": 0, "truncated_sections": [],
        "mandatory_preserved": True, "min_safe_chars": 0,
    }
    prompt = bundle["task"]["prompt"]
    # 裁剪只替换字段，复制会被改写的字典即可计算最小安全包。
    minimum = {**bundle, **{key: dict(bundle[key]) for key in (
        "project", "task", "current_execution", "files", "budget",
    )}}
    minimum["budget"]["truncated_sections"] = []
    for trim in trims:
        apply_trim(minimum, *trim)
    if prompt:
        apply_trim(minimum, "task.prompt", ["task", "prompt"], "")
    min_safe_chars = _measure_budget(minimum, minimum=True)

    bundle["budget"]["min_safe_chars"] = min_safe_chars
    if _measure_budget(bundle) <= max_chars:
        return bundle
    for trim in trims:
        apply_trim(bundle, *trim)
        if _measure_budget(bundle) <= max_chars:
            return bundle

    if min_safe_chars > max_chars:
        raise ContextBudgetError(min_safe_chars, max_chars)
    # 按实际 JSON 长度查找可保留的最长前缀，计入转义字符及截断标记。
    bundle = minimum
    marker = "...[TRUNCATED_FOR_BUDGET]"
    low, high = 1, len(prompt) - 1
    best = ""
    while low <= high:
        keep = (low + high) // 2
        candidate = prompt[:keep] + marker
        bundle["task"]["prompt"] = candidate
        if _measure_budget(bundle) <= max_chars:
            best = candidate
            low = keep + 1
        else:
            high = keep - 1
    bundle["task"]["prompt"] = best
    _measure_budget(bundle)
    return bundle


def _cache_and_lock(repo: Path, project_id: str, task_id: str, *, create: bool = True) -> tuple[Path, Path]:
    """上下文缓存与锁统一存放于仓库 `.verilantern/local/context-cache/<project>/` 并经由 safe_path 校验。"""
    pid = storage._id(project_id)
    tid = storage._id(task_id)
    cpath = storage.safe_path(repo, f".verilantern/local/context-cache/{pid}/{tid}.json")
    lpath = storage.safe_path(repo, f".verilantern/local/context-cache/{pid}/.vl-context-cache.lock")
    if create:
        cpath.parent.mkdir(parents=True, exist_ok=True)
    return cpath, lpath


def build_context(repo, project_id: str, task_id: str, *,
                  workspace=None,
                  node_id: str | None = None,
                  role: str | None = None,
                  max_chars: int = 16000,
                  authorized_write: bool = False,
                  use_cache: bool = True,
                  include_git: bool = True) -> dict:
    """按需为单个任务构建全面脱敏、可缓存且带传递上游失效校验的结构化上下文包。"""
    if type(max_chars) is not int or max_chars < 512:
        raise ValueError("max_chars 必须是 >= 512 的整数")
    repo_path = Path(repo).expanduser().resolve(strict=True)
    managed = storage.managed_root(repo_path)
    ws = Path(workspace).expanduser().resolve() if workspace else None
    project_dir = storage.managed_project_dir(repo_path, project_id)
    project_rel = project_dir.resolve(strict=True).relative_to(managed.resolve(strict=True)).as_posix()
    task_rel = f"{project_rel}/tasks/{storage._id(task_id)}"
    task_dir = storage.safe_path(managed, task_rel)
    if not task_dir.is_dir():
        raise ValueError(f"托管任务不存在: {project_id}/{task_id}")

    # 1. 仅按需读取当前任务、其传递上游集合、项目定义与绑定信息（绝不扫描无关同级任务）
    task_doc = storage.read_doc(storage.safe_path(managed, f"{task_rel}/task.yaml"))
    state_path = storage.safe_path(managed, f"{task_rel}/state.json")
    state_raw = state_path.read_bytes()
    state_doc = storage.parse_doc_bytes(state_raw, ".json", str(state_path))
    state_sha = hashlib.sha256(state_raw).hexdigest()

    prompt_rel_name = task_doc.get("prompt", "prompt.md")
    if not isinstance(prompt_rel_name, str) or is_sensitive_filename(prompt_rel_name):
        raise ValueError(f"任务 prompt 路径指向敏感文件，已拒绝读取: {prompt_rel_name!r}")
    prompt_path = storage.safe_path(managed, f"{task_rel}/{prompt_rel_name}")

    task_fp = scheduler._task_version_fingerprint(managed, task_rel, repo_root=repo_path, workspace=ws)
    transitive_upstream_fps = scheduler.capture_upstream_fingerprints(
        repo_path, project_id, task_id, transitive=True, workspace=ws,
    )
    direct_dep_ids = [
        item if isinstance(item, str) else item.get("task")
        for item in (task_doc.get("depends_on", []) if isinstance(task_doc.get("depends_on"), list) else [])
        if isinstance(item, str) or (isinstance(item, dict) and isinstance(item.get("task"), str))
    ]
    git_info = _git_baseline(repo_path) if include_git else {"head_commit": None, "branch": None, "dirty_files_count": None, "clean": None}
    project_doc = storage.read_doc(storage.safe_path(managed, f"{project_rel}/project.yaml"))

    binding_path = storage.safe_path(managed, f"{task_rel}/binding.json")
    binding_sha = hashlib.sha256(binding_path.read_bytes()).hexdigest() if binding_path.is_file() else None
    summary_file = storage.safe_path(managed, f"{task_rel}/semantic_summaries.json")
    summary_sha = hashlib.sha256(summary_file.read_bytes()).hexdigest() if summary_file.is_file() else None

    # 运行时信息与已验收事实摘要（纳入缓存键，确保任一变化即刻失效）
    runtime_task_dir: Path | None = None
    checkpoint_info: dict = {
        "managed_status": state_doc.get("status"),
        "managed_revision": state_doc.get("revision"),
        "failure_reason": redact_sensitive(str(state_doc.get("reason"))) if state_doc.get("reason") else None,
        "runtime_status": None,
        "runtime_reason": None,
        "runtime_checkpoint": None,
    }
    design_files: list[str] = []
    protected_files: list[str] = []
    if ws is not None and binding_path.is_file():
        try:
            binding = storage.read_doc(binding_path)
            marker = storage.safe_path(ws, ".vl-workspace-id")
            if marker.is_file() and marker.read_text(encoding="utf-8").strip() == binding.get("workspace_identity"):
                rp, rt = binding["runtime"]["project_id"], binding["runtime"]["task_id"]
                runtime_task_dir = storage.task_path(ws, rp, rt)
                rproj = storage.load_project(ws, rp, validate_target=False)
                py_cfg = storage.safe_path(ws, f"config/python/{rp}/{rt}.json")
                if rproj.get("domain") == "python" and py_cfg.is_file():
                    cfg = storage.read_doc(py_cfg)
                    if isinstance(cfg.get("implementation"), str) and not is_sensitive_filename(cfg["implementation"]):
                        design_files.append(cfg["implementation"])
                    for tpath in cfg.get("tests", []):
                        if isinstance(tpath, str) and tpath.strip():
                            protected_files.append(tpath)
                from .task_status import runtime_task_status
                rstat = runtime_task_status(runtime_task_dir)
                checkpoint_info["runtime_status"] = rstat.get("status")
                if rstat.get("execution", {}).get("reason"):
                    checkpoint_info["runtime_reason"] = redact_sensitive(str(rstat["execution"]["reason"]))
                sw_latest = storage.safe_path(runtime_task_dir, "software/latest.json")
                if sw_latest.is_file():
                    sw = storage.read_doc(sw_latest)
                    cp_val = sw.get("checkpoint")
                    checkpoint_info["runtime_checkpoint"] = redact_sensitive(str(cp_val)) if cp_val else None
        except (ValueError, KeyError, OSError):
            pass

    # 先提取必须保留的强制约束清单（受保护文件路径绝不因敏感词过滤而静默丢弃），并用于校验缓存完整性
    plan_doc = None
    plan_path = storage.safe_path(managed, f"{task_rel}/plan.yaml")
    if plan_path.is_file():
        plan_doc = storage.read_doc(plan_path)

    for item in task_doc.get("protected_files", []) if isinstance(task_doc.get("protected_files"), list) else []:
        if isinstance(item, str) and item.strip() and item not in protected_files:
            protected_files.append(item)

    required_gates: list[str] = []
    plan_nodes = plan_doc.get("nodes", []) if plan_doc else []
    if isinstance(plan_nodes, list):
        for item in plan_nodes:
            if not isinstance(item, dict) or not isinstance(item.get("id"), str):
                continue
            gate = item.get("gate")
            if gate:
                required_gates.append(f"{item['id']} ({gate})" if isinstance(gate, str) else item["id"])

    allowed_actions = [
        "read_task_inputs",
        "inspect_evidence",
        "propose_plan_or_patch",
    ]
    if authorized_write:
        allowed_actions.append("edit_authorized_design_files")
    forbidden_actions = [
        "modify_protected_files",
        "bypass_independent_review_or_gates",
        "unauthorized_git_push_or_destructive_delete",
    ]
    exit_criteria = list(task_doc.get("exit_criteria", [])) if isinstance(task_doc.get("exit_criteria"), list) else []

    evidence_index = _collect_evidence_index(managed, task_rel, state_doc, runtime_task_dir)
    accepted_facts, facts_sha = _load_accepted_facts(managed, project_rel)

    cache_key = _sha_json({
        "context_budget_version": 3,
        "project_id": project_id,
        "task_id": task_id,
        "task_fp": task_fp,
        "state_sha": state_sha,
        "transitive_upstream_fps": transitive_upstream_fps,
        "project_scope": project_doc.get("scope"),
        "binding_sha": binding_sha,
        "protected_files": protected_files,
        "required_gates": required_gates,
        "exit_criteria": exit_criteria,
        "checkpoint": checkpoint_info,
        "evidence_index": evidence_index,
        "facts_sha": facts_sha,
        "node_id": node_id,
        "role": role,
        "max_chars": max_chars,
        "authorized_write": authorized_write,
        "git_head": git_info.get("head_commit"),
        "summary_sha": summary_sha,
    })

    def _mandatory_intact(doc: dict) -> bool:
        try:
            return (
                doc.get("model_policy_source") == "AGENTS.md"
                and doc.get("allowed_actions") == allowed_actions
                and doc.get("forbidden_actions") == forbidden_actions
                and doc.get("files", {}).get("protected_files") == protected_files
                and doc.get("task", {}).get("exit_criteria") == exit_criteria
                and doc.get("task", {}).get("required_gates") == required_gates
                and doc.get("budget", {}).get("mandatory_preserved") is True
            )
        except (AttributeError, TypeError):
            return False

    cpath, lpath = _cache_and_lock(repo_path, project_id, task_id, create=use_cache)
    if use_cache and cpath.is_file():
        try:
            cached = storage.read_doc(cpath)
            if (cached.get("cache_key") == cache_key
                    and cached.get("schema_version") == 1
                    and _mandatory_intact(cached)):
                cached["cache_hit"] = True
                if _measure_budget(cached) <= max_chars:
                    return cached
        except (KeyError, ValueError, TypeError):
            pass

    prompt_text = redact_sensitive(prompt_path.read_text(encoding="utf-8", errors="replace")) if prompt_path.is_file() else ""

    node_sched = scheduler.schedule_task_nodes(plan_doc, state_doc) if plan_doc else {
        "valid": True, "ready": [], "blocked": {}, "running": [], "completed": [], "stale": [], "order": [],
    }
    selected_node_id = node_id
    if selected_node_id is None:
        if node_sched.get("running"):
            selected_node_id = node_sched["running"][0]
        elif node_sched.get("ready"):
            selected_node_id = node_sched["ready"][0]
        elif node_sched.get("stale"):
            selected_node_id = node_sched["stale"][0]

    selected_node = None
    if isinstance(plan_nodes, list):
        for item in plan_nodes:
            if isinstance(item, dict) and item.get("id") == selected_node_id:
                selected_node = dict(item)
                break
    effective_role = role or (selected_node.get("role") if selected_node else None) or "implementation"

    for item in task_doc.get("design_files", []) if isinstance(task_doc.get("design_files"), list) else []:
        if isinstance(item, str) and not is_sensitive_filename(item) and item not in design_files:
            design_files.append(item)
    spec_dir = storage.safe_path(managed, f"{task_rel}/spec")
    if spec_dir.is_dir():
        for spec_file in sorted(spec_dir.rglob("*")):
            rel_spec = f"spec/{spec_file.relative_to(spec_dir).as_posix()}"
            if spec_file.is_file() and not is_sensitive_filename(rel_spec) and rel_spec not in design_files:
                design_files.append(rel_spec)

    # 仅按需检查直接与传递上游任务，不扫描整个项目
    upstream_results: list[dict] = []
    upstream_stale_reasons: list[str] = []
    recorded_upstreams = state_doc.get("upstream_fingerprints")
    for dep_id in sorted(direct_dep_ids):
        dep_rel = f"{project_rel}/tasks/{dep_id}"
        dep_info = agg._inspect_task(managed, project_id, dep_rel, workspace=ws)
        upstream_results.append({
            "task_id": dep_id,
            "status": dep_info["status"],
            "acceptance": dep_info["acceptance"],
            "integration": dep_info["integration"],
            "fingerprint": transitive_upstream_fps.get(dep_id),
            "evidence": [redact_sensitive(e) for e in dep_info["evidence"] if not is_sensitive_filename(e)],
        })
    if isinstance(recorded_upstreams, dict):
        for anc_id, cur_fp in sorted(transitive_upstream_fps.items()):
            if anc_id in recorded_upstreams and recorded_upstreams[anc_id] != cur_fp:
                upstream_stale_reasons.append(f"上游任务 {anc_id} 版本指纹已变化，需重新验证下游证据")

    valid_summaries, invalidated_summaries = _collect_semantic_summaries(
        managed, task_rel, task_fp, transitive_upstream_fps,
    )

    bundle = {
        "schema_version": 1,
        "model_policy_source": "AGENTS.md",
        "cache_key": cache_key,
        "cache_hit": False,
        "project": {
            "id": project_id,
            "title": project_doc.get("title", project_id),
            "scope": str(project_doc.get("scope", "")),
        },
        "task": {
            "id": task_id,
            "title": task_doc.get("title", task_id),
            "status": state_doc.get("status"),
            "objectives": task_doc.get("objectives", []),
            "exit_criteria": exit_criteria,
            "required_gates": required_gates,
            "prompt": prompt_text,
            "fingerprint": task_fp,
        },
        "current_execution": {
            "node_id": selected_node_id,
            "node": selected_node,
            "role": effective_role,
            "ready_nodes": node_sched.get("ready", []),
            "completed_nodes": node_sched.get("completed", []),
            "stale_nodes": node_sched.get("stale", []),
        },
        "files": {
            "design_files": design_files,
            "protected_files": protected_files,
        },
        "upstream_results": upstream_results,
        "upstream_stale_reasons": upstream_stale_reasons,
        "accepted_facts": accepted_facts,
        "checkpoint": checkpoint_info,
        "evidence_index": evidence_index,
        "git_baseline": git_info,
        "remaining_objectives": state_doc.get("remaining", []),
        "allowed_actions": allowed_actions,
        "forbidden_actions": forbidden_actions,
        "semantic_summaries": valid_summaries,
        "invalidated_summaries": invalidated_summaries,
    }

    # 统一脱敏背景字段，但强制约束（protected_files / allowed_actions / forbidden_actions / exit_criteria / required_gates）保持原样不改写
    bundle = _redact_obj(bundle)
    bundle["allowed_actions"] = list(allowed_actions)
    bundle["forbidden_actions"] = list(forbidden_actions)
    bundle["files"]["protected_files"] = list(protected_files)
    bundle["task"]["exit_criteria"] = list(exit_criteria)
    bundle["task"]["required_gates"] = list(required_gates)
    bundle = _apply_budget(bundle, max_chars)

    if use_cache:
        with storage.file_lock_retry(lpath):
            storage.write_doc(cpath, bundle)
    return bundle


def render_compact_text(bundle: dict) -> str:
    """将结构化上下文包渲染为适合 Agent 低 Token 阅读的紧凑纯文本格式。"""
    p = bundle["project"]
    t = bundle["task"]
    ce = bundle["current_execution"]
    cp = bundle.get("checkpoint", {})
    git_b = bundle.get("git_baseline", {})
    lines = [
        f"# Context: {p['id']}/{t['id']} ({t.get('title', t['id'])})",
        f"Status: {t['status']} | Role: {ce['role']} | Node: {ce['node_id'] or 'none'}",
        f"Model and delegation policy: {bundle.get('model_policy_source', 'AGENTS.md')}",
    ]
    if git_b:
        lines.append(f"Git: branch={git_b.get('branch')} head={git_b.get('head_commit') or 'unknown'} clean={git_b.get('clean')}")
    if p.get("scope"):
        lines.append(f"Scope: {p['scope']}")
    if t.get("objectives"):
        lines.append("Objectives: " + "; ".join(t["objectives"]))
    if t.get("exit_criteria"):
        lines.append("Exit Criteria: " + "; ".join(t["exit_criteria"]))
    if t.get("required_gates"):
        lines.append("Required Gates: " + "; ".join(t["required_gates"]))
    if ce.get("node"):
        node = ce["node"]
        detail = node.get("objective") or node.get("gate") or ""
        lines.append(f"Current Node Detail: {node.get('id')} — {detail}")
    if bundle.get("files", {}).get("design_files"):
        lines.append("Design Files: " + ", ".join(bundle["files"]["design_files"]))
    if bundle.get("files", {}).get("protected_files"):
        lines.append("Protected Files (DO NOT MODIFY): " + ", ".join(bundle["files"]["protected_files"]))
    if bundle.get("upstream_results"):
        lines.append("Upstream Results:")
        for up in bundle["upstream_results"]:
            fp = up.get("fingerprint") or ""
            lines.append(
                f"  - {up['task_id']}: status={up['status']} acceptance={up['acceptance'].get('verdict')} "
                f"integration={up['integration'].get('status')} fp={fp[:12]}"
            )
    if bundle.get("upstream_stale_reasons"):
        lines.append("Upstream Staleness Alerts: " + "; ".join(bundle["upstream_stale_reasons"]))
    if cp.get("failure_reason") or cp.get("runtime_reason"):
        lines.append(f"Last Failure: managed={cp.get('failure_reason')} runtime={cp.get('runtime_reason')}")
    if bundle.get("remaining_objectives"):
        lines.append("Remaining: " + "; ".join(bundle["remaining_objectives"]))
    if bundle.get("evidence_index"):
        lines.append("Evidence Index: " + ", ".join(f"{e['path']}({e['kind']})" for e in bundle["evidence_index"]))
    if bundle.get("semantic_summaries"):
        lines.append("Verified Semantic Summaries:")
        for s in bundle["semantic_summaries"]:
            lines.append(f"  - [{s['id']} @ {s['source']}]: {s['summary']}")
    if bundle.get("invalidated_summaries"):
        lines.append("Invalidated Summaries (ignored): " + ", ".join(
            f"{s['id']}({s['reason']})" for s in bundle["invalidated_summaries"]
        ))
    lines.append("Allowed Actions: " + ", ".join(bundle.get("allowed_actions", [])))
    lines.append("Forbidden Actions: " + ", ".join(bundle.get("forbidden_actions", [])))
    if t.get("prompt"):
        lines.append(f"Prompt:\n{t['prompt'].strip()}")
    return "\n".join(lines) + "\n"
