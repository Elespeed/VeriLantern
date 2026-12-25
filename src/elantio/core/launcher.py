"""全局启动器、可信发布目录与共享内核池。"""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shlex
import stat
import subprocess
import sys
import tempfile
import time
import zipfile
from datetime import datetime, timezone
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, build_opener

from . import installer
from .state_aggregator import _write_bytes_atomic

FIELDS = ("software_version", "commit_sha", "source_origin", "digest_sha256", "release_status")
SHA256 = re.compile(r"[0-9a-f]{64}")
VERSION = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9.+_-]{0,79}")
MANAGEMENT = {"version", "versions", "update", "upgrade", "rollback"}
CHECK_TTL = 3600


def launcher_home() -> Path:
    default = (Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData/Local")) / "Elantio"
               if os.name == "nt" else Path.home() / ".local/share/elantio")
    return installer._absolute(os.environ.get("ELANTIO_HOME") or default)


def _json_write(path: Path, doc: dict) -> None:
    _write_bytes_atomic(path, (json.dumps(doc, indent=2, ensure_ascii=False) + "\n").encode())


def _identity(record: dict) -> str:
    if (not isinstance(record, dict)
            or any(not isinstance(record.get(key), str) for key in FIELDS)
            or not VERSION.fullmatch(record["software_version"])
            or not re.fullmatch(r"[0-9a-f]{40}", record["commit_sha"])
            or not SHA256.fullmatch(record["digest_sha256"])
            or record["release_status"] not in {"official", "candidate"}
            or not installer._ORIGIN_PATTERN.fullmatch(record["source_origin"])):
        raise ValueError("Invalid or untrusted kernel release identity")
    return f'{record["software_version"]}-{record["commit_sha"][:12]}'


def _registry(home: Path) -> dict:
    doc = installer._doc(installer._safe(home, "registry.json")) if home.exists() else None
    if doc is None:
        return {"kernels": []}
    if not isinstance(doc.get("kernels"), list):
        raise ValueError("Invalid kernel registry")
    return doc


def _tree(root: Path, relative: Path = Path(".")):
    directory = installer._safe(root, relative)
    if not directory.is_dir():
        raise ValueError(f"Missing kernel at {directory}")
    for entry in sorted(directory.iterdir()):
        name = relative / entry.name
        item = installer._safe(root, name)
        if item.is_file():
            digest = hashlib.sha256()
            with item.open("rb") as stream:
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(chunk)
            yield name.as_posix(), digest.hexdigest()
        elif item.is_dir():
            yield from _tree(root, name)
        else:
            raise ValueError(f"Unexpected kernel entry at {item}")



def _tree_digest(root: Path) -> str:
    return hashlib.sha256(json.dumps(list(_tree(root)), separators=(",", ":")).encode()).hexdigest()


def _verify(home: Path, record: dict) -> Path:
    root = installer._safe(home, f"kernels/{_identity(record)}")
    if record.get("verified") is not True or _tree_digest(root) != record.get("tree_sha256"):
        raise ValueError(f"Kernel is unverified or its installed digest differs: {root}")
    return root


def versions() -> list[dict]:
    home = launcher_home()
    results = []
    for record in _registry(home)["kernels"]:
        result = dict(record)
        try:
            _verify(home, record)
        except (OSError, ValueError) as exc:
            result.update(verified=False, diagnostic=str(exc))
        results.append(result)
    return results


def read_project_pin(repo_root: Path) -> tuple[Path | None, dict | None]:
    from . import paths

    repo = installer._absolute(repo_root)
    path = installer._safe(repo, f"{paths.metadata_dir(repo)}/install.yaml")
    doc = installer._doc(path)
    return (path, doc) if doc is not None else (None, None)


def pin_matches(pin: dict, record: dict) -> bool:
    return all(pin.get(key) == record[key] for key in FIELDS)


