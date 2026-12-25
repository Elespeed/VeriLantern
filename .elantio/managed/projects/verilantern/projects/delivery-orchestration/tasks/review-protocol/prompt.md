# review-protocol 原始需求

来源：`Elespeed/VeriLantern#1` `comment_id=7671381422`（阶段 B 指令）。

- 扩展 `evidence/review.json` 与完整审核事件历史（`evidence/review-history.jsonl`）：唯一事件/缺陷 ID、版本绑定、解决状态、验证证据。
- 只保留一个权威来源（`review-history.jsonl`），最新结论 `review.json` 可确定性派生，历史缺失标记 `unknown` 且向后兼容既有 R3 记录。
- 针对跨机器/重新 clone 后本地运行账本缺失的场景，明确运行证据信任等级（本地账本 `local_ledger_verified`、外部可核验 `external_attestation_verified`、未验证便携声明 `unverified_portable_claim`、`imported_unverified`/`tampered`）；绝不为了迁移方便把未经验证的 JSON 升格为 `engine_executed`；支持重新验证或明确可信来源证明，非必要不引入签名服务。
