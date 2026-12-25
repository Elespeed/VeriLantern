import hashlib
import json
import sys

import pytest

from elantio.core import installer
from elantio.core.verification import export_sanitized_receipt, sanitize_evidence_payload


def test_sanitized_export_keeps_raw_receipt_and_trust(tmp_path):
    raw = tmp_path / "receipt.json"
    target = tmp_path / "public.json"
    payload = {
        "evidence_trust_level": "imported_unverified",
        "command": [sys.executable, r"D:\Repo\test.py", r"C:\Users\test user\AppData\Temp\input"],
        "environment": {"HOME": "/home/test user", "TMP": "/tmp/private", "python_version": "3.12.0"},
        "skip": "Missing '/Users/test/private'",
        "error": "Failure in /mnt/c/private",
    }
    original = json.dumps(payload).encode("utf-8")
    raw.write_bytes(original)
    exported = export_sanitized_receipt(raw, target, repo_root=r"D:\Repo")
    assert exported["command"] == [
        "<PYTHON_EXECUTABLE>", r"<REPO_ROOT>\test.py", "<LOCAL_PATH>",
    ]
    assert exported["environment"] == {"python_version": "3.12.0"}
    assert {"skip", "error"}.isdisjoint(exported)
    assert exported["sanitized_export"] is True
    assert exported["privacy_boundary"] == "sanitized_public_export"
    assert exported["evidence_trust_level"] == payload["evidence_trust_level"]
    assert exported["source_raw_receipt_sha256"] == hashlib.sha256(original).hexdigest()
    assert json.loads(target.read_bytes()) == exported
    with pytest.raises(FileExistsError):
        export_sanitized_receipt(raw, raw)
    assert raw.read_bytes() == original


def test_public_receipt_scrubs_credentials_and_projects_run_metadata(tmp_path):
    payload = {
        "schema_version": 1,
        "run_id": "run-1",
        "command": [
            "pytest", "password=supersecret", "token=ghp_123456", "passwd=short",
            "secret='two words'", "api_key=plain", "authorization=Basic QWxhZGRpbg==",
            "Bearer tiny", "github_pat_fixture", "sk-example", "APP_PASSWORD=p[7]",
            "-----BEGIN PRIVATE KEY-----\nkey-material\n-----END PRIVATE KEY-----",
        ],
        "selected_targets": ["tests/test_example.py"],
        "environment": {"verilator_version": "token=ghp_123456", "CUSTOM": "unknown-value"},
        "start_git": {"candidate_commit": "a" * 40, "source_clean": True, "branch": "private-branch"},
        "tests": {"passed": 1, "failed": 0, "skipped": 2, "skip_reasons": ["private-reason"]},
        "elapsed_seconds": 1.25,
        "credentials": {"authorization": "structured-secret"},
    }
    raw = tmp_path / "receipt.json"
    raw.write_text(json.dumps(payload), encoding="utf-8")
    exported = export_sanitized_receipt(raw)
    for sanitized in (sanitize_evidence_payload(payload), exported):
        text = json.dumps(sanitized)
        for secret in ("supersecret", "ghp_123456", "short", "two words", "plain", "QWxhZGRpbg",
                       "tiny", "github_pat_fixture", "sk-example", "p[7]", "key-material", "structured-secret"):
            assert secret not in text
    assert exported["targets"] == payload["selected_targets"]
    assert exported["candidate_commit"] == "a" * 40
    assert exported["source_clean"] is True
    assert (exported["passed"], exported["failed"], exported["skipped"], exported["duration_s"]) == (1, 0, 2, 1.25)
    assert "CUSTOM" not in exported["environment"]
    assert {"credentials", "start_git", "tests", "elapsed_seconds", "selected_targets"}.isdisjoint(exported)


def test_module_fallback_skips_other_cli_on_path(tmp_path, monkeypatch):
    python = tmp_path / "env" / "python.exe"
    python.parent.mkdir()
    python.touch()
    monkeypatch.setattr(sys, "executable", str(python))
    monkeypatch.setattr(sys, "argv", [str(tmp_path / "elantio" / "__main__.py")])
    other_cli = tmp_path / ("elantio.exe" if sys.platform == "win32" else "elantio")
    other_cli.touch()
    other_cli.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    record = installer._cli_record()
    assert record == {
        "elantio_cli_executable": None,
        "python_executable": str(python),
        "cli_entrypoint_kind": "python_module",
        "cli_invocation": [str(python), "-m", "elantio"],
    }
    result = {}
    installer._check_cli(record, result)
    assert result["cli_entrypoint"]["verified"]
