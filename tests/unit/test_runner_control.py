import sys
from time import monotonic

from verilantern.runner import _execute


def test_cancel_active_managed_process(tmp_path):
    start = monotonic()
    result = _execute([sys.executable, "-c", "import time; time.sleep(30)"], tmp_path,
                      tmp_path / "cancel.log", 10, lambda: monotonic() - start >= 0.1)
    assert result["cancelled"]
    assert result["exit_code"] is not None
    assert not result["timed_out"]
