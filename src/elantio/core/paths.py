"""产品路径与旧版元数据的只读发现。"""

import os
from pathlib import Path

METADATA_DIR = ".elantio"
LEGACY_METADATA_DIR = ".verilantern"
CONFIG_FILE = "elantio.toml"
LEGACY_CONFIG_FILE = "verilantern.toml"
ENV_PREFIX = "ELANTIO_"
LEGACY_ENV_PREFIX = "VERILANTERN_"
DEFAULT_CONFIG = b"version = 1\n\n[targets]\n"
MIGRATION_NOTICE = "Legacy .verilantern/ detected (read-only). Run the T03 migration to enable writes."


def metadata_dir(repo: Path) -> str:
    primary = repo / METADATA_DIR
    legacy = repo / LEGACY_METADATA_DIR
    has_primary_pin = (primary / "install.yaml").is_file()
    if os.path.lexists(legacy) and not has_primary_pin and (
        (legacy / "install.yaml").is_file()
        or (legacy / "managed.yaml").is_file()
        or (primary / "local" / "migration-backups").is_dir()
        or not (primary / "managed.yaml").is_file()
    ):
        return LEGACY_METADATA_DIR
    return METADATA_DIR


def read_relative(repo: Path, relative: str) -> str:
    if relative.startswith(f"{METADATA_DIR}/"):
        return metadata_dir(repo) + relative[len(METADATA_DIR):]
    return relative


def migration_notice(repo: Path) -> str | None:
    return MIGRATION_NOTICE if metadata_dir(repo) == LEGACY_METADATA_DIR else None


def require_writable(repo: Path) -> None:
    if notice := migration_notice(repo):
        raise ValueError(notice)


def environment_entry(name: str, *, legacy_read: bool = False) -> tuple[str, str | None]:
    if name.startswith(ENV_PREFIX):
        value = os.environ.get(name)
        if value is None and legacy_read:
            legacy = LEGACY_ENV_PREFIX + name[len(ENV_PREFIX):]
            return legacy, os.environ.get(legacy)
        return name, value
    if name.startswith(LEGACY_ENV_PREFIX) and not legacy_read:
        return name, None
    return name, os.environ.get(name)


def environment(name: str, *, legacy_read: bool = False) -> str | None:
    return environment_entry(name, legacy_read=legacy_read)[1]


def config_path(explicit: Path | None = None) -> Path:
    if explicit is not None:
        return explicit
    if value := environment("ELANTIO_CONFIG", legacy_read=True):
        return Path(value).expanduser()
    primary = Path(CONFIG_FILE)
    legacy = Path(LEGACY_CONFIG_FILE)
    return legacy if not os.path.lexists(primary) and legacy.is_file() else primary


def reject_legacy_write(path: Path) -> None:
    if any(part.casefold() == LEGACY_METADATA_DIR for part in path.parts):
        raise ValueError(MIGRATION_NOTICE)
