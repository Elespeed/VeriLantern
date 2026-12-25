import hashlib
import json
import sys

import pytest

from verilantern.core import installer
from verilantern.core.verification import export_sanitized_receipt


def test_sanitized_export_keeps_raw_receipt_and_trust(tmp_path):
    raw = tmp_path / "receipt.json"
    target = tmp_path / "public.json"
    payload = {
        "evidence_trust_level": "imported_unverified",
        "command": [sys.executable, r"D:\Repo\test.py", r"C:\Users\test user\AppData\Temp\input"],
        "environment": {"HOME": "/home/test user", "TMP": "/tmp/private"},
        "skip": "Missing '/Users/test/private'",
        "error": "Failure in /mnt/c/private",
    }
    original = json.dumps(payload).encode("utf-8")
    raw.write_bytes(original)
    exported = export_sanitized_receipt(raw, target, repo_root=r"D:\Repo")
    assert exported["command"] == [
        "<PYTHON_EXECUTABLE>", r"<REPO_ROOT>\test.py", "<LOCAL_PATH>",
    ]
    assert exported["environment"] == {"HOME": "<LOCAL_PATH>", "TMP": "<LOCAL_PATH>"}
    assert exported["skip"] == "Missing '<LOCAL_PATH>'"
    assert exported["error"] == "Failure in <LOCAL_PATH>"
    assert exported["sanitized_export"] is True
    assert exported["privacy_boundary"] == "sanitized_public_export"
    assert exported["evidence_trust_level"] == payload["evidence_trust_level"]
    assert exported["source_raw_receipt_sha256"] == hashlib.sha256(original).hexdigest()
    assert json.loads(target.read_bytes()) == exported
    with pytest.raises(FileExistsError):
        export_sanitized_receipt(raw, raw)
    assert raw.read_bytes() == original


def test_module_fallback_skips_other_cli_on_path(tmp_path, monkeypatch):
    python = tmp_path / "env" / "python.exe"
    python.parent.mkdir()
    python.touch()
    monkeypatch.setattr(sys, "executable", str(python))
    monkeypatch.setattr(sys, "argv", [str(tmp_path / "verilantern" / "__main__.py")])
    other_cli = tmp_path / ("vl.exe" if sys.platform == "win32" else "vl")
    other_cli.touch()
    other_cli.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    record = installer._cli_record()
    assert record == {
        "vl_cli_executable": None,
        "python_executable": str(python),
        "cli_entrypoint_kind": "python_module",
        "cli_invocation": [str(python), "-m", "verilantern"],
    }
    result = {}
    installer._check_cli(record, result)
    assert result["cli_entrypoint"]["verified"]
