import os
import shlex
import sys
import time
from dataclasses import replace
from pathlib import Path

import pytest

from curtaincall import cli
from curtaincall.errors import ReleaseError
from curtaincall.ledger import PASS_LIFETIME_SECONDS, Pass, ledger_path
from curtaincall.models import ReleaseConfig, ReleaseRequest
from curtaincall.release import release
from curtaincall.run import run
from tests.helpers import commit, executable, git, passes, write_policy

pytestmark = pytest.mark.integration

NOW = 1_000_000.0


def marker_command(marker: Path) -> tuple[str, ...]:
    return (
        sys.executable,
        "-c",
        f"from pathlib import Path; Path({str(marker)!r}).write_text('ran')",
    )


def record(command: tuple[str, ...], start: Path, environment: dict[str, str]) -> None:
    assert run(command, start, environment, lambda: NOW) == 0


def release_at(
    root: Path,
    config: ReleaseConfig,
    environment: dict[str, str],
    now: float,
    *,
    dry_run: bool = False,
    recheck: bool = False,
) -> None:
    release(
        root,
        config,
        ReleaseRequest(version=None, dry_run=dry_run, yes=True, keep_pins=False, recheck=recheck),
        environment,
        prompt=None,
        clock=lambda: now,
    )


@pytest.fixture
def marker(repository: Path) -> Path:
    return repository.parent / "marker"


@pytest.fixture
def policy(config: ReleaseConfig, marker: Path) -> ReleaseConfig:
    return replace(config, preflight=(marker_command(marker),))


