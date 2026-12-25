#!/usr/bin/env bash
set -euo pipefail
source_repo=${1:?需要 Windows 仓库的 WSL 路径}
shift
trial=$(mktemp -d /var/tmp/vl-resource-accept.XXXXXX)
trap 'rm -rf "$trial"' EXIT
echo "测试目录 $trial"
git -c "safe.directory=$source_repo" clone --quiet --no-hardlinks "$source_repo" "$trial/repo"
cd "$trial/repo"
cp -a "$source_repo/src/verilantern/." src/verilantern/
cp "$source_repo/tests/integration/test_software_workflow.py" tests/integration/
cp "$source_repo/tests/unit/test_resources.py" tests/unit/
export UVM_HOME=/root/.cache/verilantern/uvm-2020.3.2
export VERILATOR=/root/.cache/verilantern/verilator-5.052/bin/verilator
export PYTEST_DISABLE_PLUGIN_AUTOLOAD=1
export PYTHONPATH="$PWD/src"
"$VERILATOR" --version
python3 --version
git --version
sha256sum src/verilantern/core/{git_manager,storage,resources,task_status}.py \
    src/verilantern/{task_cli,domains/software,domains/digital_ic/delivery}.py
python3 -m pytest -q -rs --basetemp="$trial/test-runs" "$@"
