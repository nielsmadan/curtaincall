import json
import math
import os
import tempfile
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Final, NamedTuple

from curtaincall.git import changed_paths, git_command, resolve_revision
from curtaincall.models import Command

PASS_LIFETIME_SECONDS: Final = 4 * 60 * 60
ROOT_DIRECTORY: Final = "."


class PassKey(NamedTuple):
    tree: str
    command: Command
    directory: str


@dataclass(frozen=True, slots=True)
class Pass:
    tree: str
    command: Command
    directory: str
    passed_at: float

    @property
    def key(self) -> PassKey:
        return PassKey(tree=self.tree, command=self.command, directory=self.directory)


def ledger_path(root: Path, environment: Mapping[str, str]) -> Path:
    common = git_command(root, ("rev-parse", "--git-common-dir"), environment).removesuffix("\n")
    return (root / common).resolve() / "curtains" / "passes.jsonl"


def tree_if_clean(root: Path, environment: Mapping[str, str]) -> str | None:
    if changed_paths(root, environment):
        return None
    return resolve_revision(root, "HEAD^{tree}", environment)


def _timestamp(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    try:
        timestamp = float(value)
    except OverflowError:
        return None
    return timestamp if math.isfinite(timestamp) else None


def _parse(line: str) -> Pass | None:
    try:
        entry = json.loads(line)
    except (ValueError, RecursionError):
        return None
    if not isinstance(entry, dict):
        return None
    tree, command, directory = entry.get("tree"), entry.get("command"), entry.get("directory")
    passed_at = _timestamp(entry.get("passed_at"))
    if (
        not isinstance(tree, str)
        or not isinstance(command, list)
        or not command
        or not all(isinstance(part, str) for part in command)
        or not isinstance(directory, str)
        or passed_at is None
    ):
        return None
    return Pass(tree, tuple(command), directory, passed_at)


def parse_passes(text: str) -> tuple[Pass, ...]:
    return tuple(entry for entry in map(_parse, text.splitlines()) if entry is not None)


def _expired(entry: Pass, now: float) -> bool:
    return now - entry.passed_at >= PASS_LIFETIME_SECONDS


def last_passed_at(passes: Iterable[Pass], key: PassKey, now: float) -> float | None:
    return max(
        (
            entry.passed_at
            for entry in passes
            if entry.key == key and entry.passed_at <= now and not _expired(entry, now)
        ),
        default=None,
    )


def _without(passes: Iterable[Pass], key: PassKey, now: float) -> tuple[Pass, ...]:
    return tuple(entry for entry in passes if entry.key != key and not _expired(entry, now))


def with_pass(passes: Iterable[Pass], new: Pass, now: float) -> tuple[Pass, ...]:
    return (*_without(passes, new.key, now), new)


def read_passes(path: Path) -> tuple[Pass, ...]:
    try:
        return parse_passes(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError):
        return ()


def _serialize(entry: Pass) -> str:
    return json.dumps(
        {
            "tree": entry.tree,
            "command": list(entry.command),
            "directory": entry.directory,
            "passed_at": entry.passed_at,
        }
    )


def _write(path: Path, passes: Iterable[Pass]) -> None:
    content = "".join(f"{_serialize(entry)}\n" for entry in passes)
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=".passes-", suffix=".tmp")
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(content)
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def record_pass(path: Path, new: Pass, now: float) -> str | None:
    try:
        _write(path, with_pass(read_passes(path), new, now))
    except OSError as error:
        return str(error)
    return None


def forget_pass(path: Path, key: PassKey, now: float) -> str | None:
    passes = read_passes(path)
    if not any(entry.key == key for entry in passes):
        return None
    try:
        _write(path, _without(passes, key, now))
    except OSError as error:
        return str(error)
    return None