def resolve_project_kernel(repo_root: Path) -> Path:
    path, pin = read_project_pin(repo_root)
    if pin is None:
        raise ValueError("No project kernel pin. Legacy managed repositories require a confirmed upgrade.")
    schema = pin.get("schema_version", 1)
    if type(schema) is not int or schema not in (1, 2):
        raise ValueError(f"Unsupported installation schema: {schema!r}")
    if schema == 1 and not all(key in pin for key in FIELDS):
        source = pin.get("source") or {}
        pin = {
            "software_version": pin.get("software_version", source.get("package_version")),
            "commit_sha": pin.get("commit_sha", source.get("commit")),
            "source_origin": pin.get("source_origin", source.get("source_origin")),
            "digest_sha256": pin.get("digest_sha256", source.get("digest_sha256")),
            "release_status": pin.get("release_status", source.get("release_status")),
        }
        if not pin["commit_sha"] or not pin["digest_sha256"]:
            raise ValueError("Checkout pin has no exact package digest. Use its recorded local CLI or run a confirmed upgrade.")
    _identity(pin)
    home = launcher_home()
    matches = [record for record in _registry(home)["kernels"] if pin_matches(pin, record)]
    if len(matches) != 1:
        raise ValueError(f"Pinned commit/digest is missing or ambiguous in the shared pool: {path}. Run elantio update.")
    return _verify(home, matches[0])


def pool_source(root: Path, checkout: dict | None = None) -> tuple[dict, Path] | None:
    """只选择当前运行的内核，或与可信源码检出对应的唯一已验证发布。"""
    home = launcher_home()
    matches = []
    for record in _registry(home)["kernels"]:
        directory = installer._safe(home, f"kernels/{_identity(record)}")
        if directory == root:
            return record, _verify(home, record)
        if (checkout and record["commit_sha"] == checkout["commit"]
                and installer._origin(record["source_origin"]) == checkout["repository"]):
            try:
                matches.append((record, _verify(home, record)))
            except (ValueError, OSError):
                continue
    return matches[0] if len(matches) == 1 else None


