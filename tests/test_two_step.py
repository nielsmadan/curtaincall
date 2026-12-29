import json
import subprocess
import sys
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import pytest

from curtaincall import finalize as finalize_module
from curtaincall.config import load_config
from curtaincall.errors import ReleaseError
from curtaincall.finalize import finalize_release
from curtaincall.git import git_command
from curtaincall.models import (
    FinalizeRequest,
    PreparedRelease,
    ReleaseConfig,
    ReleaseRequest,
)
from curtaincall.prepared import (
    find_prepared,
    origin_digest,
    parse_prepared,
    prepared_path,
    read_prepared,
    remove_prepared,
    save_prepared,
)
from curtaincall.push import Release, push_tag
from curtaincall.release import create_tag, prepare_release, release
from tests.helpers import (
    NEW_CHANGELOG,
    commit,
    commit_changelog,
    executable,
    git,
    tag,
    write_policy,
)
from tests.test_release import signing_key

pytestmark = pytest.mark.integration

_FAKE_OID = "a" * 40
_OTHER_OID = "b" * 40
_THIRD_OID = "c" * 40


def _invoke(
    directory: Path, environment: dict[str, str], *arguments: str
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        (sys.executable, "-m", "curtaincall", *arguments),
        cwd=directory,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )


def _remote_refs(root: Path, environment: dict[str, str]) -> dict[str, str]:
    output = git_command(root, ("ls-remote", "origin"), environment)
    return {
        ref: oid for oid, _, ref in (line.partition("\t") for line in output.splitlines() if line)
    }


def _install_branch_protection_hook(remote: Path, branch: str = "main") -> None:
    hook = remote / "hooks" / "pre-receive"
    executable(
        hook,
        "#!/bin/sh\n"
        "while read old new ref; do\n"
        f'  if [ "$ref" = "refs/heads/{branch}" ]; then\n'
        f'    echo "remote: direct pushes to {branch} are forbidden" >&2\n'
        "    exit 1\n"
        "  fi\n"
        "done\n",
    )


def _server_side_squash_merge(
    remote: Path,
    candidate_commit: str,
    environment: dict[str, str],
    *,
    branch: str = "main",
    message: str = "chore: release squash merge (#1)",
) -> str:
    parent = git(remote, environment, "rev-parse", f"refs/heads/{branch}")
    tree = git(remote, environment, "rev-parse", f"{candidate_commit}^{{tree}}")
    merged = git(
        remote,
        environment,
        "-c",
        "user.name=Server Merger",
        "-c",
        "user.email=merger@example.invalid",
        "commit-tree",
        "-p",
        parent,
        "-m",
        message,
        tree,
    )
    git(remote, environment, "update-ref", f"refs/heads/{branch}", merged, parent)
    return merged


def _server_side_commit(
    remote: Path,
    environment: dict[str, str],
    *,
    branch: str = "main",
    filename: str = "later.txt",
    content: str = "unrelated later work\n",
    message: str = "docs: unrelated follow-up",
) -> str:
    work = remote.parent / "server-work"
    if not work.exists():
        git(remote.parent, environment, "clone", str(remote), str(work))
        git(work, environment, "config", "user.name", "Server Merger")
        git(work, environment, "config", "user.email", "merger@example.invalid")
        git(work, environment, "config", "commit.gpgsign", "false")
    git(work, environment, "fetch", "origin", branch)
    git(work, environment, "checkout", "-B", branch, f"origin/{branch}")
    (work / filename).write_text(content)
    git(work, environment, "add", "--", filename)
    git(work, environment, "commit", "-m", message)
    new_commit = git(work, environment, "rev-parse", "HEAD")
    git(remote, environment, "fetch", str(work), f"{new_commit}:refs/heads/{branch}")
    return new_commit


def _sample_record(
    *,
    tag_name: str = "v0.1.0",
    policy: str = "scripts/release.json",
    origin: str = "https://user:secret@example.invalid/repo.git",
) -> PreparedRelease:
    return PreparedRelease(
        tag=tag_name,
        version=tag_name.removeprefix("v"),
        policy=policy,
        branch="main",
        candidate_branch=f"release/{tag_name}",
        origin_digest=origin_digest(origin),
        repository=None,
        sign=False,
        reviewed_branch_tip=_FAKE_OID,
        prepared_commit=_OTHER_OID,
        prepared_tree=_THIRD_OID,
        latest_tag=None,
        latest_commit=None,
        prepared_at="2026-12-29T00:00:00Z",
    )


