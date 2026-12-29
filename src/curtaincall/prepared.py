import fcntl
import hashlib
import json
import os
import re
import tempfile
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Final

from curtaincall.errors import ReleaseError
from curtaincall.git import OBJECT_ID, git_command
from curtaincall.models import PreparedRelease

SCHEMA_VERSION: Final = 1
ORIGIN_DIGEST: Final = re.compile(r"sha256:[0-9a-f]{64}")


def origin_digest(origin: str) -> str:
    return f"sha256:{hashlib.sha256(origin.encode('utf-8')).hexdigest()}"


def prepared_path(root: Path, environment: Mapping[str, str]) -> Path:
    common = git_command(root, ("rev-parse", "--git-common-dir"), environment).removesuffix("\n")
    return (root / common).resolve() / "curtains" / "prepared.json"


def policy_key(root: Path, config_path: Path) -> str:
    return config_path.resolve().relative_to(root.resolve()).as_posix()


def _require_str(entry: dict[str, object], key: str) -> str:
    value = entry.get(key)
    if not isinstance(value, str) or not value:
        raise ReleaseError(f"Prepared release record has invalid {key!r}.")
    return value


def _require_optional_str(entry: dict[str, object], key: str) -> str | None:
    value = entry.get(key)
    if value is not None and (not isinstance(value, str) or not value):
        raise ReleaseError(f"Prepared release record has invalid {key!r}.")
    return value


def _require_oid(entry: dict[str, object], key: str) -> str:
    value = _require_str(entry, key)
    if OBJECT_ID.fullmatch(value) is None:
        raise ReleaseError(f"Prepared release record has invalid object ID for {key!r}.")
    return value


def _require_optional_oid(entry: dict[str, object], key: str) -> str | None:
    value = _require_optional_str(entry, key)
    if value is not None and OBJECT_ID.fullmatch(value) is None:
        raise ReleaseError(f"Prepared release record has invalid object ID for {key!r}.")
    return value


def _require_bool(entry: dict[str, object], key: str) -> bool:
    value = entry.get(key)
    if type(value) is not bool:
        raise ReleaseError(f"Prepared release record has invalid {key!r}.")
    return value


def _require_digest(entry: dict[str, object], key: str) -> str:
    value = _require_str(entry, key)
    if ORIGIN_DIGEST.fullmatch(value) is None:
        raise ReleaseError(f"Prepared release record has invalid digest for {key!r}.")
    return value


def _parse_entry(raw: object) -> PreparedRelease:
    if not isinstance(raw, dict):
        raise ReleaseError("Prepared release store contains a non-object entry.")
    latest_tag = _require_optional_str(raw, "latest_tag")
    latest_commit = _require_optional_oid(raw, "latest_commit")
    if (latest_tag is None) != (latest_commit is None):
        raise ReleaseError("Prepared release record has mismatched latest tag and commit.")
    return PreparedRelease(
        tag=_require_str(raw, "tag"),
        version=_require_str(raw, "version"),
        policy=_require_str(raw, "policy"),
        branch=_require_str(raw, "branch"),
        candidate_branch=_require_str(raw, "candidate_branch"),
        origin_digest=_require_digest(raw, "origin_digest"),
        repository=_require_optional_str(raw, "repository"),
        sign=_require_bool(raw, "sign"),
        reviewed_branch_tip=_require_oid(raw, "reviewed_branch_tip"),
        prepared_commit=_require_oid(raw, "prepared_commit"),
        prepared_tree=_require_oid(raw, "prepared_tree"),
        latest_tag=latest_tag,
        latest_commit=latest_commit,
        prepared_at=_require_str(raw, "prepared_at"),
    )


def parse_prepared(text: str) -> tuple[PreparedRelease, ...]:
    try:
        raw: object = json.loads(text)
    except (ValueError, RecursionError) as error:
        raise ReleaseError(f"Cannot parse prepared release store: {error}") from error
    if not isinstance(raw, dict):
        raise ReleaseError("Prepared release store has an unsupported or invalid schema.")
    schema = raw.get("schema")
    if type(schema) is not int or schema != SCHEMA_VERSION:
        raise ReleaseError("Prepared release store has an unsupported or invalid schema.")
    items = raw.get("releases")
    if not isinstance(items, list):
        raise ReleaseError("Prepared release store has an invalid releases list.")
    records = tuple(_parse_entry(item) for item in items)
    seen: set[tuple[str, str]] = set()
    for record in records:
        key = (record.policy, record.tag)
        if key in seen:
            raise ReleaseError(
                f"Prepared release store contains duplicate entries for {record.tag} ({record.policy})."
            )
        seen.add(key)
    return records


def read_prepared(path: Path) -> tuple[PreparedRelease, ...]:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return ()
    except (OSError, UnicodeDecodeError) as error:
        raise ReleaseError(f"Cannot read prepared release store {path}: {error}") from error
    return parse_prepared(text)


def _serialize(record: PreparedRelease) -> dict[str, object]:
    return {
        "tag": record.tag,
        "version": record.version,
        "policy": record.policy,
        "branch": record.branch,
        "candidate_branch": record.candidate_branch,
        "origin_digest": record.origin_digest,
        "repository": record.repository,
        "sign": record.sign,
        "reviewed_branch_tip": record.reviewed_branch_tip,
        "prepared_commit": record.prepared_commit,
        "prepared_tree": record.prepared_tree,
        "latest_tag": record.latest_tag,
        "latest_commit": record.latest_commit,
        "prepared_at": record.prepared_at,
    }


@contextmanager
def _store_lock(path: Path) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.parent / ".prepared.lock"
    with lock_path.open("a+", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _write(path: Path, records: Iterable[PreparedRelease]) -> None:
    payload = {"schema": SCHEMA_VERSION, "releases": [_serialize(record) for record in records]}
    content = json.dumps(payload, indent=2) + "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=".prepared-", suffix=".tmp")
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(content)
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def save_prepared(path: Path, record: PreparedRelease) -> None:
    try:
        with _store_lock(path):
            existing = read_prepared(path)
            updated = [
                item
                for item in existing
                if not (item.policy == record.policy and item.tag == record.tag)
            ]
            updated.append(record)
            _write(path, updated)
    except OSError as error:
        raise ReleaseError(f"Cannot save prepared release record {path}: {error}") from error


def find_prepared(path: Path, *, policy: str, tag: str) -> PreparedRelease | None:
    return next(
        (item for item in read_prepared(path) if item.policy == policy and item.tag == tag),
        None,
    )


def remove_prepared(path: Path, *, policy: str, tag: str) -> str | None:
    try:
        with _store_lock(path):
            existing = read_prepared(path)
            remaining = [
                item for item in existing if not (item.policy == policy and item.tag == tag)
            ]
            if len(remaining) == len(existing):
                return None
            _write(path, remaining)
    except (ReleaseError, OSError) as error:
        return str(error)
    return None
