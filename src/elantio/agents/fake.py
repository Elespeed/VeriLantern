"""可离线复现的测试后端，交付文本内容，由引擎决定写入位置。"""

import hashlib
import json


def submit(node: dict, attempt_id: str, prompt: str) -> dict:
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("Fake backend requires a nonempty prompt")
    payload = prompt.encode("utf-8")
    content = {
        "schema_version": 1,
        "source": "mock",
        "handler": node["handler"],
        "prompt_sha256": hashlib.sha256(payload).hexdigest(),
    }
    if node["handler"] == "fixture.intake":
        content["input_bytes"] = len(payload)
        summary = "模拟接收已记录输入长度及指纹"
    elif node["handler"] == "fixture.review":
        content["limitation"] = "仅演练审核节点，工程需求尚未经实际评估"
        summary = "模拟复核已记录输入指纹及验证范围"
    else:
        raise ValueError("No fake handler for this node")
    result = {
        "schema_version": 1,
        "node_id": node["id"],
        "attempt_id": attempt_id,
        "role": node["role"],
        "source": "mock",
        "status": "submitted",
        "summary": summary,
        "artifact_text": json.dumps(content, ensure_ascii=False, sort_keys=True) + "\n",
    }
    validate_result(result, node, attempt_id)
    return result


def validate_result(result: dict, node: dict, attempt_id: str) -> None:
    """只接受当前尝试的模拟候选，状态变更与通过判定由引擎负责。"""
    fields = {"schema_version", "node_id", "attempt_id", "role", "source", "status",
              "summary", "artifact_text"}
    if not isinstance(result, dict) or set(result) != fields:
        raise ValueError("Invalid fake AgentResult fields")
    if type(result["schema_version"]) is not int or result["schema_version"] != 1:
        raise ValueError("Unsupported AgentResult schema_version")
    if not isinstance(attempt_id, str) or not attempt_id.strip():
        raise ValueError("Invalid execution attempt ID")
    if (result["attempt_id"], result["node_id"], result["role"]) != (
        attempt_id, node["id"], node["role"]
    ):
        raise ValueError("AgentResult does not match current attempt, node and role")
    if result["source"] != "mock" or result["status"] != "submitted":
        raise ValueError("Expected a submitted mock candidate")
    for field in ("summary", "artifact_text"):
        if not isinstance(result[field], str) or not result[field].strip():
            raise ValueError(f"Empty or invalid AgentResult {field}")