def test_prepared_store_round_trip_and_redacts_origin(tmp_path: Path) -> None:
    store = tmp_path / "curtains" / "prepared.json"
    assert read_prepared(store) == ()
    origin_url = "https://user:example-userinfo@example.invalid/org/repo.git"
    first = _sample_record(tag_name="v0.1.0", origin=origin_url)
    second = _sample_record(tag_name="v0.2.0", policy="pkg/release.json", origin=origin_url)
    save_prepared(store, first)
    save_prepared(store, second)

    raw_text = store.read_text(encoding="utf-8")
    assert "example-userinfo" not in raw_text
    assert origin_url not in raw_text
    assert origin_digest(origin_url) in raw_text

    assert find_prepared(store, policy="scripts/release.json", tag="v0.1.0") == first
    assert find_prepared(store, policy="pkg/release.json", tag="v0.2.0") == second

    replaced = replace(first, prepared_commit=_THIRD_OID)
    save_prepared(store, replaced)
    assert find_prepared(store, policy="scripts/release.json", tag="v0.1.0") == replaced
    assert len(read_prepared(store)) == 2

    assert remove_prepared(store, policy="scripts/release.json", tag="v0.1.0") is None
    assert find_prepared(store, policy="scripts/release.json", tag="v0.1.0") is None
    assert len(read_prepared(store)) == 1
    assert remove_prepared(store, policy="scripts/release.json", tag="v0.1.0") is None


@pytest.mark.parametrize(
    "payload",
    [
        "not json",
        json.dumps({"schema": True, "releases": []}),
        json.dumps({"schema": 999, "releases": []}),
        json.dumps({"schema": 1, "releases": "bad"}),
        json.dumps({"schema": 1, "releases": ["not-an-object"]}),
        json.dumps(
            {
                "schema": 1,
                "releases": [
                    {
                        "tag": "v0.1.0",
                        "version": "0.1.0",
                        "policy": "scripts/release.json",
                        "branch": "main",
                        "candidate_branch": "release/v0.1.0",
                        "origin_digest": origin_digest("https://example.invalid/repo.git"),
                        "repository": None,
                        "sign": False,
                        "reviewed_branch_tip": _FAKE_OID,
                        "prepared_commit": _OTHER_OID,
                        "prepared_tree": _THIRD_OID,
                        "latest_tag": None,
                        "latest_commit": None,
                        "prepared_at": "2026-12-29T00:00:00Z",
                    },
                    {
                        "tag": "v0.1.0",
                        "version": "0.1.0",
                        "policy": "scripts/release.json",
                        "branch": "main",
                        "candidate_branch": "release/v0.1.0",
                        "origin_digest": origin_digest("https://example.invalid/repo.git"),
                        "repository": None,
                        "sign": False,
                        "reviewed_branch_tip": _FAKE_OID,
                        "prepared_commit": _OTHER_OID,
                        "prepared_tree": _THIRD_OID,
                        "latest_tag": None,
                        "latest_commit": None,
                        "prepared_at": "2026-12-29T00:00:00Z",
                    },
                ],
            }
        ),
        json.dumps(
            {
                "schema": 1,
                "releases": [
                    {
                        "tag": "v0.1.0",
                        "version": "0.1.0",
                        "policy": "scripts/release.json",
                        "branch": "main",
                        "candidate_branch": "release/v0.1.0",
                        "origin_digest": "not-a-digest",
                        "repository": None,
                        "reviewed_branch_tip": _FAKE_OID,
                        "prepared_commit": _OTHER_OID,
                        "prepared_tree": _THIRD_OID,
                        "latest_tag": None,
                        "latest_commit": None,
                        "prepared_at": "2026-12-29T00:00:00Z",
                    }
                ],
            }
        ),
        json.dumps(
            {
                "schema": 1,
                "releases": [
                    {
                        "tag": "v0.1.0",
                        "version": "0.1.0",
                        "policy": "scripts/release.json",
                        "branch": "main",
                        "candidate_branch": "release/v0.1.0",
                        "origin_digest": origin_digest("https://example.invalid/repo.git"),
                        "repository": None,
                        "reviewed_branch_tip": _FAKE_OID,
                        "prepared_commit": _OTHER_OID,
                        "prepared_tree": _THIRD_OID,
                        "latest_tag": "v0.0.1",
                        "latest_commit": None,
                        "prepared_at": "2026-12-29T00:00:00Z",
                    }
                ],
            }
        ),
        json.dumps(
            {
                "schema": 1,
                "releases": [
                    {
                        "tag": "v0.1.0",
                        "version": "0.1.0",
                        "policy": "scripts/release.json",
                        "branch": "main",
                        "candidate_branch": "release/v0.1.0",
                        "origin_digest": origin_digest("https://example.invalid/repo.git"),
                        "repository": None,
                        "sign": 1,
                        "reviewed_branch_tip": _FAKE_OID,
                        "prepared_commit": _OTHER_OID,
                        "prepared_tree": _THIRD_OID,
                        "latest_tag": None,
                        "latest_commit": None,
                        "prepared_at": "2026-12-29T00:00:00Z",
                    }
                ],
            }
        ),
    ],
)
def test_parse_prepared_rejects_invalid_store(payload: str) -> None:
    with pytest.raises(ReleaseError):
        parse_prepared(payload)


def test_cli_help_lists_prepare_and_finalize(
    tmp_path: Path, git_environment: dict[str, str]
) -> None:
    top = _invoke(tmp_path, git_environment, "--help")
    assert top.returncode == 0
    assert "prepare" in top.stdout
    assert "finalize" in top.stdout

    prep = _invoke(tmp_path, git_environment, "prepare", "--help")
    assert prep.returncode == 0
    assert "candidate branch" in prep.stdout

    fin = _invoke(tmp_path, git_environment, "finalize", "--help")
    assert fin.returncode == 0
    assert "TAG" in fin.stdout
    assert "COMMIT" in fin.stdout
    assert "--prepared" in fin.stdout


