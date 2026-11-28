import json
from pathlib import Path

import pytest

from curtaincall.ledger import (
    PASS_LIFETIME_SECONDS,
    Pass,
    PassKey,
    forget_pass,
    last_passed_at,
    parse_passes,
    read_passes,
    record_pass,
    with_pass,
)
from curtaincall.preflight import describe_age

TREE = "a" * 40
OTHER_TREE = "b" * 40
CHECK = ("just", "check")
KEY = PassKey(tree=TREE, command=CHECK, directory=".")
NOW = 1_000_000.0


def entry(
    *,
    tree: str = TREE,
    command: tuple[str, ...] = CHECK,
    directory: str = ".",
    passed_at: float = NOW,
) -> Pass:
    return Pass(tree, command, directory, passed_at)


def line(**fields: object) -> str:
    return json.dumps(
        {"tree": TREE, "command": list(CHECK), "directory": ".", "passed_at": NOW, **fields}
    )


def test_parse_passes_keeps_valid_lines_among_corrupt_ones() -> None:
    text = "\n".join(
        [
            "not json",
            "[1, 2]",
            line(tree=1),
            line(command=[]),
            line(command=["just", 3]),
            line(directory=None),
            line(passed_at=True),
            line(passed_at="now"),
            line(passed_at=int(NOW)),
            line(directory="sub"),
        ]
    )
    assert parse_passes(text) == (entry(), entry(directory="sub"))


@pytest.mark.parametrize(
    "timestamp",
    ["1" + "0" * 400, "9" * 5000, "1e999", "NaN", "Infinity", "[" * 100_000],
)
def test_parse_passes_skips_unusable_timestamps(timestamp: str) -> None:
    corrupt = line().replace(f'"passed_at": {NOW}', f'"passed_at": {timestamp}')
    assert parse_passes(f"{corrupt}\n{line(directory='sub')}") == (entry(directory="sub"),)


@pytest.mark.parametrize(
    "candidate",
    [
        entry(tree=OTHER_TREE),
        entry(command=("just", "test")),
        entry(directory="sub"),
        entry(passed_at=NOW - PASS_LIFETIME_SECONDS),
        entry(passed_at=NOW + 1),
    ],
)
def test_last_passed_at_requires_same_key_within_lifetime(candidate: Pass) -> None:
    assert last_passed_at([candidate, entry(passed_at=NOW - 60)], KEY, NOW) == NOW - 60


@pytest.mark.parametrize("passed_at", [NOW, NOW - PASS_LIFETIME_SECONDS + 1])
def test_last_passed_at_accepts_both_ends_of_the_lifetime(passed_at: float) -> None:
    assert last_passed_at([entry(passed_at=passed_at)], KEY, NOW) == passed_at


def test_last_passed_at_picks_the_newest_match() -> None:
    passes = [entry(passed_at=NOW - 300), entry(passed_at=NOW - 30), entry(passed_at=NOW - 90)]
    assert last_passed_at(passes, KEY, NOW) == NOW - 30


def test_with_pass_drops_expired_entries_and_replaces_the_same_key() -> None:
    kept = entry(tree=OTHER_TREE, passed_at=NOW - 60)
    later = entry(directory="sub", passed_at=NOW + 30)
    expired = entry(tree=OTHER_TREE, directory="sub", passed_at=NOW - PASS_LIFETIME_SECONDS)
    new = entry(passed_at=NOW)
    passes = [expired, entry(passed_at=NOW - 120), kept, later]
    assert with_pass(passes, new, NOW) == (kept, later, new)


def test_record_pass_creates_the_directory_and_round_trips(tmp_path: Path) -> None:
    path = tmp_path / "curtains" / "passes.jsonl"
    first = entry(passed_at=NOW - 60)
    second = entry(tree=OTHER_TREE)
    assert record_pass(path, first, NOW - 60) is None
    assert record_pass(path, second, NOW) is None
    assert read_passes(path) == (first, second)
    assert [item.name for item in path.parent.iterdir()] == ["passes.jsonl"]


def test_record_pass_reports_a_write_failure(tmp_path: Path) -> None:
    (tmp_path / "curtains").write_text("not a directory\n")
    reason = record_pass(tmp_path / "curtains" / "passes.jsonl", entry(), NOW)
    assert reason is not None
    assert "curtains" in reason


def test_record_pass_replaces_a_corrupt_ledger(tmp_path: Path) -> None:
    path = tmp_path / "passes.jsonl"
    path.write_bytes(b"\xff\xfe garbage\n")
    assert record_pass(path, entry(), NOW) is None
    assert read_passes(path) == (entry(),)


def test_forget_pass_removes_only_that_key(tmp_path: Path) -> None:
    path = tmp_path / "passes.jsonl"
    other = entry(tree=OTHER_TREE)
    record_pass(path, entry(), NOW)
    record_pass(path, other, NOW)
    assert forget_pass(path, KEY, NOW) is None
    assert read_passes(path) == (other,)


def test_forget_pass_without_a_ledger_leaves_none(tmp_path: Path) -> None:
    assert forget_pass(tmp_path / "passes.jsonl", KEY, NOW) is None
    assert list(tmp_path.iterdir()) == []


def test_forget_pass_reports_a_write_failure(tmp_path: Path) -> None:
    path = tmp_path / "curtains" / "passes.jsonl"
    record_pass(path, entry(), NOW)
    path.parent.chmod(0o500)
    try:
        reason = forget_pass(path, KEY, NOW)
    finally:
        path.parent.chmod(0o700)
    assert reason is not None
    assert "Permission denied" in reason
    assert read_passes(path) == (entry(),)


def test_read_passes_of_a_missing_ledger_is_empty(tmp_path: Path) -> None:
    assert read_passes(tmp_path / "missing.jsonl") == ()


@pytest.mark.parametrize(
    "seconds, text",
    [
        (0, "under a minute ago"),
        (59.9, "under a minute ago"),
        (60, "1 min ago"),
        (59 * 60 + 59, "59 min ago"),
        (3600, "1 h 0 min ago"),
        (3 * 3600 + 25 * 60, "3 h 25 min ago"),
    ],
)
def test_describe_age(seconds: float, text: str) -> None:
    assert describe_age(seconds) == text
