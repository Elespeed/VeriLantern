"""冻结新设计的公共契约，供独立 RTL 和验证会话读取。"""

import hashlib
import json
import re
from pathlib import PurePosixPath


def _name(value):
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", value)


def _fields(doc, keys, label):
    if not isinstance(doc, dict) or set(doc) != set(keys.split()):
        raise ValueError(f"{label} 字段缺失或未注册")


def _relative(value, suffix):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_./-]+", value):
        raise ValueError("产物需要仓库相对路径")
    path = PurePosixPath(value)
    if path.is_absolute() or ".." in path.parts or path.suffix != suffix or path.as_posix() != value:
        raise ValueError("产物路径或扩展名无效")
    if any(part.casefold() == ".git" for part in path.parts):
        raise ValueError("产物路径不得指向 Git 数据目录")
    return path


def freeze_contract(doc, write_scope):
    """校验规范，按稳定表示计算指纹。"""
    _fields(doc, "schema_version module verification_top clock reset ports requirements rtl tb config target seed", "设计规范")
    if type(doc["schema_version"]) is not int or doc["schema_version"] != 1:
        raise ValueError("设计规范版本无效")
    names = ("module", "verification_top", "clock", "reset", "target")
    if any(not _name(doc[key]) for key in names) or doc["module"] == doc["verification_top"]:
        raise ValueError("设计、验证、时钟、复位或目标标识无效")
    if doc["clock"] == doc["reset"] or type(doc["seed"]) is not int or not 0 < doc["seed"] < 2**31:
        raise ValueError("时钟、复位或 seed 无效")
    paths = [_relative(doc[key], suffix) for key, suffix in (("rtl", ".sv"), ("tb", ".sv"), ("config", ".toml"))]
    if len({path.as_posix().casefold() for path in paths}) != len(paths):
        raise ValueError("RTL、验证与配置需要独立产物")
    if any(not any(path.is_relative_to(PurePosixPath(scope)) for scope in write_scope) for path in paths):
        raise ValueError("设计规范请求写入 Project 授权范围之外")
    if not isinstance(doc["ports"], list):
        raise ValueError("端口列表无效")
    ports = {}
    for port in doc["ports"]:
        _fields(port, "name direction width", "端口")
        name, direction, width = (port[key] for key in ("name", "direction", "width"))
        if (not _name(name) or name in ports or direction not in ("input", "output")
                or type(width) is not int or not 1 <= width <= 65536):
            raise ValueError("端口标识、方向或位宽无效")
        ports[name] = direction, width
    for signal in (doc["clock"], doc["reset"]):
        if ports.get(signal) != ("input", 1):
            raise ValueError("时钟和复位均需声明为单比特输入")
    if not isinstance(doc["requirements"], list) or not doc["requirements"]:
        raise ValueError("至少需要一条可追踪需求")
    identifiers = set()
    for requirement in doc["requirements"]:
        _fields(requirement, "id text", "需求")
        key, value = requirement["id"], requirement["text"]
        if (not isinstance(key, str) or not re.fullmatch(r"REQ-[0-9]{3,}", key)
                or key in identifiers or not isinstance(value, str) or not value.strip()):
            raise ValueError("需求编号或内容无效")
        identifiers.add(key)
    raw = json.dumps(doc, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    return hashlib.sha256(raw).hexdigest()