def test_protected_branch_cli_end_to_end_with_squash_and_later_commit(
    repository: Path, tmp_path: Path, git_environment: dict[str, str]
) -> None:
    remote = repository.parent / "remote.git"
    preflight_marker = tmp_path / "preflight.ran"
    stage_check_marker = tmp_path / "stage-check.ran"
    commit_changelog(repository, git_environment, NEW_CHANGELOG, "docs: add changelog")
    write_policy(
        repository,
        name="Protected App",
        changelog="CHANGELOG.md",
        preflight=[
            [
                sys.executable,
                "-c",
                f"from pathlib import Path; Path({str(preflight_marker)!r}).write_text('ok')",
            ]
        ],
        stages=[
            {
                "files": ["tracked.txt"],
                "commands": [
                    [
                        sys.executable,
                        "-c",
                        "from pathlib import Path; Path('tracked.txt').write_text('{version}\\n')",
                    ]
                ],
                "checks": [
                    [
                        sys.executable,
                        "-c",
                        f"from pathlib import Path; Path({str(stage_check_marker)!r}).write_text('{{version}}')",
                    ]
                ],
                "message": "chore: prepare release {version}",
            }
        ],
    )
    git(repository, git_environment, "add", "--", "scripts/release.json")
    git(repository, git_environment, "commit", "-m", "chore: configure release")
    git(repository, git_environment, "push", "origin", "HEAD:refs/heads/main")
    _install_branch_protection_hook(remote)

    # Ordinary direct release is rejected atomically by branch protection.
    direct = _invoke(repository, git_environment, "--yes")
    assert direct.returncode == 1
    assert "refs/tags/v0.1.0" not in _remote_refs(repository, git_environment)
    git(repository, git_environment, "tag", "-d", "v0.1.0")
    git(repository, git_environment, "reset", "--hard", "origin/main")
    preflight_marker.unlink(missing_ok=True)
    stage_check_marker.unlink(missing_ok=True)

    # Create candidate branch and run two-step prepare (--recheck so preflight runs freshly).
    git(repository, git_environment, "checkout", "-b", "release/v0.1.0")
    refs_before_prepare = _remote_refs(repository, git_environment)
    prep = _invoke(repository, git_environment, "prepare", "--yes", "--recheck")
    assert prep.returncode == 0, prep.stderr
    assert preflight_marker.read_text() == "ok"
    assert stage_check_marker.read_text() == "0.1.0"
    assert "Prepared v0.1.0 on branch release/v0.1.0" in prep.stdout
    assert "No tag was created and nothing was pushed." in prep.stdout
    assert "curtains finalize v0.1.0 <MERGED_COMMIT_SHA>" in prep.stdout
    assert git(repository, git_environment, "tag", "--list") == ""
    assert _remote_refs(repository, git_environment) == refs_before_prepare
    assert "## 0.1.0 -" in (repository / "CHANGELOG.md").read_text()
    assert (repository / "tracked.txt").read_text() == "0.1.0\n"

    # Push candidate branch (allowed), simulate squash merge on origin/main (new SHA, same tree),
    # then land an unrelated later commit on origin/main.
    prepared_commit = git(repository, git_environment, "rev-parse", "HEAD")
    git(repository, git_environment, "push", "origin", "HEAD:refs/heads/release/v0.1.0")
    merged_sha = _server_side_squash_merge(remote, prepared_commit, git_environment)
    assert merged_sha != prepared_commit
    later_tip = _server_side_commit(remote, git_environment)
    assert later_tip != merged_sha

    refs_before_finalize = _remote_refs(repository, git_environment)
    assert refs_before_finalize["refs/heads/main"] == later_tip

    # Finalize with explicit merged SHA (while HEAD is still on candidate branch).
    fin = _invoke(repository, git_environment, "finalize", "v0.1.0", merged_sha, "--yes")
    assert fin.returncode == 0, fin.stderr
    assert f"Pushed v0.1.0 at {merged_sha}." in fin.stdout

    refs_after_finalize = _remote_refs(repository, git_environment)
    assert set(refs_after_finalize) - set(refs_before_finalize) == {
        "refs/tags/v0.1.0",
        "refs/tags/v0.1.0^{}",
    }
    for ref, oid in refs_before_finalize.items():
        assert refs_after_finalize[ref] == oid
    assert refs_after_finalize["refs/tags/v0.1.0^{}"] == merged_sha
    assert refs_after_finalize["refs/tags/v0.1.0"] != merged_sha  # annotated tag object
    assert (
        find_prepared(
            prepared_path(repository, git_environment),
            policy="scripts/release.json",
            tag="v0.1.0",
        )
        is None
    )