def test_recorded_pass_skips_the_preflight_command(
    repository: Path,
    policy: ReleaseConfig,
    marker: Path,
    git_environment: dict[str, str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    [check] = policy.preflight
    record(check, repository, git_environment)
    marker.unlink()
    capsys.readouterr()
    release_at(repository, policy, git_environment, NOW + 12 * 60)
    output = capsys.readouterr().out
    assert f"Skipping: {shlex.join(check)} (passed for this tree 12 min ago)" in output
    assert output.count("Changes: ") == 1
    assert marker.exists() is False
    assert git(repository, git_environment, "ls-remote", "--tags", "origin").endswith(
        "refs/tags/v0.1.0^{}"
    )


@pytest.mark.parametrize("reason", ["expired", "recheck", "new commit", "other directory"])
def test_preflight_runs_without_a_current_matching_pass(
    repository: Path,
    policy: ReleaseConfig,
    marker: Path,
    git_environment: dict[str, str],
    capsys: pytest.CaptureFixture[str],
    reason: str,
) -> None:
    [check] = policy.preflight
    start = repository
    if reason == "other directory":
        start = repository / "sub"
        commit(repository, git_environment, "chore: add sub", "sub/file.txt")
    record(check, start, git_environment)
    marker.unlink()
    if reason == "new commit":
        (repository / "tracked.txt").write_text("changed\n")
        git(repository, git_environment, "commit", "-am", "fix: more")
    now = NOW + PASS_LIFETIME_SECONDS if reason == "expired" else NOW + 60
    capsys.readouterr()
    release_at(repository, policy, git_environment, now, recheck=reason == "recheck")
    assert f"Checking: {shlex.join(check)}" in capsys.readouterr().out
    assert marker.read_text() == "ran"


def test_preflight_records_its_own_pass(
    repository: Path, policy: ReleaseConfig, git_environment: dict[str, str]
) -> None:
    tree = git(repository, git_environment, "rev-parse", "HEAD^{tree}")
    release_at(repository, policy, git_environment, NOW)
    assert passes(repository, git_environment) == (Pass(tree, policy.preflight[0], ".", NOW),)


def test_failed_preflight_records_nothing(
    repository: Path, config: ReleaseConfig, git_environment: dict[str, str]
) -> None:
    failing = (sys.executable, "-c", "raise SystemExit(3)")
    with pytest.raises(ReleaseError, match=r"failed \(3\)"):
        release_at(repository, replace(config, preflight=(failing,)), git_environment, NOW)
    assert ledger_path(repository, git_environment).exists() is False


def test_dry_run_lists_which_preflight_commands_would_run(
    repository: Path,
    policy: ReleaseConfig,
    marker: Path,
    git_environment: dict[str, str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    [recorded] = policy.preflight
    pending = (sys.executable, "-c", "raise SystemExit(1)")
    record(recorded, repository, git_environment)
    marker.unlink()
    capsys.readouterr()
    release_at(
        repository,
        replace(policy, preflight=(recorded, pending)),
        git_environment,
        NOW + 3 * 3600 + 5 * 60,
        dry_run=True,
    )
    lines = capsys.readouterr().out.splitlines()
    assert [line for line in lines if line.startswith("Would ")] == [
        f"Would skip: {shlex.join(recorded)} (passed for this tree 3 h 5 min ago)",
        f"Would check: {shlex.join(pending)}",
    ]
    assert marker.exists() is False


def test_release_push_does_not_run_the_pre_push_hook(
    repository: Path, config: ReleaseConfig, git_environment: dict[str, str]
) -> None:
    executable(repository / ".git/hooks/pre-push", "#!/bin/sh\nexit 1\n")
    release_at(repository, config, git_environment, NOW)
    assert "refs/tags/v0.1.0" in git(repository, git_environment, "ls-remote", "origin")


def test_commit_with_the_same_tree_keeps_the_pass(
    repository: Path,
    policy: ReleaseConfig,
    marker: Path,
    git_environment: dict[str, str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    [check] = policy.preflight
    record(check, repository, git_environment)
    marker.unlink()
    git(repository, git_environment, "commit", "--allow-empty", "-m", "fix: note")
    capsys.readouterr()
    release_at(repository, policy, git_environment, NOW + 60)
    assert f"Skipping: {shlex.join(check)} (passed for this tree 1 min ago)" in (
        capsys.readouterr().out
    )


def test_unwritable_record_warns_and_still_releases(
    repository: Path,
    policy: ReleaseConfig,
    git_environment: dict[str, str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    (repository / ".git" / "curtains").write_text("not a directory\n")
    release_at(repository, policy, git_environment, NOW)
    [check] = policy.preflight
    assert capsys.readouterr().err.startswith(f"Could not record the pass of {shlex.join(check)}: ")
    assert "refs/tags/v0.1.0" in git(repository, git_environment, "ls-remote", "origin")


def test_preflight_that_changes_the_tree_records_nothing(
    repository: Path, config: ReleaseConfig, git_environment: dict[str, str]
) -> None:
    writes = (sys.executable, "-c", "open('generated.txt', 'w').write('x')")
    with pytest.raises(ReleaseError, match="clean worktree"):
        release_at(repository, replace(config, preflight=(writes,)), git_environment, NOW)
    assert ledger_path(repository, git_environment).exists() is False


def test_failed_preflight_forgets_the_recorded_pass(
    repository: Path, config: ReleaseConfig, git_environment: dict[str, str]
) -> None:
    flag = repository.parent / "fail"
    check = (
        sys.executable,
        "-c",
        f"import pathlib, sys; sys.exit(pathlib.Path({str(flag)!r}).exists())",
    )
    record(check, repository, git_environment)
    flag.write_text("")
    with pytest.raises(ReleaseError, match=r"failed \(1\)"):
        release_at(
            repository, replace(config, preflight=(check,)), git_environment, NOW + 60, recheck=True
        )
    assert passes(repository, git_environment) == ()


def test_cli_recheck_runs_recorded_commands(
    repository: Path,
    marker: Path,
    git_environment: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    check = marker_command(marker)
    write_policy(repository, preflight=[list(check)])
    git(repository, git_environment, "add", "--", "scripts/release.json")
    git(repository, git_environment, "commit", "-m", "chore: configure")
    assert run(check, repository, git_environment, time.time) == 0
    marker.unlink()
    monkeypatch.setattr(os, "environ", git_environment)
    capsys.readouterr()
    assert cli.main(["--directory", str(repository), "--dry-run"]) == 0
    assert f"Would skip: {shlex.join(check)} (passed for this tree" in capsys.readouterr().out
    assert cli.main(["--directory", str(repository), "--dry-run", "--recheck"]) == 0
    assert f"Would check: {shlex.join(check)}" in capsys.readouterr().out


def test_passes_after_a_tree_change_are_not_recorded(
    repository: Path, config: ReleaseConfig, git_environment: dict[str, str]
) -> None:
    writes = (sys.executable, "-c", "open('generated.txt', 'w').write('x')")
    later = (sys.executable, "-c", "pass")
    with pytest.raises(ReleaseError, match="clean worktree"):
        release_at(repository, replace(config, preflight=(writes, later)), git_environment, NOW)
    assert ledger_path(repository, git_environment).exists() is False


def test_unforgettable_pass_is_reported_and_the_check_still_runs(
    repository: Path,
    policy: ReleaseConfig,
    marker: Path,
    git_environment: dict[str, str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    [check] = policy.preflight
    record(check, repository, git_environment)
    marker.unlink()
    ledger = ledger_path(repository, git_environment).parent
    ledger.chmod(0o500)
    try:
        release_at(repository, policy, git_environment, NOW + 60, recheck=True)
    finally:
        ledger.chmod(0o700)
    assert marker.read_text() == "ran"
    assert f"Could not forget the pass of {shlex.join(check)}: " in capsys.readouterr().err