def build_release(repo: Path, output: Path, *, software_version: str) -> dict:
    """从干净检出的 Git 对象构建发行包，并返回待审核的信任记录。"""
    repo = installer._absolute(repo)
    source = installer.inspect_source(repo)
    if source["source_kind"] != "git_checkout" or not source["source_clean"] or not source["commit"]:
        raise ValueError("A complete, clean Git checkout is required to build a release")
    _, origin = installer._git_run(repo, "config", "--get-all", "remote.origin.url")
    record = {"software_version": software_version, "commit_sha": source["commit"],
              "source_origin": origin, "release_status": source["release_status"],
              "digest_sha256": "0" * 64}
    _identity(record)

    roots = ("src/elantio", "skills", "AGENTS.md", "docs", "README.md", "pyproject.toml",
             "examples", "make", *installer.REQUIRED)
    git = ["git", "--no-replace-objects", "-C", str(repo)]
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
    env.update(GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0")
    try:
        tree = subprocess.run([*git, "ls-tree", "-rz", record["commit_sha"], "--", *roots],
                              env=env, capture_output=True, check=True, timeout=30).stdout
        files = {}
        for entry in tree.split(b"\0")[:-1]:
            header, raw_path = entry.split(b"\t", 1)
            name = raw_path.decode("utf-8")
            parts = tuple(part.casefold() for part in name.split("/"))
            if {".git", "__pycache__"}.intersection(parts) or any(
                parts[index:index + 2] in {(".elantio", "local"), (".verilantern", "local")}
                for index in range(len(parts) - 1)
            ):
                continue
            mode, kind, oid = header.split()
            if kind != b"blob" or mode not in {b"100644", b"100755"}:
                raise ValueError(f"Unexpected release asset type: {name}")
            files[name] = oid
        names = sorted(files)
        # 读取提交中的原始字节，避免换行转换或工作区属性影响归档。
        blobs = subprocess.run([*git, "cat-file", "--batch"], input=b"\n".join(files[n] for n in names) + b"\n",
                               env=env, capture_output=True, check=True, timeout=30).stdout
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        raise ValueError("Could not read Git release assets") from exc
    stream = io.BytesIO(blobs)
    payload = io.BytesIO()
    with zipfile.ZipFile(payload, "w") as archive:
        for name in names:
            oid, kind, size = stream.readline().split()
            data = stream.read(int(size))
            if oid != files[name] or kind != b"blob" or len(data) != int(size) or stream.read(1) != b"\n":
                raise ValueError(f"Invalid Git blob for release asset: {name}")
            member = zipfile.ZipInfo(name)
            member.create_system = 3
            member.external_attr = (stat.S_IFREG | 0o644) << 16
            archive.writestr(member, data)
    data = payload.getvalue()
    record["digest_sha256"] = hashlib.sha256(data).hexdigest()
    _write_bytes_atomic(installer._absolute(output), data)
    return record


def _catalog(home: Path, *, ttl: int = CHECK_TTL) -> tuple[list[dict], bool, str | None, bool]:
    # 仅使用本机显式配置的可信发布记录或固定摘要的索引。
    trust = (installer._doc(installer._safe(home, "trust.json")) if home.exists() else None) or {}
    releases = trust.get("releases", [])
    if not isinstance(releases, list):
        raise ValueError("trust.json requires a releases array")
    records = list(releases)
    index = trust.get("index")
    cached = False
    diagnostic = None
    if index is not None:
        if (not isinstance(index, dict) or not isinstance(index.get("url"), str)
                or not SHA256.fullmatch(str(index.get("digest_sha256", "")))):
            raise ValueError("A remote index requires an HTTPS URL and a locally trusted SHA-256")
        cache_path = installer._safe(home, "release-index.json")
        cache = installer._doc(cache_path) or {}
        prior = cache.get("index_text")
        if not isinstance(prior, str) or hashlib.sha256(prior.encode()).hexdigest() != index["digest_sha256"]:
            prior = None
        age = time.time() - cache.get("checked_at", 0)
        payload = prior
        if prior is not None and 0 <= age < ttl:
            cached = True
        else:
            try:
                raw = _download(index["url"])
            except OSError:
                diagnostic = "Trusted release index is offline"
            else:
                if hashlib.sha256(raw).hexdigest() != index["digest_sha256"]:
                    raise ValueError("Trusted release index digest mismatch")
                payload = raw.decode()
        if payload is not None:
            index_doc = json.loads(payload)
            remote = index_doc.get("releases") if isinstance(index_doc, dict) else None
            if not isinstance(remote, list):
                raise ValueError("Trusted release index requires a releases array")
            records.extend(remote)
            if not cached and diagnostic is None:
                _json_write(cache_path, {"checked_at": time.time(), "index_text": payload})
    identities = [_identity(record).casefold() for record in records]
    if len(set(identities)) != len(identities):
        raise ValueError("Conflicting release identities in the trusted catalog")
    return records, cached, diagnostic, bool(releases or index is not None)


def check_updates(*, ttl: int = CHECK_TTL) -> dict:
    home = launcher_home()
    catalog, cached, diagnostic, configured = _catalog(home, ttl=ttl)
    if not configured:
        return {
            "status": "checked", "cached": False, "available": [],
            "diagnostic": "No trusted release source configured",
            "guidance": f"Add an authenticated releases entry or a pinned index to {home / 'trust.json'}. "
                        "For a local ZIP, add its exact trusted release record first, then run "
                        "elantio update --from-source <release.zip>.",
        }
    installed = versions()
    available = [record for record in catalog if not any(
        item["verified"] and pin_matches(record, item) for item in installed
    )]
    stamp = hashlib.sha256(json.dumps(available, sort_keys=True).encode()).hexdigest()
    cache = installer._doc(installer._safe(home, "update-check.json")) if home.exists() else None
    if diagnostic is None:
        cached = cached or bool(cache and cache.get("catalog") == stamp
                                and 0 <= time.time() - cache.get("checked_at", 0) < ttl)
        if not cached and home.is_dir():
            _json_write(installer._safe(home, "update-check.json"), {"catalog": stamp, "checked_at": time.time()})
    result = {"status": "checked", "cached": cached, "available": [
        {key: record[key] for key in FIELDS} for record in available
    ]}
    if diagnostic:
        result["diagnostic"] = diagnostic
    if available:
        default = [record for record in catalog if record.get("default") is True and record.get("url")]
        result["guidance"] = [
            f"{'elantio update' if default == [record] else 'elantio update --from-source <release.zip>'}"
            f" → elantio upgrade --repo <path> --to-commit {record['commit_sha']} --confirm"
            for record in available
        ]
    return result


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ValueError("Release downloads cannot redirect")


def _download(url: str) -> bytes:
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname or parts.username or parts.password or parts.fragment:
        raise ValueError("A release download requires a trusted HTTPS URL")
    with build_opener(_NoRedirect()).open(url, timeout=5) as response:
        return response.read()


def _extract(payload: bytes, root: Path) -> None:
    seen = set()
    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        for member in archive.infolist():
            name = member.filename.rstrip("/")
            dest = installer._safe(root, name)
            canonical = dest.relative_to(root).as_posix().casefold()
            kind = stat.S_IFMT(member.external_attr >> 16)
            if (not name or dest == root or canonical in seen
                    or kind not in (0, stat.S_IFREG, stat.S_IFDIR)):
                raise ValueError(f"Unsafe or duplicate release archive entry: {name!r}")
            seen.add(canonical)
            if member.is_dir():
                dest.mkdir(parents=True, exist_ok=True)
            else:
                dest.parent.mkdir(parents=True, exist_ok=True)
                with dest.open("xb") as stream:
                    stream.write(archive.read(member))
    for relative in ("src/elantio/__main__.py", "src/elantio/cli.py", "src/elantio/core/launcher.py"):
        if not installer._safe(root, relative).is_file():
            raise ValueError(f"Release archive is missing {relative}")


def shim_path(home: Path) -> Path:
    return installer._safe(home, "bin/elantio.cmd" if os.name == "nt" else "bin/elantio")


def _install_shim(home: Path) -> Path:
    path = shim_path(home)
    path.parent.mkdir(exist_ok=True)
    windows = os.name == "nt"
    bootstrap = Path(__file__).resolve().parents[2]
    if bootstrap.is_relative_to(home / "kernels") and path.is_file():
        return path
    code = ("import sys; sys.path[0] = sys.argv.pop(1); "
            "from elantio.core.launcher import dispatch; raise SystemExit(dispatch())")
    if windows:
        python = sys.executable.replace("%", "%%")
        source = str(bootstrap).replace("%", "%%")
        script = f'@echo off\r\n"{python}" -EB -c "{code}" "{source}" %*\r\n'
    else:
        script = (f'#!/bin/sh\nexec {shlex.quote(sys.executable)} -EB -c {shlex.quote(code)} '
                  f'{shlex.quote(str(bootstrap))} "$@"\n')
    if installer._read(path) != script.encode():
        _write_bytes_atomic(path, script.encode())
    if not windows:
        path.chmod(0o755)
    return path


def update(*, from_source: Path | None = None, check: bool = False) -> dict:
    if check:
        if from_source is not None:
            raise ValueError("--check and --from-source cannot be combined")
        return check_updates()
    home = launcher_home()
    catalog, _, diagnostic, _ = _catalog(home)
    if from_source is not None:
        payload = installer._absolute(from_source).read_bytes()
        digest = hashlib.sha256(payload).hexdigest()
        candidates = [record for record in catalog if record["digest_sha256"] == digest]
    else:
        candidates = [record for record in catalog if record.get("default") is True and record.get("url")]
    if not candidates and diagnostic and from_source is None:
        return {"status": "offline", "diagnostic": diagnostic}
    if len(candidates) != 1:
        raise ValueError("No unique trusted release for this package. Configure exact provenance in trust.json.")
    release = candidates[0]
    key = _identity(release)
    if from_source is None:
        try:
            payload = _download(release["url"])
        except OSError as exc:
            return {"status": "offline", "diagnostic": str(exc)}
    if hashlib.sha256(payload).hexdigest() != release["digest_sha256"]:
        raise ValueError("Release package digest mismatch")
    with installer._lock(installer._safe(home, "update.lock")):
        registry_path = installer._safe(home, "registry.json")
        registry = _registry(home)
        pool = installer._safe(home, "kernels")
        pool.mkdir(exist_ok=True)
        target = installer._safe(pool, key)
        with tempfile.TemporaryDirectory(dir=pool, prefix=".stage-") as stage:
            stage = Path(stage)
            try:
                _extract(payload, stage)
            except zipfile.BadZipFile as exc:
                raise ValueError("Release package is not a valid ZIP") from exc
            tree = _tree_digest(stage)
            records = [record for record in registry["kernels"] if _identity(record).casefold() == key.casefold()]
            if records and (len(records) != 1 or not pin_matches(release, records[0])):
                raise ValueError("Release directory collides with another exact kernel identity")
            if target.exists():
                if _tree_digest(target) != tree:
                    raise ValueError("Existing kernel differs from the trusted package")
            else:
                stage.rename(target)
            record = records[0] if records else {
                **{field: release[field] for field in FIELDS},
                "installed_at": datetime.now(timezone.utc).isoformat(),
            }
            record.update(verified=True, tree_sha256=tree)
            if not records:
                registry["kernels"].append(record)
            shim = _install_shim(home)
            new_launcher = {field: record[field] for field in FIELDS}
            if release.get("launcher") is True and registry.get("launcher") != new_launcher:
                _probe_launcher(target)
                previous = installer._read(registry_path)
                if previous is not None:
                    _write_bytes_atomic(installer._safe(home, "registry.previous.json"), previous)
                registry["launcher"] = new_launcher
            _json_write(registry_path, registry)
    return {"status": "installed", "kernel": record, "shim": str(shim), "path_entry": str(shim.parent)}


def _probe_launcher(target: Path) -> None:
    try:
        probe = subprocess.run(
            [sys.executable, "-B", "-c",
             "import sys; sys.path.pop(0); sys.path.insert(0, sys.argv[1]); from elantio.core.launcher import dispatch; "
             "from elantio.cli import _parser; _parser()",
             str(target / "src")],
            env={k: v for k, v in os.environ.items() if k.upper() != "PYTHONPATH"},
            capture_output=True, timeout=10,
        )
    except subprocess.TimeoutExpired as exc:
        raise ValueError("Launcher startup validation timed out. The previous launcher remains active.") from exc
    if probe.returncode:
        raise ValueError("Launcher startup validation failed. The previous launcher remains active.")



def _project_root(start: Path) -> Path:
    start = installer._absolute(start)
    for folder in (start, *start.parents):
        if any(os.path.lexists(folder / marker) for marker in (".elantio", ".verilantern", ".git")):
            return folder
    return start


def version_info(repo: Path) -> dict:
    repo = _project_root(repo)
    home = launcher_home()
    try:
        bootstrap = version("elantio")
    except PackageNotFoundError:
        bootstrap = "source checkout"
    result = {"launcher_version": os.environ.get("_ELANTIO_LAUNCHER_VERSION", bootstrap),
              "pool_path": str(home / "kernels"), "kernel": None, "schema_version": None}
    path, pin = read_project_pin(repo)
    if pin is not None:
        source = pin.get("source") or {}
        result["kernel"] = {
            "software_version": pin.get("software_version") or source.get("package_version"),
            "commit_sha": pin.get("commit_sha") or source.get("commit"),
        }
        result["schema_version"] = pin.get("schema_version", 1)
        try:
            resolve_project_kernel(repo)
            result["kernel"]["verified"] = True
        except (OSError, ValueError) as exc:
            result["kernel"].update(verified=False, diagnostic=str(exc))
    elif installer._safe(repo, ".verilantern/managed.yaml").is_file():
        result.update(schema_version=1, diagnostic="Legacy managed repository has no kernel pin")
    return result


def _dispatch_repo(command: str, arguments: list[str]) -> Path:
    target = None
    positional = None
    has_path = command in {"init", "status", "doctor"}
    if command == "workspace" and arguments[:1] in (["init"], ["status"], ["doctor"]):
        has_path = True
        arguments = arguments[1:]
    remaining = iter(arguments)
    for argument in remaining:
        if argument == "--":
            if has_path and positional is None:
                positional = next(remaining, None)
            break
        if argument.startswith("--repo="):
            target = argument.partition("=")[2]
        elif argument == "--repo":
            target = next(remaining, None)
            if target == "--":
                target = None
                break
        elif has_path and positional is None and not argument.startswith("-"):
            positional = argument
    if target is not None:
        return installer._absolute(target)
    return _project_root(installer._absolute(positional) if positional is not None else Path.cwd())


def dispatch() -> int:
    """稳定入口验证内核后，在显式执行命令时加载对应 CLI。"""
    try:
        command = sys.argv[1] if len(sys.argv) > 1 else ""
        home = launcher_home()
        registry = _registry(home)
        selected = None
        if command not in MANAGEMENT:
            repo = _dispatch_repo(command, sys.argv[2:])
            _, pin = read_project_pin(repo)
            # 旧版源码安装没有发行包摘要，继续使用启动器的兼容入口。
            if pin is not None and (
                type(pin.get("schema_version", 1)) is not int
                or pin.get("schema_version", 1) != 1
                or "digest_sha256" in pin
                or (pin.get("source") or {}).get("digest_sha256")
            ):
                selected = resolve_project_kernel(repo)
        if selected is None and registry.get("launcher"):
            pin = registry["launcher"]
            records = [record for record in registry["kernels"] if pin_matches(pin, record)]
            try:
                if len(records) != 1:
                    raise ValueError("Invalid launcher kernel pointer")
                selected = _verify(home, records[0])
                os.environ["_ELANTIO_LAUNCHER_VERSION"] = records[0]["software_version"]
            except (ValueError, OSError) as exc:
                print(f"elantio: recovering previous launcher ({exc})", file=sys.stderr)
                previous = installer._doc(installer._safe(home, "registry.previous.json")) or {}
                prior_pin = previous.get("launcher")
                if prior_pin:
                    for record in previous.get("kernels", []):
                        if pin_matches(prior_pin, record):
                            try:
                                selected = _verify(home, record)
                                os.environ["_ELANTIO_LAUNCHER_VERSION"] = record["software_version"]
                            except (OSError, ValueError):
                                pass
                            break
        if selected is None:
            from elantio.cli import main
            return main()
        # 子进程直接进入内核 CLI，避免再次经过公开启动入口。
        code = ("import sys; sys.path[0] = sys.argv.pop(1); "
                "from elantio.cli import main; raise SystemExit(main())")
        return subprocess.call(
            [sys.executable, "-EB", "-c", code, str(selected / "src"), *sys.argv[1:]],
            env={**os.environ, "_ELANTIO_DISPATCHED": "1"},
        )
    except (ValueError, OSError) as exc:
        print(f"elantio: {exc}", file=sys.stderr)
        return 2
