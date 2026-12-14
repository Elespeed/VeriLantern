import subprocess
import sys

import pytest

from verilantern.agents import codex, router
from verilantern.core.storage import read_doc


def _available():
    return {
        "status": "available", "version": "codex-test", "executable": "codex",
        "capabilities": {
            "exec_options": ["--model"],
            "reasoning_override": True,
        },
    }


def test_probe_options_and_auth_without_model(monkeypatch):
    calls = []
    responses = [
        (0, "codex-cli test\n"),
        (0, "  -a, --ask-for-approval <POLICY>\n    never"),
        (0, "\n".join(sorted(codex._REQUIRED_EXEC)) + "\n  --sandbox\n  read-only"),
        (0, "Logged in"),
    ]

    def query(executable, *args):
        calls.append((executable, *args))
        code, content = responses.pop(0)
        return subprocess.CompletedProcess(args, code, content, "")

    monkeypatch.setattr(codex, "_executable", lambda _: "codex")
    monkeypatch.setattr(codex, "_query", query)
    result = codex.probe()
    assert result["status"] == "available"
    assert result["authenticated"] is True
    assert result["capabilities"]["strong_read_isolation"] is False
    assert calls == [
        ("codex", "--version"), ("codex", "--help"),
        ("codex", "exec", "--help"), ("codex", "login", "status"),
    ]


def test_probe_rejects_missing_executable(monkeypatch):
    monkeypatch.setattr(codex.shutil, "which", lambda _: None)
    assert codex.probe()["status"] == "blocked"


def test_strict_blocks_without_executing(monkeypatch, tmp_path):
    def no_probe(_):
        pytest.fail("Strict mode contacted external CLI")

    monkeypatch.setattr(codex, "probe", no_probe)
    with pytest.raises(codex.CodexBlockedError, match="trusted-local"):
        codex.run_prompt("Plan an existing RTL test", {}, tmp_path / "out")
    assert not (tmp_path / "out").exists()


def test_invoke_isolated_process_and_preserve_evidence(monkeypatch, tmp_path):
    monkeypatch.setattr(codex, "probe", lambda _: _available())
    monkeypatch.setenv("OPENAI_API_KEY", "test-credential")
    output = tmp_path / "out"
    prompt = "Plan an existing RTL test"
    schema = {"type": "object"}

    def execute(argv, cwd, received, timeout):
        assert cwd != tmp_path and cwd != output
        assert set(path.name for path in cwd.iterdir()) == {"schema.json"}
        assert read_doc(cwd / "schema.json") == schema
        assert received == prompt and timeout == 42
        assert argv[:4] == ["codex", "--ask-for-approval", "never", "exec"]
        assert argv[argv.index("--sandbox") + 1] == "read-only"
        assert argv[argv.index("--model") + 1] == "configured-model"
        assert 'model_reasoning_effort="high"' in argv
        assert argv[-1] == "-" and prompt not in argv and "--dangerously-bypass-approvals-and-sandbox" not in argv
        (cwd / "events.jsonl").write_text(
            '{"type":"thread.started","thread_id":"session-42"}\n', encoding="utf-8",
        )
        (cwd / "stderr.log").write_text("test-credential\n", encoding="utf-8")
        (cwd / "response.json").write_text('{"schema_version":1}\n', encoding="utf-8")
        return 0

    monkeypatch.setattr(codex, "_execute", execute)
    result = codex.run_prompt(prompt, schema, output, trusted_local=True, timeout=42,
                              profile={"model": "configured-model", "reasoning": "high"})
    assert result == {"schema_version": 1}
    assert read_doc(output / "codex.response.json") == result
    meta = read_doc(output / "codex.execution.json")
    assert meta["actual_model"] is None
    assert meta["session_id"] == "session-42"
    assert "[REDACTED]" in (output / "codex.stderr.log").read_text()
    with pytest.raises(ValueError, match="存在运行记录"):
        codex.run_prompt(prompt, schema, output, trusted_local=True)


@pytest.mark.parametrize(
    "raw",
    ['{"version":1,"version":2}', '[{}]', 'non-json', '{"api_' + 'key":"sk-' + 'abc0123456789def0123456"}'],
    ids=["wrong_version", "non_object", "non_json", "sensitive_api_key"],
)
def test_invalid_or_sensitive_output_blocks(monkeypatch, tmp_path, raw):
    monkeypatch.setattr(codex, "probe", lambda _: _available())

    def execute(argv, cwd, prompt, timeout):
        (cwd / "response.json").write_text(raw, encoding="utf-8")
        return 0

    monkeypatch.setattr(codex, "_execute", execute)
    with pytest.raises(codex.CodexBlockedError):
        codex.run_prompt("plan", {}, tmp_path, trusted_local=True)
    assert read_doc(tmp_path / "codex.execution.json")["status"] == "blocked"
    assert not (tmp_path / "codex.response.json").exists()


def test_timeout_terminates_actual_subprocess(tmp_path):
    with pytest.raises(subprocess.TimeoutExpired):
        codex._execute(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            tmp_path, "plan", 0.1,
        )


@pytest.mark.parametrize("role", ["planning", "design", "verification", "debug", "review"])
def test_route_independent_role_profiles(role):
    chosen = router.resolve_profile(None, role)
    effort = "low" if role in {"verification", "debug"} else "medium"
    assert chosen == {"model": "gpt-6.2-sol", "reasoning": effort}


def test_unknown_route_is_rejected():
    config = router.default_models()
    config["routing"]["review"] = "invalid"
    with pytest.raises(ValueError, match="未注册"):
        router.resolve_profile(config, "planning")
