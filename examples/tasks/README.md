# 公共 counter 任务示例

从已安装 VeriLantern 的开发环境运行。将清单传给命令，Task 的工程文件会写入临时工作树。以下 `$ws` 指向已初始化的独立工作区，`$repo` 指向存在至少一个提交的实验仓库。

```bash
vl project create counter --workspace "$ws" --repo "$repo" --domain digital_ic --scope generated
printf '%s\n' '设计八位同步复位计数器，验证回绕。' |
  vl task create counter design --workspace "$ws" --prompt-file -
vl task design counter design --workspace "$ws" --contract examples/tasks/counter-contract.yaml --trusted-local
vl task verify counter design --workspace "$ws" --matrix examples/tasks/counter-matrix.yaml --trusted-local
vl task review counter design --workspace "$ws" --requirements examples/tasks/counter-requirements.yaml --trusted-local
vl task report counter design --workspace "$ws"
```

`design` 和 `review` 需要已登录的 Codex CLI。显式选择 trusted-local 时，模型处理冻结契约以及审核所需的授权证据。编译与仿真需要可用的 Verilator。此清单描述可以复现的执行入口，已执行的真实与夹具验收记录见[实施报告](../../.verilantern/managed/projects/verilantern/projects/v1/tasks/p7/report.md)。