def test_prepare_rejects_invalid_states_and_dry_run_is_read_only(
    repository: Path, tmp_path: Path, git_environment: dict[str, str]
) -> None:
    preflight_marker = tmp_path / "dry-preflight.ran"
    stage_marker = tmp_path / "dry-stage.ran"
    write_policy(
        repository,
        name="Example",
        changelog="CHANGELOG.md",
        preflight=[
            [
                sys.executable,
                "-c",
                f"from pathlib import Path; Path({str(preflight_marker)!r}).touch()",
            ]
        ],
        stages=[
            {
                "files": ["tracked.txt"],
                "commands": [
                    [
                        sys.executable,
                        "-c",
                        f"from pathlib import Path; Path({str(stage_marker)!r}).touch(); Path('tracked.txt').write_text('{{version}}\\n')",
                    ]
                ],
                "message": "chore: prepare {version}",
            }
        ],
    )
    git(repository, git_environment, "add", "--", "scripts/release.json")
    git(repository, git_environment, "commit", "-m", "chore: policy")
    git(repository, git_environment, "push", "origin", "HEAD:refs/heads/main")

    # Running on config.branch is rejected.
    on_main = _invoke(repository, git_environment, "prepare", "--yes")
    assert on_main.returncode == 1
    assert "candidate branch other than main" in on_main.stderr

    # Detached HEAD is rejected.
    head_sha = git(repository, git_environment, "rev-parse", "HEAD")
    git(repository, git_environment, "checkout", "--detach", head_sha)
    detached = _invoke(repository, git_environment, "prepare", "--yes")
    assert detached.returncode == 1
    assert "HEAD is detached" in detached.stderr

    # Dirty worktree is rejected.
    git(repository, git_environment, "checkout", "-b", "release/v0.1.0")
    (repository / "untracked.txt").write_text("dirty\n")
    dirty = _invoke(repository, git_environment, "prepare", "--yes")
    assert dirty.returncode == 1
    assert "clean worktree" in dirty.stderr
    (repository / "untracked.txt").unlink()

    # Dry-run with preflight, stages, and changelog is strictly read-only.
    head_before = git(repository, git_environment, "rev-parse", "HEAD")
    refs_before = _remote_refs(repository, git_environment)
    dry = _invoke(repository, git_environment, "prepare", "--dry-run")
    assert dry.returncode == 0, dry.stderr
    assert "prepare creates no tag and never pushes" in dry.stdout
    assert not preflight_marker.exists()
    assert not stage_marker.exists()
    assert not (repository / "CHANGELOG.md").exists()
    assert git(repository, git_environment, "rev-parse", "HEAD") == head_before
    assert git(repository, git_environment, "status", "--porcelain") == ""
    assert not prepared_path(repository, git_environment).exists()
    assert git(repository, git_environment, "tag", "--list") == ""
    assert _remote_refs(repository, git_environment) == refs_before


def test_prepare_unattended_no_bump_exits_3(
    repository: Path, git_environment: dict[str, str]
) -> None:
    write_policy(repository, name="Example")
    git(repository, git_environment, "add", "--", "scripts/release.json")
    git(repository, git_environment, "commit", "-m", "chore: policy")
    git(repository, git_environment, "push", "origin", "HEAD:refs/heads/main")
    tag(repository, git_environment, "v0.1.0")
    commit(repository, git_environment, "chore: internal cleanup")
    git(repository, git_environment, "push", "origin", "HEAD:refs/heads/main")
    git(repository, git_environment, "checkout", "-b", "release/next")

    result = _invoke(repository, git_environment, "prepare", "--yes")
    assert result.returncode == 3
    assert "No automatic release" in result.stdout


def _setup_prepared_candidate(
    repository: Path,
    git_environment: dict[str, str],
    *,
    policy_kwargs: dict[str, object] | None = None,
    candidate_branch: str = "release/v0.1.0",
) -> tuple[Path, ReleaseConfig, PreparedRelease]:
    policy_path = write_policy(
        repository,
        name="Example",
        stages=[
            {
                "files": ["tracked.txt"],
                "commands": [
                    [
                        sys.executable,
                        "-c",
                        "from pathlib import Path; Path('tracked.txt').write_text('{version}\\n')",
                    ]
                ],
                "message": "chore: prepare {version}",
            }
        ],
        **(policy_kwargs or {}),
    )
    git(repository, git_environment, "add", "--", "scripts/release.json")
    git(repository, git_environment, "commit", "-m", "chore: policy")
    git(repository, git_environment, "push", "origin", "HEAD:refs/heads/main")
    git(repository, git_environment, "checkout", "-b", candidate_branch)
    config = load_config(policy_path)
    record = prepare_release(
        repository,
        policy_path,
        config,
        ReleaseRequest(version=None, dry_run=False, yes=True, keep_pins=False, recheck=False),
        git_environment,
        prompt=None,
        clock=lambda: 1_700_000_000.0,
    )
    assert record is not None
    return policy_path, config, record


def test_finalize_rejects_non_explicit_target_and_missing_record(
    repository: Path, git_environment: dict[str, str]
) -> None:
    policy_path, config, record = _setup_prepared_candidate(repository, git_environment)
    for bad_commit in ("HEAD", "main", record.prepared_commit[:12], "v0.1.0"):
        with pytest.raises(ReleaseError, match="explicit full commit SHA"):
            finalize_release(
                repository,
                policy_path,
                config,
                FinalizeRequest(
                    tag="v0.1.0", commit=bad_commit, prepared=None, dry_run=False, yes=True
                ),
                git_environment,
                prompt=None,
            )

    # Removing the record must refuse even if --prepared is passed.
    remove_prepared(
        prepared_path(repository, git_environment), policy="scripts/release.json", tag="v0.1.0"
    )
    with pytest.raises(ReleaseError, match="No prepared release found"):
        finalize_release(
            repository,
            policy_path,
            config,
            FinalizeRequest(
                tag="v0.1.0",
                commit=record.prepared_commit,
                prepared=record.prepared_commit,
                dry_run=False,
                yes=True,
            ),
            git_environment,
            prompt=None,
        )


