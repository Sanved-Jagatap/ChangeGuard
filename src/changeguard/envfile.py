"""Minimal, dependency-free `.env` loader used by the CLI and the API entry points.

Rules (kept deliberately small and safe):
- a variable that is ALREADY in the real environment is never overridden;
- only `KEY=VALUE` lines are read (an optional leading `export ` is allowed); comments and blank lines are skipped;
  matching surrounding quotes are removed; no variable expansion is performed;
- values are never logged or included in errors.
Library code (Settings, tests, benchmarks) does NOT call this, so importing changeguard has no side effects.
Entry points (the CLI and the API module) call `bootstrap_environment()` once, before building Settings."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

_LINE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*$")


@dataclass(frozen=True)
class EnvLoadReport:
    """What a `.env` load did. Holds variable NAMES and a path only, never values."""

    path: str | None  # absolute path of the file that was read; None if there was no such file
    applied: tuple[str, ...] = ()  # names set from the file
    shadowed: tuple[
        str, ...
    ] = ()  # names in the file that the real environment already set to a different value


def load_env_file_report(path: str | os.PathLike[str] = ".env") -> EnvLoadReport:
    """Load `path` into os.environ without overriding anything already set, and say what happened."""
    p = Path(path)
    if not p.is_file():
        return EnvLoadReport(path=None)
    applied: list[str] = []
    shadowed: list[str] = []
    for raw in p.read_text(encoding="utf-8-sig").splitlines():
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        m = _LINE.match(raw)
        if not m:
            continue
        key, value = m.group(1), m.group(2)
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        elif " #" in value:  # trailing comment on an unquoted value
            value = value.split(" #", 1)[0].rstrip()
        if key not in os.environ:
            os.environ[key] = value
            applied.append(key)
        elif os.environ[key] != value:
            shadowed.append(key)
    return EnvLoadReport(path=str(p.resolve()), applied=tuple(applied), shadowed=tuple(shadowed))


def load_env_file(path: str | os.PathLike[str] = ".env") -> list[str]:
    """Load `path` into os.environ. Returns the NAMES of the variables that were set (never their values)."""
    return list(load_env_file_report(path).applied)


def bootstrap_environment() -> EnvLoadReport:
    """The one place entry points load configuration: `$CG_ENV_FILE` if set, otherwise `./.env`.

    The real process environment always wins over the file; `report.shadowed` names what it overrode."""
    return load_env_file_report(os.environ.get("CG_ENV_FILE") or ".env")


def variable_source(name: str, report: EnvLoadReport) -> str:
    """Where the effective value of `name` came from: 'env_file', 'process_environment' or 'default'."""
    if name in report.applied:
        return "env_file"
    if name in os.environ:
        return "process_environment"
    return "default"
