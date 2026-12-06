"""复现真实仿真错误，在隔离工作树验证受授权的 RTL 修复。"""

import json
from pathlib import Path
from time import monotonic

from ...agents.codex import run_prompt
from ...agents.router import resolve_profile
from ...core.git_manager import commit_candidate, create_integration, create_role_worktree, integrate_candidates, revision
from ...core.storage import read_doc, repo_lock, safe_path, task_lock, write_doc, write_text
from .verilator import evaluate_locked


def _suggest(role, data, archive, *, timeout, trusted_local, executable):
    if role == "debug":
        fields = {"hypothesis": {"type": "string"}, "evidence": {"type": "string"}}
        task = "从实际仿真证据提出原因假设和复验依据。"
    else:
        fields = {"source": {"type": "string"}}
        task = "只修改明确授权的 RTL 文件，返回该文件的完整内容，不允许改测试。"
    schema = {"type": "object", "additionalProperties": False, "required": list(fields), "properties": fields}
    return run_prompt(task + "\n\n" + json.dumps(data, ensure_ascii=False), schema, archive,
                      timeout=timeout, profile=resolve_profile(None, role), executable=executable,
                      trusted_local=trusted_local)


def _failure_input(task, observed):
    result = read_doc(safe_path(task, observed["simulator_result"]))
    return {
        "run": observed["manifest"], "target": observed["target"], "seed": observed["seed"],
        "phase": observed["phase"], "reason": observed["reason"], "diagnostics": result["diagnostics"],
    }


def repair(workspace, task, project, *, config, target, rtl, seed, regressions, trusted_local,
           executable="codex", verilator="verilator", max_attempts=3, max_wall_seconds=900, proposer=_suggest):
    """保持原始仿真参数，候选通过复现用例和全部回归后才更新集成分支。"""
    if not trusted_local:
        raise ValueError("Debug 循环需要明确授权 trusted-local")
    if type(max_attempts) is not int or not 1 <= max_attempts <= 10:
        raise ValueError("max_attempts 必须在 1–10")
    if type(max_wall_seconds) is not int or not 1 <= max_wall_seconds <= 3600:
        raise ValueError("max_wall_seconds 必须在 1–3600")
    if (not isinstance(regressions, (list, tuple)) or not regressions
            or any(not isinstance(run, (list, tuple)) or len(run) != 2 or not isinstance(run[0], str)
                   or type(run[1]) is not int or not 0 < run[1] < 2**31 for run in regressions)):
        raise ValueError("修复交付需要非空回归用例")
    if Path(rtl).suffix != ".sv" or not any(
        Path(rtl).is_relative_to(Path(scope)) for scope in project["scope"]["write"]
    ):
        raise ValueError("需明确授权 RTL 文件写入")
    with task_lock(task), repo_lock(project):
        folder = safe_path(task, "debug")
        folder.mkdir(exist_ok=True)
        path = safe_path(task, "debug/result.json")
        if path.exists():
            raise ValueError("已有 Debug 运行记录，请保留证据并执行明确的恢复操作")
        worktree = create_integration(workspace, project, task.name)
        old = revision(worktree)["commit"]
        original = safe_path(worktree, rtl).read_text(encoding="utf-8")
        data = {"schema_version": 1, "task_id": task.name, "status": "running", "base_commit": old,
                "acceptance": "unknown", "agent_source": "codex" if proposer is _suggest else "fixture",
                "attempts": []}
        write_doc(path, data)
        deadline = monotonic() + max_wall_seconds

        def budget():
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise ValueError("Debug 总预算已耗尽")
            return min(120, remaining)

        def check(worktree, target, seed):
            return evaluate_locked(workspace, task, project, config, target, verilator, seed=seed,
                                   candidate_worktree=worktree, timeout_seconds=budget())

        try:
            failure = check(worktree, target, seed)
            data["initial_failure"] = failure["manifest"]
            if failure["verdict"] != "fail":
                raise ValueError("原始目标未观察到可供修复的真实工具失败")
            repeated = check(worktree, target, seed)
            data["reproduction"] = repeated["manifest"]
            if repeated["verdict"] != "fail" or _failure_input(task, repeated)["diagnostics"] != _failure_input(task, failure)["diagnostics"]:
                raise ValueError("未复现同一诊断")
            failure_data = _failure_input(task, repeated)
            prior = {original}

            for index in range(1, max_attempts + 1):
                budget()
                attempt = f"a{index:03d}"
                out = safe_path(folder, attempt)
                out.mkdir()
                record = {"attempt_id": attempt, "status": "running", "regression": []}
                data["attempts"].append(record)
                write_doc(path, data)
                context = {"failure": failure_data, "rtl_path": rtl, "rtl_source": original}
                analysis = proposer("debug", context, out / "analysis", timeout=budget(),
                                    trusted_local=True, executable=executable)
                if (not isinstance(analysis, dict) or set(analysis) != {"hypothesis", "evidence"}
                        or not all(isinstance(x, str) and x.strip() for x in analysis.values())):
                    raise ValueError("Debug 角色缺少可核查的假设与证据")
                write_doc(out / "hypothesis.json", {"schema_version": 1, **analysis})
                candidate = proposer("design", {**context, "debug_hypothesis": analysis}, out / "proposal",
                                     timeout=budget(), trusted_local=True, executable=executable)
                if not isinstance(candidate, dict) or set(candidate) != {"source"}:
                    raise ValueError("修复候选的字段不合法")
                source = candidate["source"]
                if not isinstance(source, str) or not source.strip() or len(source.encode()) > 1024 * 1024:
                    raise ValueError("修复候选 RTL 无效")
                source = source.rstrip() + "\n"
                if source in prior:
                    record.update(status="no_progress")
                    write_doc(path, data)
                    continue
                prior.add(source)
                child = create_role_worktree(workspace, project, task.name, "design", attempt, base_commit=old)
                write_text(safe_path(child, rtl), source)
                frozen = [name for name in failure["snapshot"]["files"] if name != rtl]
                commit = commit_candidate(child, project, [rtl], "fix(ic): repair reproduced failure",
                                          expected_head=old, frozen_paths=frozen)
                record["candidate"] = commit
                test = check(child, target, seed)
                record["retest"] = test["manifest"]
                if test["verdict"] != "pass":
                    record.update(status="rejected")
                    write_doc(path, data)
                    continue
                for case, run_seed in regressions:
                    evaluated = check(child, case, run_seed)
                    record["regression"].append({"target": case, "seed": run_seed,
                                                 "verdict": evaluated["verdict"], "manifest": evaluated["manifest"]})
                    write_doc(path, data)
                if any(entry["verdict"] != "pass" for entry in record["regression"]):
                    record.update(status="rejected")
                    write_doc(path, data)
                    continue
                patch = {"role": "design", "attempt_id": attempt, "commit": commit,
                         "allowed_paths": [rtl], "frozen_paths": frozen}
                integrated = integrate_candidates(worktree, project, task.name, [patch],
                                                  base_commit=old, expected_head=old)
                record["integration"] = integrated
                if integrated["status"] != "integrated" or integrated["tree"] != test["snapshot"]["tree"]:
                    raise ValueError("修复集成与实际测试的 tree 不一致")
                record.update(status="integrated")
                data.update(status="repaired", commit=integrated["commit"], tree=integrated["tree"])
                break
            else:
                data.update(status="failed", reason="达到修复尝试上限")
        except (ValueError, OSError) as error:
            data.update(status="blocked", reason=str(error))
        write_doc(path, data)
        return data