def test_finalize_rejects_target_not_on_fresh_origin_branch_even_with_stale_tracking_ref(
    repository: Path, git_environment: dict[str, str]
) -> None:
    remote = repository.parent / "remote.git"
    policy_path, config, record = _setup_prepared_candidate(repository, git_environment)
    git(repository, git_environment, "push", "origin", "HEAD:refs/heads/release/v0.1.0")
    merged_sha = _server_side_squash_merge(remote, record.prepared_commit, git_environment)

    # Update local tracking ref refs/remotes/origin/main to include merged_sha,
    # then rewind origin/main on the bare remote so merged_sha is NO LONGER on origin/main.
    git(repository, git_environment, "fetch", "origin", "main")
    assert git(repository, git_environment, "rev-parse", "refs/remotes/origin/main") == merged_sha
    git(
        remote,
        git_environment,
        "update-ref",
        "refs/heads/main",
        record.reviewed_branch_tip,
    )

    with pytest.raises(ReleaseError, match="not contained in origin's main"):
        finalize_release(
            repository,
            policy_path,
            config,
            FinalizeRequest(
                tag="v0.1.0", commit=merged_sha, prepared=None, dry_run=False, yes=True
            ),
            git_environment,
            prompt=None,
        )
    assert git(repository, git_environment, "tag", "--list") == ""


def test_finalize_rejects_mismatched_tree_and_candidate_and_origin(
    repository: Path, tmp_path: Path, git_environment: dict[str, str]
) -> None:
    remote = repository.parent / "remote.git"
    policy_path, config, record = _setup_prepared_candidate(repository, git_environment)
    # Land a different tree on origin/main.
    different_sha = _server_side_commit(
        remote, git_environment, filename="tracked.txt", content="tampered\n"
    )
    with pytest.raises(ReleaseError, match="does not match prepared candidate"):
        finalize_release(
            repository,
            policy_path,
            config,
            FinalizeRequest(
                tag="v0.1.0", commit=different_sha, prepared=None, dry_run=False, yes=True
            ),
            git_environment,
            prompt=None,
        )

    # Valid squash merge, but mismatched --prepared SHA.
    git(repository, git_environment, "push", "origin", "HEAD:refs/heads/release/v0.1.0")
    merged_sha = _server_side_squash_merge(remote, record.prepared_commit, git_environment)
    with pytest.raises(ReleaseError, match="recorded candidate"):
        finalize_release(
            repository,
            policy_path,
            config,
            FinalizeRequest(
                tag="v0.1.0", commit=merged_sha, prepared=_FAKE_OID, dry_run=False, yes=True
            ),
            git_environment,
            prompt=None,
        )

    # Unknown target commit OID.
    with pytest.raises(ReleaseError, match="does not exist as a commit"):
        finalize_release(
            repository,
            policy_path,
            config,
            FinalizeRequest(tag="v0.1.0", commit=_FAKE_OID, prepared=None, dry_run=False, yes=True),
            git_environment,
            prompt=None,
        )

    # Different origin destination.
    other_remote = tmp_path / "other-remote.git"
    git(tmp_path, git_environment, "clone", "--bare", str(remote), str(other_remote))
    git(repository, git_environment, "remote", "set-url", "origin", str(other_remote))
    with pytest.raises(ReleaseError, match="different origin destination"):
        finalize_release(
            repository,
            policy_path,
            config,
            FinalizeRequest(
                tag="v0.1.0", commit=merged_sha, prepared=None, dry_run=False, yes=True
            ),
            git_environment,
            prompt=None,
        )


