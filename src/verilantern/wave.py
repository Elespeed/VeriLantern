from pathlib import Path


def _tokens(lines):
    for line in lines:
        yield from line.split()


def _header(tokens) -> tuple[str | None, dict[str, str]]:
    scopes = []
    signals = {}
    timescale = None
    for keyword in tokens:
        if not keyword.startswith("$"):
            continue
        fields = []
        for token in tokens:
            if token == "$end":
                break
            fields.append(token)
        else:
            break

        if keyword == "$scope" and len(fields) >= 2:
            scopes.append(fields[1])
        elif keyword == "$upscope" and scopes:
            scopes.pop()
        elif keyword == "$var" and len(fields) >= 4:
            reference = fields[3]
            # 保留单独声明的位选索引，向量宽度可由值本身观察。
            if len(fields) >= 5 and fields[4].startswith("[") and ":" not in fields[4]:
                reference += fields[4]
            signals[".".join([*scopes, reference])] = fields[2]
        elif keyword == "$timescale":
            timescale = "".join(fields)
        elif keyword == "$enddefinitions":
            return timescale, signals
    raise ValueError("VCD header is missing $enddefinitions")


def list_signals(path: Path, match: str, limit: int) -> dict:
    if limit < 1:
        raise ValueError("Signal limit must be positive")
    with path.open(encoding="utf-8", errors="replace") as trace:
        timescale, signals = _header(_tokens(trace))
    names = sorted(name for name in signals if match in name)
    return {"timescale": timescale, "signals": names[:limit], "truncated": len(names) > limit}


def query_wave(path: Path, signal: str, start: int, end: int, limit: int) -> dict:
    if not 0 <= start <= end or limit < 1:
        raise ValueError("Expected 0 <= start <= end and a positive sample limit")

    with path.open(encoding="utf-8", errors="replace") as trace:
        tokens = _tokens(trace)
        timescale, signals = _header(tokens)
        if signal not in signals:
            raise ValueError(f"VCD signal {signal!r} was not found; use the signals command")
        identifier = signals[signal]
        tick = 0
        previous = None
        changes = []
        truncated = False
        for token in tokens:
            if token.startswith("#"):
                digits = token[1:]
                if not (digits.isascii() and digits.isdecimal()):
                    raise ValueError(f"Invalid VCD timestamp: {token}")
                tick = int(digits)
                if tick > end:
                    break
                continue
            if token.startswith("$"):
                if token not in {"$dumpvars", "$dumpon", "$dumpoff", "$dumpall", "$end"}:
                    for field in tokens:
                        if field == "$end":
                            break
                continue
            if token[0] in "bBrRsS":
                value, code = token[1:], next(tokens, "")
            elif token[0] in "01xXzZ":
                value, code = token[0], token[1:]
            else:
                continue
            if code != identifier:
                continue
            if tick < start:
                previous = value
            elif len(changes) == limit:
                truncated = True
                break
            else:
                changes.append({"tick": tick, "value": value})

    return {
        "signal": signal,
        "timescale": timescale,
        "start": start,
        "end": end,
        "value_before_start": previous,
        "changes": changes,
        "truncated": truncated,
    }