def test_finalize_rejects_superseded_stale_and_competing_tags(
    repository: Path, git_environment: dict[str, str]
) -> None:
    remote = repository.parent / "remote.git"
    policy_path, config, record = _setup_prepared_candidate(repository, git_environment)
    git(repository, git_environment, "push", "origin", "HEAD:refs/heads/release/v0.1.0")
    merged_sha = _server_side_squash_merge(remote, record.prepared_commit, git_environment)

    # 1. Conflicting local tag.
    git(
        repository, git_environment, "tag", "-a", "-m", "conflict", "v0.1.0", record.prepared_commit
    )
    with pytest.raises(ReleaseError, match="already exists locally"):
        finalize_release(
            repository,
            policy_path,
            config,
            FinalizeRequest(
                tag="v0.1.0", commit=merged_sha, prepared=None, dry_run=False, yes=True
            ),
            git_environment,
            prompt=None,
        )
    git(repository, git_environment, "tag", "-d", "v0.1.0")

    # 2. Competing remote tag of same name.
    git(
        repository,
        git_environment,
        "tag",
        "-a",
        "-m",
        "remote",
        "v0.1.0",
        record.reviewed_branch_tip,
    )
    git(repository, git_environment, "push", "origin", "refs/tags/v0.1.0")
    git(repository, git_environment, "tag", "-d", "v0.1.0")
    with pytest.raises(ReleaseError, match="already exists on origin"):
        finalize_release(
            repository,
            policy_path,
            config,
            FinalizeRequest(
                tag="v0.1.0", commit=merged_sha, prepared=None, dry_run=False, yes=True
            ),
            git_environment,
            prompt=None,
        )
    git(remote, git_environment, "update-ref", "-d", "refs/tags/v0.1.0")

    # 3. Superseded version (v0.2.0 already exists both locally and on origin).
    git(
        repository,
        git_environment,
        "tag",
        "-a",
        "-m",
        "v0.2.0",
        "v0.2.0",
        record.reviewed_branch_tip,
    )
    git(repository, git_environment, "push", "origin", "refs/tags/v0.2.0")
    with pytest.raises(ReleaseError, match=r"superseded by existing release v0\.2\.0"):
        finalize_release(
            repository,
            policy_path,
            config,
            FinalizeRequest(
                tag="v0.1.0", commit=merged_sha, prepared=None, dry_run=False, yes=True
            ),
            git_environment,
            prompt=None,
        )
    git(repository, git_environment, "tag", "-d", "v0.2.0")
    git(remote, git_environment, "update-ref", "-d", "refs/tags/v0.2.0")

    # 4. Stale release state (another lower tag v0.0.1 landed on both local and origin after prepare).
    git(
        repository,
        git_environment,
        "tag",
        "-a",
        "-m",
        "v0.0.1",
        "v0.0.1",
        record.reviewed_branch_tip,
    )
    git(repository, git_environment, "push", "origin", "refs/tags/v0.0.1")
    with pytest.raises(ReleaseError, match="Release state is stale"):
        finalize_release(
            repository,
            policy_path,
            config,
            FinalizeRequest(
                tag="v0.1.0", commit=merged_sha, prepared=None, dry_run=False, yes=True
            ),
            git_environment,
            prompt=None,
        )

    # 5. Divergent tag history (tag exists only on origin).
    git(repository, git_environment, "tag", "-d", "v0.0.1")
    with pytest.raises(ReleaseError, match="Local and origin release tags differ"):
        finalize_release(
            repository,
            policy_path,
            config,
            FinalizeRequest(
                tag="v0.1.0", commit=merged_sha, prepared=None, dry_run=False, yes=True
            ),
            git_environment,
            prompt=None,
        )
    assert git(repository, git_environment, "tag", "--list") == ""
    assert (
        find_prepared(
            prepared_path(repository, git_environment),
            policy="scripts/release.json",
            tag="v0.1.0",
        )
        == record
    )


def test_finalize_post_signing_recheck_and_non_force_push_protect_competitor(
    repository: Path, git_environment: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    remote = repository.parent / "remote.git"
    policy_path, config, record = _setup_prepared_candidate(repository, git_environment)
    git(repository, git_environment, "push", "origin", "HEAD:refs/heads/release/v0.1.0")
    merged_sha = _server_side_squash_merge(remote, record.prepared_commit, git_environment)

    # Simulate a competitor publishing v0.1.0 on origin during the signing/tagging step.
    real_create_tag: Callable[..., str] = create_tag

    def racing_create_tag(*args: object, **kwargs: object) -> str:
        tag_oid = real_create_tag(*args, **kwargs)
        # Create a distinct annotated tag on origin pointing to reviewed_branch_tip.
        git(
            repository,
            git_environment,
            "tag",
            "-a",
            "-m",
            "Competitor v0.1.0",
            "competitor-v0.1.0",
            record.reviewed_branch_tip,
        )
        comp = git(repository, git_environment, "rev-parse", "refs/tags/competitor-v0.1.0")
        git(repository, git_environment, "push", "origin", f"{comp}:refs/tags/v0.1.0")
        git(repository, git_environment, "tag", "-d", "competitor-v0.1.0")
        return tag_oid

    monkeypatch.setattr(finalize_module, "create_tag", racing_create_tag)
    with pytest.raises(
        ReleaseError,
        match=r"(?s)Release tag v0\.1\.0 already exists on origin.*Curtains did not push",
    ):
        finalize_release(
            repository,
            policy_path,
            config,
            FinalizeRequest(
                tag="v0.1.0", commit=merged_sha, prepared=None, dry_run=False, yes=True
            ),
            git_environment,
            prompt=None,
        )

    # Even if a competitor wins AFTER the final check, push_tag (without --force) refuses to overwrite.
    origin_before = _remote_refs(repository, git_environment)["refs/tags/v0.1.0"]
    local_tag_oid = git(repository, git_environment, "rev-parse", "refs/tags/v0.1.0")
    assert local_tag_oid != origin_before
    with pytest.raises(ReleaseError, match=r"Publication failed; local tag v0\.1\.0 is preserved"):
        push_tag(
            repository,
            str(remote),
            Release(merged_sha, "v0.1.0", local_tag_oid),
            git_environment,
        )
    assert _remote_refs(repository, git_environment)["refs/tags/v0.1.0"] == origin_before


def test_two_step_signing_policy_and_dry_run(
    repository: Path, git_environment: dict[str, str], capsys: pytest.CaptureFixture[str]
) -> None:
    remote = repository.parent / "remote.git"
    signing_key(repository, git_environment)
    policy_path, config, record = _setup_prepared_candidate(
        repository, git_environment, policy_kwargs={"sign": True}
    )
    git(repository, git_environment, "verify-commit", record.prepared_commit)
    git(repository, git_environment, "push", "origin", "HEAD:refs/heads/release/v0.1.0")
    merged_sha = _server_side_squash_merge(remote, record.prepared_commit, git_environment)

    # Dry-run without fetching fails cleanly and does not fetch.
    with pytest.raises(ReleaseError, match="fetch origin before running --dry-run"):
        finalize_release(
            repository,
            policy_path,
            config,
            FinalizeRequest(
                tag="v0.1.0", commit=merged_sha, prepared=None, dry_run=True, yes=False
            ),
            git_environment,
            prompt=None,
        )
    # Confirm dry-run did not fetch merged_sha into local objects.
    assert (
        subprocess.run(
            ("git", "cat-file", "-e", f"{merged_sha}^{{commit}}"),
            cwd=repository,
            env=git_environment,
            capture_output=True,
            check=False,
        ).returncode
        != 0
    )

    # After fetching, dry-run previews without creating a tag, pushing, or removing the record.
    git(repository, git_environment, "fetch", "origin", "main")
    refs_before_dry = _remote_refs(repository, git_environment)
    finalize_release(
        repository,
        policy_path,
        config,
        FinalizeRequest(tag="v0.1.0", commit=merged_sha, prepared=None, dry_run=True, yes=False),
        git_environment,
        prompt=None,
    )
    out = capsys.readouterr().out
    assert "Signing: required for the release tag" in out
    assert "Dry run: tagging and publication skipped." in out
    assert git(repository, git_environment, "tag", "--list") == ""
    assert _remote_refs(repository, git_environment) == refs_before_dry
    assert (
        find_prepared(
            prepared_path(repository, git_environment),
            policy="scripts/release.json",
            tag="v0.1.0",
        )
        == record
    )

    # Real finalize creates a signed annotated tag and pushes only the tag.
    refs_before_push = _remote_refs(repository, git_environment)
    finalize_release(
        repository,
        policy_path,
        config,
        FinalizeRequest(
            tag="v0.1.0",
            commit=merged_sha,
            prepared=record.prepared_commit,
            dry_run=False,
            yes=True,
        ),
        git_environment,
        prompt=None,
    )
    git(repository, git_environment, "verify-tag", "v0.1.0")
    refs_after_push = _remote_refs(repository, git_environment)
    assert set(refs_after_push) - set(refs_before_push) == {
        "refs/tags/v0.1.0",
        "refs/tags/v0.1.0^{}",
    }
    for ref, oid in refs_before_push.items():
        assert refs_after_push[ref] == oid
    assert refs_after_push["refs/tags/v0.1.0^{}"] == merged_sha


def test_two_step_sign_without_key_fails_before_mutating(
    repository: Path, git_environment: dict[str, str]
) -> None:
    remote = repository.parent / "remote.git"
    signing_key(repository, git_environment)
    policy_path, config, record = _setup_prepared_candidate(
        repository, git_environment, policy_kwargs={"sign": True}
    )
    git(repository, git_environment, "push", "origin", "HEAD:refs/heads/release/v0.1.0")
    merged_sha = _server_side_squash_merge(remote, record.prepared_commit, git_environment)
    git(repository, git_environment, "fetch", "origin", "main")

    # Break signing configuration before finalize: dry-run still succeeds, real finalize fails.
    git(repository, git_environment, "config", "--unset", "user.signingkey")
    finalize_release(
        repository,
        policy_path,
        config,
        FinalizeRequest(tag="v0.1.0", commit=merged_sha, prepared=None, dry_run=True, yes=False),
        git_environment,
        prompt=None,
    )
    with pytest.raises(ReleaseError, match=r"(?s)Git cannot sign: .*user\.signingkey"):
        finalize_release(
            repository,
            policy_path,
            config,
            FinalizeRequest(
                tag="v0.1.0", commit=merged_sha, prepared=None, dry_run=False, yes=True
            ),
            git_environment,
            prompt=None,
        )
    assert git(repository, git_environment, "tag", "--list") == ""


def test_finalize_rejects_disabled_signing_after_signed_prepare(
    repository: Path, git_environment: dict[str, str]
) -> None:
    remote = repository.parent / "remote.git"
    signing_key(repository, git_environment)
    policy_path, _, record = _setup_prepared_candidate(
        repository, git_environment, policy_kwargs={"sign": True}
    )
    assert record.sign is True
    git(repository, git_environment, "push", "origin", "HEAD:refs/heads/release/v0.1.0")
    merged_sha = _server_side_squash_merge(remote, record.prepared_commit, git_environment)

    # Editing the policy at the same path to sign: false must not allow an unsigned tag.
    unsigned_policy = replace(load_config(policy_path), sign=False)
    refs_before = _remote_refs(repository, git_environment)
    with pytest.raises(
        ReleaseError, match="required signing, but the current policy has sign disabled"
    ):
        finalize_release(
            repository,
            policy_path,
            unsigned_policy,
            FinalizeRequest(
                tag="v0.1.0", commit=merged_sha, prepared=None, dry_run=False, yes=True
            ),
            git_environment,
            prompt=None,
        )
    assert git(repository, git_environment, "tag", "--list") == ""
    assert _remote_refs(repository, git_environment) == refs_before


def test_prepare_from_subdirectory_prints_repo_root_finalize_handoff(
    repository: Path, git_environment: dict[str, str]
) -> None:
    remote = repository.parent / "remote.git"
    policies_dir = repository / "policies"
    policies_dir.mkdir()
    (policies_dir / "release.json").write_text(
        json.dumps(
            {
                "name": "Subdir App",
                "initial_version": "0.1.0",
                "stages": [
                    {
                        "files": ["tracked.txt"],
                        "commands": [
                            [
                                sys.executable,
                                "-c",
                                "from pathlib import Path; Path('tracked.txt').write_text('{version}\\n')",
                            ]
                        ],
                        "message": "chore: prepare {version}",
                    }
                ],
            }
        )
    )
    git(repository, git_environment, "add", "--", "policies/release.json")
    git(repository, git_environment, "commit", "-m", "chore: subdir policy")
    git(repository, git_environment, "push", "origin", "HEAD:refs/heads/main")
    git(repository, git_environment, "checkout", "-b", "release/v0.1.0")

    prep = _invoke(policies_dir, git_environment, "prepare", "--config", "release.json", "--yes")
    assert prep.returncode == 0, prep.stderr
    assert (
        "then run from the repository root:\n"
        "  curtains finalize --config policies/release.json v0.1.0 <MERGED_COMMIT_SHA>"
    ) in prep.stdout

    prepared_commit = git(repository, git_environment, "rev-parse", "HEAD")
    git(repository, git_environment, "push", "origin", "HEAD:refs/heads/release/v0.1.0")
    merged_sha = _server_side_squash_merge(remote, prepared_commit, git_environment)

    fin = _invoke(
        repository,
        git_environment,
        "finalize",
        "--config",
        "policies/release.json",
        "v0.1.0",
        merged_sha,
        "--yes",
    )
    assert fin.returncode == 0, fin.stderr
    assert _remote_refs(repository, git_environment)["refs/tags/v0.1.0^{}"] == merged_sha


def test_direct_release_moved_branch_still_atomic(
    repository: Path, git_environment: dict[str, str]
) -> None:
    remote = repository.parent / "remote.git"
    # Advance origin/main during preflight to exercise the 2.6.0 moved-branch merge path.
    advance_script = (
        "import subprocess\n"
        f"remote = {str(remote)!r}\n"
        f"work = {str(remote.parent / 'mover')!r}\n"
        "subprocess.run(['git', 'clone', '-q', remote, work], check=True)\n"
        "subprocess.run(['git', '-C', work, 'config', 'user.name', 'Mover'], check=True)\n"
        "subprocess.run(['git', '-C', work, 'config', 'user.email', 'm@example.invalid'], check=True)\n"
        "subprocess.run(['git', '-C', work, 'config', 'commit.gpgsign', 'false'], check=True)\n"
        "open(work + '/moved.txt', 'w').write('moved\\n')\n"
        "subprocess.run(['git', '-C', work, 'add', 'moved.txt'], check=True)\n"
        "subprocess.run(['git', '-C', work, 'commit', '-q', '-m', 'docs: move main'], check=True)\n"
        "subprocess.run(['git', '-C', work, 'push', '-q', 'origin', 'HEAD:refs/heads/main'], check=True)\n"
    )
    policy_path = write_policy(
        repository,
        name="Direct App",
        preflight=[[sys.executable, "-c", advance_script]],
        stages=[
            {
                "files": ["tracked.txt"],
                "commands": [
                    [
                        sys.executable,
                        "-c",
                        "from pathlib import Path; Path('tracked.txt').write_text('{version}\\n')",
                    ]
                ],
                "message": "chore: release {version}",
            }
        ],
    )
    git(repository, git_environment, "add", "--", "scripts/release.json")
    git(repository, git_environment, "commit", "-m", "chore: policy")
    git(repository, git_environment, "push", "origin", "HEAD:refs/heads/main")

    config = load_config(policy_path)
    assert config.on_moved_branch == "merge"
    release(
        repository,
        config,
        ReleaseRequest(version=None, dry_run=False, yes=True, keep_pins=False, recheck=True),
        git_environment,
        prompt=None,
        clock=lambda: 1_700_000_000.0,
    )
    refs = _remote_refs(repository, git_environment)
    assert "refs/tags/v0.1.0" in refs
    merge_tip = refs["refs/heads/main"]
    tag_commit = refs["refs/tags/v0.1.0^{}"]
    assert merge_tip != tag_commit
    parents = git(remote, git_environment, "rev-list", "--parents", "-1", merge_tip).split()
    assert len(parents) == 3
    assert parents[2] == tag_commit
