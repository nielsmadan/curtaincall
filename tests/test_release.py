import os
import shlex
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from curtaincall import push as push_module
from curtaincall.errors import NothingToRelease, ReleaseCancelled, ReleaseError
from curtaincall.git import git_command
from curtaincall.inspection import inspect_repository
from curtaincall.leftovers import Leftovers, describe_leftovers
from curtaincall.models import (
    ReleaseConfig,
    ReleaseRequest,
    RepositorySnapshot,
    Stage,
    TagState,
)
from curtaincall.process import run_command
from curtaincall.push import branch_action
from curtaincall.release import (
    _require_tools,
    _state_changes,
    release,
    report_published,
)
from curtaincall.stages import prepare
from tests.helpers import NEW_CHANGELOG, commit_changelog, executable

pytestmark = pytest.mark.integration


def git(root: Path, environment: dict[str, str], *arguments: str) -> str:
    return git_command(root, arguments, environment).strip()


def command(code: str) -> tuple[str, ...]:
    return (sys.executable, "-c", code)


def stage(
    code: str = "from pathlib import Path; Path('tracked.txt').write_text('{version}')",
    *,
    files: tuple[str, ...] = ("tracked.txt",),
    checks: tuple[tuple[str, ...], ...] = (),
) -> Stage:
    return Stage(files, (command(code),), checks, "chore: prepare {version}")


def run_release(  # noqa: PLR0913
    root: Path,
    config: ReleaseConfig,
    environment: dict[str, str],
    *,
    dry_run: bool = False,
    yes: bool = True,
    version: str | None = None,
    prompt: Callable[[str], str] | None = None,
    clock: Callable[[], float] = time.time,
) -> None:
    release(
        root,
        config,
        ReleaseRequest(version=version, dry_run=dry_run, yes=yes, keep_pins=False, recheck=False),
        environment,
        prompt=prompt,
        clock=clock,
    )


def hook(root: Path, name: str, code: str) -> None:
    executable(root / ".git/hooks" / name, f"#!{sys.executable}\n{code}\n")


def released(root: Path, environment: dict[str, str], tag: str = "v0.1.0") -> None:
    git(root, environment, "tag", "-a", "-m", "previous", tag)
    git(root, environment, "push", "origin", f"refs/tags/{tag}")
    (root / "tracked.txt").write_text("fix\n")
    git(root, environment, "commit", "-am", "fix: improve")


def remote_refs(root: Path, environment: dict[str, str]) -> str:
    return git(root, environment, "ls-remote", "origin")


START_ID = "a" * 40
MOVED_ID = "b" * 40


def state(
    *,
    head: str = START_ID,
    origin: str = "origin.git",
    remote: tuple[tuple[str, str], ...] = (),
    tags: tuple[TagState, ...] = (),
) -> RepositorySnapshot:
    return RepositorySnapshot(head, origin, remote, tags)


def leftovers(
    *,
    tip: str | None = START_ID,
    new_commits: int | None = None,
    head: str | None = START_ID,
    head_ref: str | None = "refs/heads/main",
    tag: str | None = None,
    uncommitted: frozenset[str] = frozenset(),
) -> Leftovers:
    return Leftovers("main", START_ID, tip, new_commits, head, head_ref, tag, uncommitted)


def raised_by(call: Callable[[], object]) -> BaseException:
    try:
        call()
    except (ReleaseError, ReleaseCancelled, KeyboardInterrupt) as error:
        return error
    pytest.fail("the call did not raise")


FALLBACK = (
    "Inspect the repository for preparation commits, a switched branch, "
    "uncommitted changes or a local tag."
)


def test_tag_only_release(
    repository: Path, config: ReleaseConfig, git_environment: dict[str, str]
) -> None:
    before = git(repository, git_environment, "rev-parse", "HEAD")
    run_release(repository, config, git_environment)
    assert git(repository, git_environment, "rev-parse", "v0.1.0^{commit}") == before
    assert git(repository, git_environment, "cat-file", "-t", "v0.1.0") == "tag"
    assert (
        dict(
            line.split("\t")[::-1] for line in remote_refs(repository, git_environment).splitlines()
        )["refs/tags/v0.1.0^{}"]
        == before
    )


def test_two_stage_revision_and_no_change(
    repository: Path, config: ReleaseConfig, git_environment: dict[str, str]
) -> None:
    original = git(repository, git_environment, "rev-parse", "HEAD")
    first = stage("from pathlib import Path; Path('tracked.txt').write_text('{revision}')")
    second = stage(
        "from pathlib import Path; Path('next.txt').write_text('{revision}')", files=("next.txt",)
    )
    policy = replace(config, stages=(first, stage("pass"), second))
    run_release(repository, policy, git_environment)
    first_commit = git(repository, git_environment, "rev-parse", "HEAD^")
    assert (repository / "tracked.txt").read_text() == original
    assert (repository / "next.txt").read_text() == first_commit
    assert git(repository, git_environment, "rev-list", "--count", f"{original}..HEAD") == "2"
    assert git(repository, git_environment, "status", "--porcelain") == ""


def test_tag_placeholders(
    repository: Path, config: ReleaseConfig, git_environment: dict[str, str]
) -> None:
    code = "from pathlib import Path; Path('tracked.txt').write_text('{tag}|{tag_prefix}')"
    marker = repository.parent / "check-marker"
    check = command(
        f"from pathlib import Path; Path({str(marker)!r}).write_text('{{tag}}|{{tag_prefix}}')"
    )
    policy = replace(
        config,
        tag_prefix="rust-v",
        stages=(Stage(("tracked.txt",), (command(code),), (check,), "release {tag}"),),
    )
    run_release(repository, policy, git_environment)
    assert (repository / "tracked.txt").read_text() == "rust-v0.1.0|rust-v"
    assert marker.read_text() == "rust-v0.1.0|rust-v"
    assert git(repository, git_environment, "log", "-1", "--format=%s") == "release rust-v0.1.0"
    assert git(repository, git_environment, "cat-file", "-t", "rust-v0.1.0") == "tag"


def test_dry_run_invokes_no_commands_or_extra_tools(
    repository: Path,
    config: ReleaseConfig,
    git_environment: dict[str, str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    released(repository, git_environment)
    marker = repository.parent / "marker"
    trap = command(
        f"from pathlib import Path; Path({str(marker)!r}).write_text('ran'); raise SystemExit(1)"
    )
    policy = replace(
        config,
        tools=("curtaincall-missing-tool",),
        preflight=(trap,),
        suggest=trap,
        stages=(Stage(("tracked.txt",), (trap,), (trap,), "release"),),
    )
    before = inspect_repository(repository, config, git_environment)
    run_release(repository, policy, git_environment, dry_run=True)
    assert inspect_repository(repository, config, git_environment) == before
    assert marker.exists() is False
    assert "Built-in estimate only" in capsys.readouterr().out


def test_dry_run_leaves_git_directory_untouched(
    repository: Path, config: ReleaseConfig, git_environment: dict[str, str]
) -> None:
    os.utime(repository / "tracked.txt", (1, 1))
    index = repository / ".git/index"
    before = index.read_bytes()
    run_release(repository, config, git_environment, dry_run=True)
    assert index.read_bytes() == before


@pytest.mark.parametrize("answer", ["", "n", "no"])
def test_cancel_before_preparation(
    repository: Path,
    config: ReleaseConfig,
    git_environment: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    answer: str,
) -> None:
    before = inspect_repository(repository, config, git_environment)
    run_release(
        repository,
        replace(config, stages=(stage(),)),
        git_environment,
        yes=False,
        prompt=lambda _: answer,
    )
    assert inspect_repository(repository, config, git_environment) == before


def test_interactive_override_is_previewed_again(
    repository: Path,
    config: ReleaseConfig,
    git_environment: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    answers = iter(("v2.0.0", "y"))
    previews = iter(("first release -> v0.1.0", "first release -> v2.0.0"))

    def answer(_: str) -> str:
        output = capsys.readouterr().out
        assert next(previews) in output
        assert "Commits since repository start: 1" in output
        assert "Features:\n  - feat: initial\nBreaking changes: none\n" in output
        return next(answers)

    run_release(repository, config, git_environment, yes=False, prompt=answer)
    assert git(repository, git_environment, "tag", "--list") == "v2.0.0"


def test_checks_run_before_confirmation(
    repository: Path,
    config: ReleaseConfig,
    git_environment: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
) -> None:
    released(repository, git_environment)
    for message in (
        "feat(cli): add preview",
        "feat!: replace format",
        "chore: update API\n\nBREAKING CHANGE: old API removed",
        "fix: change defaults\n\nBREAKING-CHANGE: defaults changed",
        "",
    ):
        git(
            repository,
            git_environment,
            "commit",
            "--allow-empty",
            "--allow-empty-message",
            "-m",
            message,
        )
    marker = repository.parent / "checked"
    check = command(
        f"from pathlib import Path; Path({str(marker)!r}).write_text('passed'); print('CHECKS FINISHED')"
    )

    def answer(_: str) -> str:
        assert marker.read_text() == "passed"
        output = capfd.readouterr().out
        assert output.split("CHECKS FINISHED\n")[-1].splitlines() == [
            "",
            "Example: v0.1.0 -> v0.2.0",
            "Commits since previous release: 6",
            "Branch: main; 6 commit(s) ahead of origin",
            "Changes: 2 feature(s), 2 fix(es), 3 breaking change(s)",
            "Features:",
            "  - feat!: replace format",
            "  - feat(cli): add preview",
            "Breaking changes:",
            "  - fix: change defaults",
            "  - chore: update API",
            "  - feat!: replace format",
        ]
        return ""

    run_release(
        repository, replace(config, preflight=(check,)), git_environment, yes=False, prompt=answer
    )
    assert git(repository, git_environment, "tag", "--list") == "v0.1.0"


def test_summary_respects_configured_paths(
    repository: Path,
    config: ReleaseConfig,
    git_environment: dict[str, str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    released(repository, git_environment)
    (repository / "other.txt").write_text("outside scope")
    git(repository, git_environment, "add", "other.txt")
    git(repository, git_environment, "commit", "-m", "feat!: unrelated feature")
    run_release(
        repository, replace(config, history_paths=("tracked.txt",)), git_environment, dry_run=True
    )
    assert capsys.readouterr().out.splitlines() == [
        "",
        "Example: v0.1.0 -> v0.1.1",
        "Commits since previous release (history paths): 1",
        "Branch: main; 2 commit(s) ahead of origin",
        "Changes: 0 feature(s), 1 fix(es), 0 breaking change(s)",
        "Features: none",
        "Breaking changes: none",
        "Dry run: checks, preparation, tagging and publication skipped.",
    ]


@pytest.mark.parametrize("during_prompt", [False, True])
def test_reviewed_state_changes_stop_release(
    repository: Path,
    config: ReleaseConfig,
    git_environment: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    during_prompt: bool,
) -> None:
    def change(_: str) -> str:
        git(repository, git_environment, "commit", "--allow-empty", "-m", "fix: concurrent")
        return "yes"

    policy = (
        config
        if during_prompt
        else replace(config, preflight=(("git", "commit", "--allow-empty", "-m", "fix: check"),))
    )
    head = git(repository, git_environment, "rev-parse", "HEAD")
    with pytest.raises(
        ReleaseError, match=rf"reviewed repository state changed \(HEAD moved from {head[:12]} to "
    ):
        run_release(
            repository,
            policy,
            git_environment,
            yes=not during_prompt,
            prompt=change if during_prompt else None,
        )
    assert git(repository, git_environment, "tag", "--list") == ""


def test_preflight_failure_preserves_state(
    repository: Path, config: ReleaseConfig, git_environment: dict[str, str]
) -> None:
    before = inspect_repository(repository, config, git_environment)
    with pytest.raises(ReleaseError, match=r"'raise SystemExit\(7\)' failed \(7\)$"):
        run_release(
            repository,
            replace(config, preflight=(command("raise SystemExit(7)"),)),
            git_environment,
        )
    assert inspect_repository(repository, config, git_environment) == before


def test_missing_tool_fails_before_commands(
    repository: Path, config: ReleaseConfig, git_environment: dict[str, str]
) -> None:
    with pytest.raises(ReleaseError, match="Required release tool"):
        run_release(
            repository, replace(config, tools=("curtaincall-nonexistent",)), git_environment
        )
    assert git(repository, git_environment, "tag", "--list") == ""


def test_missing_path_uses_system_default_tools(
    repository: Path, config: ReleaseConfig, git_environment: dict[str, str]
) -> None:
    environment = {key: value for key, value in git_environment.items() if key != "PATH"}
    _require_tools(repository, replace(config, tools=("sh",)), environment)
    assert run_command(repository, ("sh", "-c", "printf system-tool-ran"), environment) == (
        "system-tool-ran"
    )


def test_missing_path_rejects_repository_only_tool(
    repository: Path, config: ReleaseConfig, git_environment: dict[str, str]
) -> None:
    tool = "curtains-root-only-tool"
    executable = repository / tool
    executable.write_text(f"#!{sys.executable}\nprint('repository-tool-ran')\n")
    executable.chmod(0o755)
    environment = {key: value for key, value in git_environment.items() if key != "PATH"}
    assert run_command(repository, (f"./{tool}",), environment) == "repository-tool-ran\n"
    with pytest.raises(ReleaseError, match=f"Cannot run {tool}:"):
        run_command(repository, (tool,), environment)
    with pytest.raises(ReleaseError, match=f"Required release tool is unavailable: {tool}"):
        _require_tools(repository, replace(config, tools=(tool,)), environment)


def test_custom_suggestion(
    repository: Path, config: ReleaseConfig, git_environment: dict[str, str]
) -> None:
    released(repository, git_environment, "release/0.1.0")
    policy = replace(config, tag_prefix="release/", suggest=command("print('release/0.2.0')"))
    run_release(repository, policy, git_environment)
    assert git(repository, git_environment, "tag", "--list").splitlines() == [
        "release/0.1.0",
        "release/0.2.0",
    ]


@pytest.mark.parametrize("output", ["0.1.0", "0.0.1"])
def test_unattended_release_without_bump_releases_nothing(
    repository: Path, config: ReleaseConfig, git_environment: dict[str, str], output: str
) -> None:
    released(repository, git_environment, "release/0.1.0")
    marker = repository.parent / "checked"
    policy = replace(
        config,
        tag_prefix="release/",
        suggest=command(f"print({output!r})"),
        preflight=(command(f"from pathlib import Path; Path({str(marker)!r}).touch()"),),
    )
    with pytest.raises(
        NothingToRelease,
        match=r"^No automatic release; supply a version override to release these changes\.$",
    ):
        run_release(repository, policy, git_environment)
    assert marker.exists() is False
    assert git(repository, git_environment, "tag", "--list") == "release/0.1.0"


@pytest.mark.parametrize(
    "code, reason",
    [
        ("print('invalid')", "canonical"),
        ("print('0.2.0\\n0.3.0')", "canonical"),
        ("raise SystemExit(3)", r"failed \(3\)"),
        ("pass", "canonical"),
    ],
)
def test_invalid_suggestion_fails(
    repository: Path, config: ReleaseConfig, git_environment: dict[str, str], code: str, reason: str
) -> None:
    released(repository, git_environment)
    before = inspect_repository(repository, config, git_environment)
    with pytest.raises(ReleaseError, match=reason):
        run_release(repository, replace(config, suggest=command(code)), git_environment)
    assert inspect_repository(repository, config, git_environment) == before


@pytest.mark.parametrize("first_release", [False, True])
def test_suggestion_skipped_with_override_or_initial(
    repository: Path, config: ReleaseConfig, git_environment: dict[str, str], first_release: bool
) -> None:
    if not first_release:
        released(repository, git_environment)
    policy = replace(config, suggest=command("raise SystemExit(10)"))
    run_release(repository, policy, git_environment, version=None if first_release else "minor")
    assert git(repository, git_environment, "tag", "--list").splitlines()[-1] == (
        "v0.1.0" if first_release else "v0.2.0"
    )


@pytest.mark.parametrize(
    "code",
    [
        "from pathlib import Path; Path('bad.txt').write_text('bad')",
        "from pathlib import Path; Path('tracked.txt').rename('bad.txt')",
        "from pathlib import Path; Path('tracked.txt').unlink()",
        "from pathlib import Path; Path('allowed-near').mkdir(); Path('allowed-near/x').write_text('bad')",
    ],
)
def test_undeclared_changes_stop_preparation(
    repository: Path, config: ReleaseConfig, git_environment: dict[str, str], code: str
) -> None:
    before = remote_refs(repository, git_environment)
    with pytest.raises(ReleaseError, match="undeclared paths"):
        run_release(
            repository, replace(config, stages=(stage(code, files=("allowed",)),)), git_environment
        )
    assert remote_refs(repository, git_environment) == before
    assert git(repository, git_environment, "tag", "--list") == ""


@pytest.mark.parametrize(
    "code",
    [
        "import subprocess; subprocess.run(['git','commit','--allow-empty','-m','chore: own commit'],check=True)",
        "import subprocess; subprocess.run(['git','switch','-c','other'],check=True)",
    ],
)
def test_stage_cannot_move_head_or_branch(
    repository: Path, config: ReleaseConfig, git_environment: dict[str, str], code: str
) -> None:
    with pytest.raises(ReleaseError, match="changed HEAD or switched"):
        run_release(repository, replace(config, stages=(stage(code),)), git_environment)
    assert git(repository, git_environment, "tag", "--list") == ""


def test_stage_checks_and_mutations(
    repository: Path, config: ReleaseConfig, git_environment: dict[str, str]
) -> None:
    check = command(
        "from pathlib import Path; assert Path('tracked.txt').read_text() == '{version}'; Path('bad.txt').write_text('bad')"
    )
    with pytest.raises(ReleaseError, match="undeclared paths"):
        run_release(repository, replace(config, stages=(stage(checks=(check,)),)), git_environment)
    assert (repository / "tracked.txt").read_text() == "0.1.0"
    assert (repository / "bad.txt").read_text() == "bad"
    assert git(repository, git_environment, "tag", "--list") == ""


def test_failed_stage_check_preserves_files(
    repository: Path, config: ReleaseConfig, git_environment: dict[str, str]
) -> None:
    before = git(repository, git_environment, "rev-parse", "HEAD")
    with pytest.raises(
        ReleaseError,
        match=r"failed \(2\)\nCurtains did not push the release\. Branch main is unchanged; "
        r"uncommitted changes: 'tracked\.txt'\.$",
    ):
        run_release(
            repository,
            replace(config, stages=(stage(checks=(command("raise SystemExit(2)"),)),)),
            git_environment,
        )
    assert git(repository, git_environment, "rev-parse", "HEAD") == before
    assert (repository / "tracked.txt").read_text() == "0.1.0"


def test_hook_changed_allowed_content_is_rechecked(
    repository: Path, config: ReleaseConfig, git_environment: dict[str, str]
) -> None:
    record = repository.parent / "checks"
    hook(
        repository,
        "pre-commit",
        "from pathlib import Path\nimport subprocess\nPath('tracked.txt').write_text('hooked')\nsubprocess.run(['git', 'add', 'tracked.txt'], check=True)",
    )
    check = command(
        f"from pathlib import Path; p=Path({str(record)!r}); p.write_text((p.read_text() if p.exists() else '') + Path('tracked.txt').read_text() + '\\n')"
    )
    run_release(repository, replace(config, stages=(stage(checks=(check,)),)), git_environment)
    assert record.read_text().splitlines() == ["0.1.0", "hooked"]
    assert git(repository, git_environment, "show", "v0.1.0:tracked.txt") == "hooked"


def test_hook_content_fails_second_check(
    repository: Path, config: ReleaseConfig, git_environment: dict[str, str]
) -> None:
    hook(
        repository,
        "pre-commit",
        "from pathlib import Path\nimport subprocess\nPath('tracked.txt').write_text('bad')\nsubprocess.run(['git', 'add', 'tracked.txt'], check=True)",
    )
    before = git(repository, git_environment, "rev-parse", "HEAD")
    check = command(
        "from pathlib import Path; assert Path('tracked.txt').read_text() == '{version}'"
    )
    with pytest.raises(ReleaseError, match=r"' failed \(1\)\nCurtains did not push"):
        run_release(repository, replace(config, stages=(stage(checks=(check,)),)), git_environment)
    assert git(repository, git_environment, "rev-parse", "HEAD") != before
    assert git(repository, git_environment, "show", "HEAD:tracked.txt") == "bad"
    assert git(repository, git_environment, "tag", "--list") == ""


@pytest.mark.parametrize("hook_kind", ["scope", "dirty", "extra_commit", "branch"])
def test_hook_integrity_failures(
    repository: Path, config: ReleaseConfig, git_environment: dict[str, str], hook_kind: str
) -> None:
    codes = {
        "scope": "Path('bad.txt').write_text('bad'); subprocess.run(['git','add','bad.txt'],check=True)",
        "dirty": "Path('bad.txt').write_text('bad')",
        "extra_commit": "Path('.git/hooks/post-commit').unlink(); subprocess.run(['git','commit','--allow-empty','-m','chore: extra'],check=True)",
        "branch": "subprocess.run(['git','switch','-c','other'],check=True)",
    }
    hook(
        repository,
        "pre-commit" if hook_kind == "scope" else "post-commit",
        "from pathlib import Path\nimport subprocess\n" + codes[hook_kind],
    )
    reason = {
        "scope": "Preparation changed undeclared paths: 'bad.txt'",
        "dirty": "Preparation left a dirty worktree or index",
        "extra_commit": "exactly the captured HEAD as its single parent",
        "branch": "Preparation changed HEAD or switched branches",
    }[hook_kind]
    before = remote_refs(repository, git_environment)
    with pytest.raises(ReleaseError, match=reason):
        run_release(repository, replace(config, stages=(stage(),)), git_environment)
    assert remote_refs(repository, git_environment) == before
    assert git(repository, git_environment, "tag", "--list") == ""


@pytest.mark.parametrize("from_hook", [False, True])
def test_origin_redirect_after_preparation_is_rejected(
    repository: Path, config: ReleaseConfig, git_environment: dict[str, str], from_hook: bool
) -> None:
    other = repository.parent / "other.git"
    git(
        repository,
        git_environment,
        "clone",
        "--bare",
        str(repository.parent / "remote.git"),
        str(other),
    )
    code = f"import subprocess; subprocess.run(['git','remote','set-url','origin',{str(other)!r}], check=True)"
    if from_hook:
        hook(repository, "post-commit", code)
        preparation = stage()
    else:
        preparation = replace(stage(), commands=(*stage().commands, command(code)))
    original = remote_refs(repository, git_environment)
    with pytest.raises(ReleaseError, match=r"state changed \(origin's URL changed\)"):
        run_release(repository, replace(config, stages=(preparation,)), git_environment)
    assert (
        git(repository, git_environment, "ls-remote", str(repository.parent / "remote.git"))
        == original
    )
    assert git(repository, git_environment, "ls-remote", str(other)) == original
    assert git(repository, git_environment, "tag", "--list") == ""


def test_chained_fetch_push_rewrites_are_rejected(
    repository: Path, config: ReleaseConfig, git_environment: dict[str, str]
) -> None:
    remote = repository.parent / "remote.git"
    other = repository.parent / "other.git"
    git(repository, git_environment, "clone", "--bare", str(remote), str(other))
    original = git(remote, git_environment, "show-ref")
    git(repository, git_environment, "remote", "set-url", "origin", "alias:")
    for key, value in (
        ("url.bridge:.insteadOf", "alias:"),
        (f"url.{remote}.insteadOf", "bridge:"),
        (f"url.{other}.pushInsteadOf", "bridge:"),
    ):
        git(repository, git_environment, "config", key, value)
    assert git(repository, git_environment, "remote", "get-url", "origin") == "bridge:"
    assert git(repository, git_environment, "remote", "get-url", "--push", "origin") == "bridge:"
    with pytest.raises(ReleaseError, match="subject to another URL rewrite"):
        run_release(repository, config, git_environment)
    assert git(remote, git_environment, "show-ref") == original
    assert git(other, git_environment, "show-ref") == original
    assert git(repository, git_environment, "tag", "--list") == ""


@pytest.mark.parametrize("from_hook", [False, True])
def test_second_rewrite_after_preparation_is_rejected(
    repository: Path, config: ReleaseConfig, git_environment: dict[str, str], from_hook: bool
) -> None:
    remote = repository.parent / "remote.git"
    other = repository.parent / "other.git"
    git(repository, git_environment, "clone", "--bare", str(remote), str(other))
    original = git(remote, git_environment, "show-ref")
    git(repository, git_environment, "remote", "set-url", "origin", "alias:")
    git(repository, git_environment, "config", f"url.{remote}.insteadOf", "alias:")
    assert inspect_repository(repository, config, git_environment).snapshot.origin == str(remote)
    code = f"import subprocess; subprocess.run(['git','config',{f'url.{other}.insteadOf'!r},{str(remote)!r}], check=True)"
    if from_hook:
        hook(repository, "post-commit", code)
        preparation = stage()
    else:
        preparation = replace(stage(), commands=(*stage().commands, command(code)))
    with pytest.raises(ReleaseError, match="subject to another URL rewrite"):
        run_release(repository, replace(config, stages=(preparation,)), git_environment)
    assert git(repository, git_environment, "remote", "get-url", "origin") == str(remote)
    assert git(repository, git_environment, "config", f"url.{other}.insteadOf") == str(remote)
    assert git(repository, git_environment, "show", "HEAD:tracked.txt") == "0.1.0"
    assert git(remote, git_environment, "show-ref") == original
    assert git(other, git_environment, "show-ref") == original
    assert git(repository, git_environment, "tag", "--list") == ""


def test_single_url_rewrite_publishes_to_resolved_destination(
    repository: Path, config: ReleaseConfig, git_environment: dict[str, str]
) -> None:
    remote = repository.parent / "remote.git"
    git(repository, git_environment, "remote", "set-url", "origin", "alias:")
    git(repository, git_environment, "config", f"url.{remote}.insteadOf", "alias:")
    run_release(repository, config, git_environment)
    assert git(remote, git_environment, "rev-parse", "v0.1.0^{commit}") == git(
        repository, git_environment, "rev-parse", "HEAD"
    )


def test_atomic_rejection_and_nonatomic_control(
    repository: Path, config: ReleaseConfig, git_environment: dict[str, str]
) -> None:
    remote = repository.parent / "remote.git"
    marker = repository.parent / "hook-ran"
    update = remote / "hooks/update"
    update.write_text(
        f"#!{sys.executable}\nimport sys\nif sys.argv[1].startswith('refs/tags/'):\n open({str(marker)!r}, 'a').write('rejected\\n')\n sys.exit(1)\n"
    )
    update.chmod(0o755)
    before = remote_refs(repository, git_environment)
    before_head = git(repository, git_environment, "rev-parse", "HEAD")
    with pytest.raises(ReleaseError, match="remote outcome may be uncertain"):
        run_release(repository, replace(config, stages=(stage(),)), git_environment)
    prepared = git(repository, git_environment, "rev-parse", "HEAD")
    tag_object = git(repository, git_environment, "rev-parse", "refs/tags/v0.1.0")
    assert prepared != before_head
    assert marker.read_text() == "rejected\n"
    assert remote_refs(repository, git_environment) == before
    assert git(repository, git_environment, "cat-file", "-t", tag_object) == "tag"
    with pytest.raises(ReleaseError, match=r"git push --no-follow-tags .* failed \(1\)"):
        git(
            repository,
            git_environment,
            "push",
            "--no-follow-tags",
            str(remote),
            f"{prepared}:refs/heads/main",
            f"{tag_object}:refs/tags/v0.1.0",
        )
    assert (
        git(repository, git_environment, "--git-dir", str(remote), "rev-parse", "refs/heads/main")
        == prepared
    )
    assert git(repository, git_environment, "--git-dir", str(remote), "tag", "--list") == ""


def test_push_ignores_follow_tags_and_recursion_config(
    repository: Path, config: ReleaseConfig, git_environment: dict[str, str]
) -> None:
    git(repository, git_environment, "tag", "-a", "-m", "unrelated", "other")
    git(repository, git_environment, "config", "push.followTags", "true")
    git(repository, git_environment, "config", "push.recurseSubmodules", "only")
    run_release(repository, replace(config, stages=(stage(),)), git_environment)
    refs = dict(
        line.split("\t")[::-1] for line in remote_refs(repository, git_environment).splitlines()
    )
    assert set(refs) == {"HEAD", "refs/heads/main", "refs/tags/v0.1.0", "refs/tags/v0.1.0^{}"}
    assert refs["refs/heads/main"] == git(repository, git_environment, "rev-parse", "HEAD")


def test_two_part_and_directory_allowlist(
    repository: Path, config: ReleaseConfig, git_environment: dict[str, str]
) -> None:
    policy = replace(
        config,
        version_parts=2,
        initial_version=(1, 0),
        stages=(
            stage(
                "from pathlib import Path; Path('allowed/sub').mkdir(parents=True); Path('allowed/sub/a').write_text('{version}')",
                files=("allowed",),
            ),
        ),
    )
    run_release(repository, policy, git_environment)
    assert git(repository, git_environment, "show", "v1.0:allowed/sub/a") == "1.0"


def test_prepare_preserves_literal_filename(
    repository: Path, config: ReleaseConfig, git_environment: dict[str, str]
) -> None:
    name = "line\r\n name.txt"
    preparation = stage(
        f"from pathlib import Path; Path({name!r}).write_text('{{version}}')", files=(name,)
    )
    prepare(
        repository,
        replace(config, stages=(preparation,)),
        (0, 1, 0),
        sys.executable,
        git_environment,
    )
    assert git(repository, git_environment, "show", f"HEAD:{name}") == "0.1.0"
    assert os.fsencode(name) in os.fsencode(
        git_command(repository, ("ls-files", "-z"), git_environment)
    )


def test_explicit_destination_and_object_refspecs(
    repository: Path, config: ReleaseConfig, git_environment: dict[str, str]
) -> None:
    record = repository.parent / "push-argv"
    shims = repository.parent / "shims"
    shims.mkdir()
    real_git = shutil.which("git", path=git_environment.get("PATH"))
    assert real_git is not None
    executable(
        shims / "git",
        "#!/bin/sh\n"
        'for argument in "$@"; do [ "$argument" = push ] && '
        f'printf "%s\\n" "$@" > {shlex.quote(str(record))}; done\n'
        f'exec {shlex.quote(real_git)} "$@"\n',
    )
    environment = {**git_environment, "PATH": f"{shims}{os.pathsep}{git_environment['PATH']}"}
    run_release(repository, replace(config, stages=(stage(),)), environment)
    pushed = record.read_text().splitlines()
    head = git(repository, git_environment, "rev-parse", "HEAD")
    tag = git(repository, git_environment, "rev-parse", "refs/tags/v0.1.0")
    assert pushed[pushed.index("--") + 1 :] == [
        str(repository.parent / "remote.git"),
        f"{head}:refs/heads/main",
        f"{tag}:refs/tags/v0.1.0",
    ]


def test_recursive_submodule_push_is_disabled(
    repository: Path, config: ReleaseConfig, git_environment: dict[str, str]
) -> None:
    source = repository.parent / "subsource"
    source.mkdir()
    remote = repository.parent / "subremote.git"
    git(source, git_environment, "init", "--initial-branch=main")
    git(source, git_environment, "init", "--bare", "--initial-branch=main", str(remote))
    for key, value in (
        ("user.name", "Tester"),
        ("user.email", "test@example.invalid"),
        ("commit.gpgsign", "false"),
    ):
        git(source, git_environment, "config", key, value)
    (source / "file").write_text("initial")
    git(source, git_environment, "add", "file")
    git(source, git_environment, "commit", "-m", "feat: initial")
    git(source, git_environment, "push", str(remote), "HEAD:refs/heads/main")
    original = git(source, git_environment, "rev-parse", "HEAD")
    git(repository, git_environment, "submodule", "add", str(remote), "module")
    module = repository / "module"
    for key, value in (
        ("user.name", "Tester"),
        ("user.email", "test@example.invalid"),
        ("commit.gpgsign", "false"),
    ):
        git(module, git_environment, "config", key, value)
    (module / "file").write_text("unpublished")
    git(module, git_environment, "commit", "-am", "fix: local module")
    git(repository, git_environment, "add", "module", ".gitmodules")
    git(repository, git_environment, "commit", "-m", "feat: module")
    git(repository, git_environment, "config", "push.recurseSubmodules", "on-demand")
    run_release(repository, config, git_environment)
    assert git(source, git_environment, "--git-dir", str(remote), "rev-parse", "main") == original
    assert git(
        repository,
        git_environment,
        "--git-dir",
        str(repository.parent / "remote.git"),
        "rev-parse",
        "main",
    ) == git(repository, git_environment, "rev-parse", "HEAD")


@pytest.mark.parametrize("during_stage", [False, True])
def test_unrelated_refs_may_change_during_release(
    repository: Path, config: ReleaseConfig, git_environment: dict[str, str], during_stage: bool
) -> None:
    commands = (
        ("git", "tag", "unrelated"),
        ("git", "push", "origin", "HEAD:refs/heads/other", "refs/tags/unrelated"),
    )
    policy = (
        replace(config, stages=(Stage(("tracked.txt",), commands, (), "unchanged"),))
        if during_stage
        else replace(config, preflight=commands)
    )
    run_release(repository, policy, git_environment)
    assert git(repository, git_environment, "tag", "--list").splitlines() == ["unrelated", "v0.1.0"]


def test_historical_release_refs_revalidated_after_preparation(
    repository: Path, config: ReleaseConfig, git_environment: dict[str, str]
) -> None:
    released(repository, git_environment)
    before = git(repository, git_environment, "rev-parse", "HEAD")
    rewrite = command("import subprocess; subprocess.run(['git','tag','-f','v0.1.0'],check=True)")
    policy = replace(config, stages=(replace(stage(), commands=(*stage().commands, rewrite)),))
    with pytest.raises(ReleaseError, match="different local and origin targets"):
        run_release(repository, policy, git_environment)
    assert git(repository, git_environment, "rev-parse", "HEAD") != before
    assert git(repository, git_environment, "tag", "--list") == "v0.1.0"


def push_head_during_stage(
    repository: Path, config: ReleaseConfig, git_environment: dict[str, str]
) -> tuple[str, str, ReleaseConfig]:
    initial = git(repository, git_environment, "rev-parse", "HEAD")
    (repository / "tracked.txt").write_text("before release")
    git(repository, git_environment, "commit", "-am", "fix: new change")
    before = git(repository, git_environment, "rev-parse", "HEAD")
    update = command(
        "import subprocess; subprocess.run(['git','push','origin','HEAD:refs/heads/main'],check=True)"
    )
    return initial, before, with_stage_command(config, update)


def with_stage_command(config: ReleaseConfig, extra: tuple[str, ...]) -> ReleaseConfig:
    return replace(config, stages=(replace(stage(), commands=(*stage().commands, extra)),))


def remote_rev(repository: Path, environment: dict[str, str], revision: str) -> str:
    remote = str(repository.parent / "remote.git")
    return git(repository, environment, "--git-dir", remote, "rev-parse", revision)


def test_remote_branch_revalidated_after_preparation(
    repository: Path, config: ReleaseConfig, git_environment: dict[str, str]
) -> None:
    initial, before, policy = push_head_during_stage(repository, config, git_environment)
    with pytest.raises(
        ReleaseError, match=rf"origin's main moved from {initial[:12]} to {before[:12]}\)"
    ):
        run_release(repository, replace(policy, on_moved_branch="fail"), git_environment)
    assert remote_rev(repository, git_environment, "main") == before
    assert git(repository, git_environment, "tag", "--list") == ""


def test_branch_moved_within_the_release_is_pushed_without_a_merge(
    repository: Path, config: ReleaseConfig, git_environment: dict[str, str]
) -> None:
    _, before, policy = push_head_during_stage(repository, config, git_environment)
    run_release(repository, policy, git_environment)
    prepared = git(repository, git_environment, "rev-parse", "HEAD")
    assert git(repository, git_environment, "rev-parse", "HEAD^") == before
    assert remote_rev(repository, git_environment, "main") == prepared
    assert remote_rev(repository, git_environment, "v0.1.0^{commit}") == prepared


def concurrent_clone(repository: Path, environment: dict[str, str]) -> Path:
    other = repository.parent / "other"
    git(
        repository,
        environment,
        "clone",
        "--quiet",
        str(repository.parent / "remote.git"),
        str(other),
    )
    for setting, value in (
        ("user.name", "Factory"),
        ("user.email", "factory@example.invalid"),
        ("commit.gpgsign", "false"),
    ):
        git(other, environment, "config", setting, value)
    return other


def concurrent_commit(other: Path, environment: dict[str, str], path: str, content: str) -> str:
    (other / path).write_text(content)
    git(other, environment, "add", "--", path)
    git(other, environment, "commit", "-m", f"feat: change {path}")
    return git(other, environment, "rev-parse", "HEAD")


def push_from(other: Path, revision: str = "HEAD", *, force: bool = False) -> tuple[str, ...]:
    return (
        "git",
        "-C",
        str(other),
        "push",
        "--quiet",
        *(("--force",) if force else ()),
        "origin",
        f"{revision}:refs/heads/main",
    )


def parents(root: Path, environment: dict[str, str], revision: str) -> list[str]:
    return git(root, environment, "rev-list", "--parents", "-n", "1", revision).split()[1:]


def move_main_on_push(repository: Path, tips: list[str], *, tag: bool = False) -> Path:
    remote = repository.parent / "remote.git"
    counter = repository.parent / "pushes"
    executable(
        remote / "hooks/pre-receive",
        f"""#!{sys.executable}
import os, subprocess, sys
from pathlib import Path
sys.stdin.read()
counter = Path({str(counter)!r})
count = int(counter.read_text()) if counter.exists() else 0
counter.write_text(str(count + 1))
tips = {tips!r}
if count < len(tips):
    env = {{k: v for k, v in os.environ.items() if not k.startswith("GIT_")}}
    git = ["git", "--git-dir", {str(remote)!r}, "update-ref"]
    subprocess.run([*git, "refs/heads/main", tips[count]], check=True, env=env)
    if {tag!r}:
        subprocess.run([*git, "refs/tags/v0.1.0", tips[count]], check=True, env=env)
""",
    )
    return counter


def factory_tips(repository: Path, environment: dict[str, str], count: int) -> list[str]:
    other = concurrent_clone(repository, environment)
    tips = [
        concurrent_commit(other, environment, "factory.txt", f"factory {n}\n") for n in range(count)
    ]
    git(other, environment, "push", "--quiet", "origin", "HEAD:refs/heads/side")
    return tips


@pytest.mark.parametrize(
    ("same", "reviewed_in_tip", "tip_in_release", "action"),
    [
        (True, True, True, "push"),
        (False, True, True, "push"),
        (False, True, False, "merge"),
        (False, False, True, "rewritten"),
        (False, False, False, "rewritten"),
    ],
)
def test_branch_action(
    *, same: bool, reviewed_in_tip: bool, tip_in_release: bool, action: str
) -> None:
    tip = START_ID if same else MOVED_ID
    assert (
        branch_action(tip, START_ID, reviewed_in_tip=reviewed_in_tip, tip_in_release=tip_in_release)
        == action
    )


@pytest.mark.parametrize("during_stage", [False, True])
def test_moved_branch_is_merged_into_the_release(
    repository: Path,
    config: ReleaseConfig,
    git_environment: dict[str, str],
    capsys: pytest.CaptureFixture[str],
    during_stage: bool,
) -> None:
    other = concurrent_clone(repository, git_environment)
    tip = concurrent_commit(other, git_environment, "factory.txt", "factory\n")
    push = push_from(other)
    policy = (
        with_stage_command(config, push)
        if during_stage
        else replace(config, preflight=(push,), stages=(stage(),))
    )
    run_release(repository, policy, git_environment)
    merge = remote_rev(repository, git_environment, "main")
    released_commit = remote_rev(repository, git_environment, "v0.1.0^{commit}")
    assert parents(repository, git_environment, merge) == [tip, released_commit]
    assert git(repository, git_environment, "log", "-1", "--format=%s", merge) == (
        "chore: merge release v0.1.0 into main"
    )
    assert git(repository, git_environment, "show", f"{released_commit}:tracked.txt") == "0.1.0"
    assert git(repository, git_environment, "rev-parse", "HEAD") == merge
    assert (repository / "factory.txt").read_text() == "factory\n"
    assert not (repository / ".git/FETCH_HEAD").exists()
    assert git(repository, git_environment, "status", "--porcelain") == ""
    out = capsys.readouterr().out
    assert f"Origin's main moved to {tip[:12]}; merging the release into it." in out
    assert f"Pushed v0.1.0 at {released_commit}." in out
    assert f"Origin's main moved during the release; pushed the merge {merge}." in out


@pytest.mark.parametrize("policy_sign", [True, False])
def test_moved_branch_merge_follows_signing(
    repository: Path, config: ReleaseConfig, git_environment: dict[str, str], policy_sign: bool
) -> None:
    signing_key(repository, git_environment)
    if not policy_sign:
        git(repository, git_environment, "config", "commit.gpgsign", "true")
    other = concurrent_clone(repository, git_environment)
    concurrent_commit(other, git_environment, "factory.txt", "factory\n")
    run_release(
        repository,
        replace(config, preflight=(push_from(other),), stages=(stage(),), sign=policy_sign),
        git_environment,
    )
    git(repository, git_environment, "verify-commit", "HEAD")
    assert len(parents(repository, git_environment, "HEAD")) == 2


def assert_release_kept_locally(repository: Path, environment: dict[str, str]) -> None:
    assert "refs/tags/" not in remote_refs(repository, environment)
    assert git(repository, environment, "rev-parse", "v0.1.0^{commit}") == git(
        repository, environment, "rev-parse", "HEAD"
    )
    assert git(repository, environment, "status", "--porcelain") == ""


def test_conflicting_moved_branch_stops_before_the_push(
    repository: Path, config: ReleaseConfig, git_environment: dict[str, str]
) -> None:
    other = concurrent_clone(repository, git_environment)
    tip = concurrent_commit(other, git_environment, "tracked.txt", "factory\n")
    policy = replace(config, preflight=(push_from(other),), stages=(stage(),))
    with pytest.raises(
        ReleaseError,
        match=rf"Merging the release into origin's main at {tip[:12]} conflicts in "
        r"tracked\.txt\.\nCurtains did not push the release\. .*local tag v0\.1\.0",
    ):
        run_release(repository, policy, git_environment)
    assert remote_rev(repository, git_environment, "main") == tip
    assert_release_kept_locally(repository, git_environment)


@pytest.mark.parametrize("rewind", [False, True])
def test_rewritten_branch_stops_before_the_push(
    repository: Path, config: ReleaseConfig, git_environment: dict[str, str], rewind: bool
) -> None:
    other = concurrent_clone(repository, git_environment)
    if rewind:
        start = git(other, git_environment, "rev-parse", "HEAD")
        concurrent_commit(other, git_environment, "factory.txt", "removed\n")
        git(other, git_environment, "push", "--quiet", "origin", "HEAD:refs/heads/main")
        git(repository, git_environment, "pull", "--quiet", "--ff-only", "origin", "main")
        tip, force = start, push_from(other, start, force=True)
    else:
        git(other, git_environment, "checkout", "--quiet", "--orphan", "rewrite")
        tip = concurrent_commit(other, git_environment, "factory.txt", "factory\n")
        force = push_from(other, force=True)
    with pytest.raises(
        ReleaseError,
        match=rf"(?s)Origin's main was rewritten: {tip[:12]} no longer contains the reviewed "
        r".*Curtains did not push the release\.",
    ):
        run_release(
            repository, replace(config, preflight=(force,), stages=(stage(),)), git_environment
        )
    assert remote_rev(repository, git_environment, "main") == tip
    assert_release_kept_locally(repository, git_environment)


def test_branch_moving_during_the_push_is_merged_and_retried(
    repository: Path,
    config: ReleaseConfig,
    git_environment: dict[str, str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    [tip] = factory_tips(repository, git_environment, 1)
    counter = move_main_on_push(repository, [tip])
    run_release(repository, replace(config, stages=(stage(),)), git_environment)
    merge = remote_rev(repository, git_environment, "main")
    released_commit = remote_rev(repository, git_environment, "v0.1.0^{commit}")
    assert parents(repository, git_environment, merge) == [tip, released_commit]
    assert counter.read_text() == "2"
    assert "Origin's main moved during the push; trying again." in capsys.readouterr().out


def test_branch_that_keeps_moving_fails_after_three_attempts(
    repository: Path, config: ReleaseConfig, git_environment: dict[str, str]
) -> None:
    tips = factory_tips(repository, git_environment, 3)
    counter = move_main_on_push(repository, tips)
    with pytest.raises(
        ReleaseError,
        match=r"(?s)remote outcome may be uncertain.*That attempt tried to set main to the merge",
    ):
        run_release(repository, replace(config, stages=(stage(),)), git_environment)
    assert counter.read_text() == "3"
    assert_release_kept_locally(repository, git_environment)


def test_fail_policy_pushes_once(
    repository: Path, config: ReleaseConfig, git_environment: dict[str, str]
) -> None:
    [tip] = factory_tips(repository, git_environment, 1)
    counter = move_main_on_push(repository, [tip])
    with pytest.raises(ReleaseError, match="remote outcome may be uncertain"):
        run_release(
            repository,
            replace(config, stages=(stage(),), on_moved_branch="fail"),
            git_environment,
        )
    assert counter.read_text() == "1"
    assert remote_rev(repository, git_environment, "main") == tip


def test_tag_published_by_someone_else_is_not_retried(
    repository: Path,
    config: ReleaseConfig,
    git_environment: dict[str, str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    [tip] = factory_tips(repository, git_environment, 1)
    counter = move_main_on_push(repository, [tip], tag=True)
    with pytest.raises(ReleaseError, match="remote outcome may be uncertain"):
        run_release(repository, replace(config, stages=(stage(),)), git_environment)
    assert counter.read_text() == "1"
    assert "trying again" not in capsys.readouterr().out


def test_branch_deleted_before_the_push_stops_the_release(
    repository: Path, config: ReleaseConfig, git_environment: dict[str, str]
) -> None:
    remote = repository.parent / "remote.git"
    hook(
        repository,
        "reference-transaction",
        "import os, subprocess, sys\n"
        "lines = sys.stdin.read()\n"
        "if sys.argv[1] == 'committed' and 'refs/tags/v0.1.0' in lines:\n"
        "    env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}\n"
        f"    subprocess.run(['git', '--git-dir', {str(remote)!r}, 'update-ref', '-d',"
        " 'refs/heads/main'], check=True, env=env)",
    )
    with pytest.raises(
        ReleaseError,
        match=r"Origin has no main branch\.\nCurtains did not push the release\.",
    ):
        run_release(repository, replace(config, stages=(stage(),)), git_environment)
    assert_release_kept_locally(repository, git_environment)


@pytest.mark.parametrize(
    ("target", "failure", "moved"),
    [
        ("_remote", KeyboardInterrupt(), False),
        ("_merge_commit", KeyboardInterrupt(), True),
        ("_remote", ReleaseError("ls-remote broke"), False),
    ],
)
def test_failure_before_the_push_keeps_the_release_locally(  # noqa: PLR0913
    repository: Path,
    config: ReleaseConfig,
    git_environment: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    *,
    target: str,
    failure: BaseException,
    moved: bool,
) -> None:
    def failing(*_: object, **__: object) -> None:
        raise failure

    monkeypatch.setattr(f"curtaincall.push.{target}", failing)
    preflight: tuple[tuple[str, ...], ...] = ()
    if moved:
        other = concurrent_clone(repository, git_environment)
        concurrent_commit(other, git_environment, "factory.txt", "factory\n")
        preflight = (push_from(other),)
    error = raised_by(
        lambda: run_release(
            repository, replace(config, preflight=preflight, stages=(stage(),)), git_environment
        )
    )
    if isinstance(failure, KeyboardInterrupt):
        assert isinstance(error, ReleaseCancelled)
        assert error.left_changes
        assert str(error).startswith("Release cancelled before the push. ")
    else:
        assert isinstance(error, ReleaseError)
        assert str(error).startswith("ls-remote broke\nCurtains did not push the release. ")
    assert "local tag v0.1.0" in str(error)
    assert_release_kept_locally(repository, git_environment)


def test_rewind_between_the_read_and_the_push_is_refused(
    repository: Path,
    config: ReleaseConfig,
    git_environment: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    start = git(repository, git_environment, "rev-parse", "HEAD")
    (repository / "tracked.txt").write_text("reviewed")
    git(repository, git_environment, "commit", "-am", "fix: reviewed change")
    git(repository, git_environment, "push", "--quiet", "origin", "HEAD:refs/heads/main")
    remote = str(repository.parent / "remote.git")
    real = push_module._branch_commit
    rewound: list[str] = []

    def rewind_after_read(*args: object, **kwargs: object) -> str:
        commit = real(*args, **kwargs)  # type: ignore[arg-type]
        if not rewound:
            rewound.append(start)
            git(
                repository,
                git_environment,
                "--git-dir",
                remote,
                "update-ref",
                "refs/heads/main",
                start,
            )
        return commit

    monkeypatch.setattr("curtaincall.push._branch_commit", rewind_after_read)
    with pytest.raises(ReleaseError, match=r"(?s)Origin's main was rewritten.*did not push"):
        run_release(repository, replace(config, stages=(stage(),)), git_environment)
    assert remote_rev(repository, git_environment, "main") == start
    assert_release_kept_locally(repository, git_environment)


def test_fast_forward_skips_a_switched_branch(
    repository: Path,
    config: ReleaseConfig,
    git_environment: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    real = push_module._branch_commit

    def switch_after_merge(*args: object, **kwargs: object) -> str:
        commit = real(*args, **kwargs)  # type: ignore[arg-type]
        git(repository, git_environment, "switch", "--quiet", "-c", "elsewhere")
        return commit

    monkeypatch.setattr("curtaincall.push._branch_commit", switch_after_merge)
    other = concurrent_clone(repository, git_environment)
    concurrent_commit(other, git_environment, "factory.txt", "factory\n")
    run_release(
        repository,
        replace(config, preflight=(push_from(other),), stages=(stage(),)),
        git_environment,
    )
    released_commit = remote_rev(repository, git_environment, "v0.1.0^{commit}")
    assert git(repository, git_environment, "rev-parse", "elsewhere") == released_commit
    assert git(repository, git_environment, "rev-parse", "main") == released_commit
    assert "Could not fast-forward the local main" in capsys.readouterr().err


@pytest.mark.parametrize("delete", [False, True])
def test_rejected_push_without_a_move_is_not_retried(
    repository: Path, config: ReleaseConfig, git_environment: dict[str, str], delete: bool
) -> None:
    remote = repository.parent / "remote.git"
    counter = repository.parent / "pushes"
    executable(
        remote / "hooks/pre-receive",
        f"""#!{sys.executable}
import os, subprocess, sys
from pathlib import Path
sys.stdin.read()
counter = Path({str(counter)!r})
counter.write_text(str(int(counter.read_text()) + 1 if counter.exists() else 1))
if {delete!r}:
    env = {{k: v for k, v in os.environ.items() if not k.startswith("GIT_")}}
    subprocess.run(["git", "--git-dir", {str(remote)!r}, "update-ref", "-d", "refs/heads/main"],
                   check=True, env=env)
sys.exit(1)
""",
    )
    with pytest.raises(ReleaseError, match="remote outcome may be uncertain"):
        run_release(repository, replace(config, stages=(stage(),)), git_environment)
    assert counter.read_text() == "1"


def test_interrupt_during_the_push_is_not_retried(
    repository: Path,
    config: ReleaseConfig,
    git_environment: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    [tip] = factory_tips(repository, git_environment, 1)
    remote = str(repository.parent / "remote.git")
    pushes = []
    real = git_command

    def interrupted_push(root: Path, argv: tuple[str, ...], *args: object, **kwargs: object) -> str:
        if argv[0] == "push":
            pushes.append(argv)
            git(
                repository,
                git_environment,
                "--git-dir",
                remote,
                "update-ref",
                "refs/heads/main",
                tip,
            )
            raise KeyboardInterrupt
        return real(root, argv, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr("curtaincall.push.git_command", interrupted_push)
    with pytest.raises(ReleaseError, match="remote outcome may be uncertain"):
        run_release(repository, replace(config, stages=(stage(),)), git_environment)
    assert len(pushes) == 1


def test_failed_fast_forward_after_a_merged_push_is_reported(
    repository: Path,
    config: ReleaseConfig,
    git_environment: dict[str, str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    hook(
        repository,
        "reference-transaction",
        "import subprocess, sys\n"
        "if sys.argv[1] == 'prepared':\n"
        "    for line in sys.stdin.read().splitlines():\n"
        "        _, new, ref = line.split()\n"
        "        if ref == 'refs/heads/main':\n"
        "            out = subprocess.run(['git', 'rev-list', '--parents', '-n', '1', new],"
        " capture_output=True, text=True).stdout.split()\n"
        "            if len(out) > 2:\n"
        "                sys.exit(1)",
    )
    other = concurrent_clone(repository, git_environment)
    concurrent_commit(other, git_environment, "factory.txt", "factory\n")
    run_release(
        repository,
        replace(config, preflight=(push_from(other),), stages=(stage(),)),
        git_environment,
    )
    merge = remote_rev(repository, git_environment, "main")
    assert len(parents(repository, git_environment, merge)) == 2
    assert git(repository, git_environment, "rev-parse", "HEAD") == remote_rev(
        repository, git_environment, "v0.1.0^{commit}"
    )
    captured = capsys.readouterr()
    assert f"Could not fast-forward the local main to the pushed merge {merge[:12]}" in captured.err
    assert "Version tag pushed." in captured.out


def test_unsupported_atomic_push_preserves_artifacts(
    repository: Path, config: ReleaseConfig, git_environment: dict[str, str]
) -> None:
    remote = repository.parent / "remote.git"
    git(remote, git_environment, "config", "receive.advertiseAtomic", "false")
    before = remote_refs(repository, git_environment)
    with pytest.raises(ReleaseError, match="Publication failed"):
        run_release(repository, replace(config, stages=(stage(),)), git_environment)
    assert remote_refs(repository, git_environment) == before
    assert git(repository, git_environment, "tag", "--list") == "v0.1.0"
    assert git(repository, git_environment, "show", "HEAD:tracked.txt") == "0.1.0"


def signing_key(root: Path, environment: dict[str, str]) -> None:
    key = root.parent / "signing-key"
    subprocess.run(
        ("ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)),
        env=environment,
        check=True,
        capture_output=True,
    )
    signers = root.parent / "allowed-signers"
    signers.write_text(f"release@example.invalid {key.with_suffix('.pub').read_text()}")
    for setting, value in (
        ("gpg.format", "ssh"),
        ("user.signingkey", str(key)),
        ("gpg.ssh.allowedSignersFile", str(signers)),
    ):
        git(root, environment, "config", setting, value)


def test_sign_requires_signed_commits_and_tag(
    repository: Path,
    config: ReleaseConfig,
    git_environment: dict[str, str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    signing_key(repository, git_environment)
    run_release(repository, replace(config, stages=(stage(),), sign=True), git_environment)
    assert "Signing: required for preparation commits and the release tag" in (
        capsys.readouterr().out.splitlines()
    )
    git(repository, git_environment, "verify-commit", "HEAD")
    git(repository, git_environment, "verify-tag", "v0.1.0")
    assert "refs/tags/v0.1.0" in remote_refs(repository, git_environment)


def test_unset_sign_follows_git_tag_config(
    repository: Path, config: ReleaseConfig, git_environment: dict[str, str]
) -> None:
    signing_key(repository, git_environment)
    git(repository, git_environment, "config", "tag.gpgsign", "true")
    run_release(repository, config, git_environment)
    git(repository, git_environment, "verify-tag", "v0.1.0")


def test_sign_without_key_fails_before_commands(
    repository: Path, config: ReleaseConfig, git_environment: dict[str, str]
) -> None:
    git(repository, git_environment, "config", "gpg.format", "ssh")
    head = git(repository, git_environment, "rev-parse", "HEAD")
    before = remote_refs(repository, git_environment)
    marker = repository.parent / "checked"
    policy = replace(
        config,
        preflight=(command(f"from pathlib import Path; Path({str(marker)!r}).touch()"),),
        stages=(stage(),),
        sign=True,
    )
    with pytest.raises(ReleaseError, match=r"(?s)Git cannot sign: .*user\.signingkey"):
        run_release(repository, policy, git_environment)
    assert not marker.exists()
    assert git(repository, git_environment, "rev-parse", "HEAD") == head
    assert git(repository, git_environment, "status", "--porcelain") == ""
    assert remote_refs(repository, git_environment) == before
    assert git(repository, git_environment, "tag", "--list") == ""


@pytest.mark.parametrize("released", [True, False])
def test_history_outside_the_scope_has_nothing_to_release(
    repository: Path, config: ReleaseConfig, git_environment: dict[str, str], released: bool
) -> None:
    if released:
        git(repository, git_environment, "tag", "v0.1.0")
        git(repository, git_environment, "push", "origin", "refs/tags/v0.1.0")
        (repository / "tracked.txt").write_text("outside\n")
        git(repository, git_environment, "commit", "-am", "fix: outside the scope")
    with pytest.raises(ReleaseError, match="no relevant commits"):
        run_release(
            repository, replace(config, history_paths=("missing",)), git_environment, dry_run=True
        )


def test_override_requires_relevant_history(
    repository: Path, config: ReleaseConfig, git_environment: dict[str, str]
) -> None:
    git(repository, git_environment, "tag", "v0.1.0")
    git(repository, git_environment, "push", "origin", "refs/tags/v0.1.0")
    with pytest.raises(ReleaseError, match="no relevant commits"):
        run_release(repository, config, git_environment, version="2.0.0")
    assert git(repository, git_environment, "tag", "--list") == "v0.1.0"


def test_invalid_interactive_answer_asks_again(
    repository: Path,
    config: ReleaseConfig,
    git_environment: dict[str, str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    answers = iter(("ys", "1.3", "v0.2.0", "y"))
    run_release(repository, config, git_environment, yes=False, prompt=lambda _: next(answers))
    output = capsys.readouterr().out
    assert "Expected a canonical 3-part version, got 'ys'." in output
    assert "Expected a canonical 3-part version, got '1.3'." in output
    assert git(repository, git_environment, "tag", "--list") == "v0.2.0"


def test_missing_terminal_fails_before_preflight(
    repository: Path, config: ReleaseConfig, git_environment: dict[str, str]
) -> None:
    marker = repository.parent / "checked"
    policy = replace(
        config,
        preflight=(command(f"from pathlib import Path; Path({str(marker)!r}).touch()"),),
        suggest=command(f"from pathlib import Path; Path({str(marker)!r}).touch()"),
    )
    with pytest.raises(ReleaseError, match="Interactive confirmation requires a terminal"):
        run_release(repository, policy, git_environment, yes=False)
    assert marker.exists() is False


@pytest.mark.parametrize("keyword", ["patch", "minor", "major"])
def test_bump_keyword_on_first_release_uses_initial_version(
    repository: Path, config: ReleaseConfig, git_environment: dict[str, str], keyword: str
) -> None:
    run_release(repository, config, git_environment, version=keyword)
    assert git(repository, git_environment, "tag", "--list") == "v0.1.0"


def test_no_automatic_bump_can_be_overridden_interactively(
    repository: Path,
    config: ReleaseConfig,
    git_environment: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    released(repository, git_environment)
    policy = replace(config, suggest=command("print('0.1.0')"))
    answers = iter(("minor", "yes"))
    run_release(repository, policy, git_environment, yes=False, prompt=lambda _: next(answers))
    assert git(repository, git_environment, "tag", "--list").splitlines() == ["v0.1.0", "v0.2.0"]


def test_report_encodes_links_and_keeps_default_message_plain(
    config: ReleaseConfig,
    capsys: pytest.CaptureFixture[str],
) -> None:
    policy = replace(config, repository="owner/project", workflow="release.yml", draft=True)
    report_published(policy, "release/0.1.0", "1234")
    assert capsys.readouterr().out.splitlines() == [
        "Pushed release/0.1.0 at 1234.",
        "Version tag pushed.",
        "Tag: https://github.com/owner/project/releases/tag/release%2F0.1.0",
        "Watch the workflow for release/0.1.0: https://github.com/owner/project/actions/workflows/release.yml?query=branch%3Arelease%2F0.1.0",
        "Review and publish the draft when the workflow finishes: https://github.com/owner/project/releases",
    ]


def test_report_links_to_draft_without_waiting_for_a_workflow(
    config: ReleaseConfig,
    capsys: pytest.CaptureFixture[str],
) -> None:
    policy = replace(config, repository="owner/project", draft=True)
    report_published(policy, "v0.1.0", "1234")
    assert (
        "Review and publish the draft when it is ready: https://github.com/owner/project/releases"
        in capsys.readouterr().out.splitlines()
    )


def test_report_labels_custom_message_as_workflow_expectation(
    config: ReleaseConfig,
    capsys: pytest.CaptureFixture[str],
) -> None:
    policy = replace(
        config,
        repository="owner/project",
        workflow="release.yml",
        success_message="the example crate on crates.io and a GitHub release",
    )
    report_published(policy, "v0.1.0", "1234")
    assert capsys.readouterr().out.splitlines() == [
        "Pushed v0.1.0 at 1234.",
        "Expected from the release workflow: the example crate on crates.io and a GitHub release",
        "Tag: https://github.com/owner/project/releases/tag/v0.1.0",
        "Watch the workflow for v0.1.0: https://github.com/owner/project/actions/workflows/release.yml?query=branch%3Av0.1.0",
    ]


def test_report_prints_custom_message_without_implying_a_workflow(
    config: ReleaseConfig,
    capsys: pytest.CaptureFixture[str],
) -> None:
    policy = replace(config, success_message="Version tag for Swift Package Manager consumers")
    report_published(policy, "v0.1.0", "1234")
    assert capsys.readouterr().out.splitlines() == [
        "Pushed v0.1.0 at 1234.",
        "Version tag for Swift Package Manager consumers",
    ]


def test_hook_cannot_hide_undeclared_gitlink_change(
    repository: Path, config: ReleaseConfig, git_environment: dict[str, str]
) -> None:
    original = git(repository, git_environment, "rev-parse", "HEAD")
    (repository / "module").mkdir()
    git(
        repository,
        git_environment,
        "update-index",
        "--add",
        "--cacheinfo",
        f"160000,{original},module",
    )
    git(repository, git_environment, "commit", "-m", "chore: add gitlink")
    next_target = git(repository, git_environment, "rev-parse", "HEAD")
    git(repository, git_environment, "config", "diff.ignoreSubmodules", "all")
    hook(
        repository,
        "pre-commit",
        f"import subprocess\nsubprocess.run(['git','update-index','--cacheinfo','160000,{next_target},module'],check=True)",
    )
    with pytest.raises(ReleaseError, match="undeclared paths: 'module'"):
        run_release(repository, replace(config, stages=(stage(),)), git_environment)
    assert git(repository, git_environment, "tag", "--list") == ""


def test_stage_failure_reports_what_preparation_left(
    repository: Path, config: ReleaseConfig, git_environment: dict[str, str]
) -> None:
    before = git(repository, git_environment, "rev-parse", "HEAD")
    failing = Stage(
        ("notes.txt",),
        (
            command(
                "from pathlib import Path; Path('notes.txt').write_text('x'); raise SystemExit(4)"
            ),
        ),
        (),
        "chore: notes",
    )
    with pytest.raises(ReleaseError) as raised:
        run_release(repository, replace(config, stages=(stage(), failing)), git_environment)
    after = git(repository, git_environment, "rev-parse", "HEAD")
    assert str(raised.value).splitlines()[-1] == (
        "Curtains did not push the release. "
        f"Branch main moved from {before[:12]} to {after[:12]} (1 new commit); "
        "uncommitted changes: 'notes.txt'."
    )


def test_untouched_failure_reports_clean_state(
    repository: Path, config: ReleaseConfig, git_environment: dict[str, str]
) -> None:
    failing = replace(stage(), commands=(command("raise SystemExit(4)"),))
    with pytest.raises(ReleaseError) as raised:
        run_release(repository, replace(config, stages=(failing,)), git_environment)
    assert str(raised.value).splitlines()[-1] == (
        "Curtains did not push the release. Branch main is unchanged; the worktree is clean."
    )


@pytest.mark.parametrize("commit_after", [False, True])
def test_stage_detaching_head_is_reported(
    repository: Path, config: ReleaseConfig, git_environment: dict[str, str], commit_after: bool
) -> None:
    script = "git checkout -q --detach" + (
        " && git commit -q --allow-empty -m detached" if commit_after else ""
    )
    detach = replace(stage(), commands=(("sh", "-c", script),))
    with pytest.raises(ReleaseError) as raised:
        run_release(repository, replace(config, stages=(detach,)), git_environment)
    head = git(repository, git_environment, "rev-parse", "HEAD")
    assert str(raised.value).splitlines() == [
        "Preparation changed HEAD or switched branches; inspect local artifacts.",
        (
            "Curtains did not push the release. Branch main is unchanged; "
            f"HEAD is detached at {head[:12]}; the worktree is clean."
        ),
    ]


def test_stage_deleting_release_branch_is_reported(
    repository: Path, config: ReleaseConfig, git_environment: dict[str, str]
) -> None:
    delete = replace(
        stage(), commands=(("sh", "-c", "git checkout -q --detach && git branch -q -D main"),)
    )
    with pytest.raises(ReleaseError) as raised:
        run_release(repository, replace(config, stages=(delete,)), git_environment)
    head = git(repository, git_environment, "rev-parse", "HEAD")
    assert str(raised.value).splitlines() == [
        "Preparation changed HEAD or switched branches; inspect local artifacts.",
        (
            "Curtains did not push the release. Branch main was deleted; "
            f"HEAD is detached at {head[:12]}; the worktree is clean."
        ),
    ]


def test_stage_rewriting_history_reports_move_without_count(
    repository: Path, config: ReleaseConfig, git_environment: dict[str, str]
) -> None:
    before = git(repository, git_environment, "rev-parse", "HEAD")
    rewrite = command(
        "import subprocess; tree = subprocess.run(['git', 'write-tree'], "
        "capture_output=True, text=True, check=True).stdout.strip(); "
        "root = subprocess.run(['git', 'commit-tree', tree, '-m', 'root'], "
        "capture_output=True, text=True, check=True).stdout.strip(); "
        "subprocess.run(['git', 'reset', '--soft', root], check=True)"
    )
    with pytest.raises(ReleaseError) as raised:
        run_release(
            repository,
            replace(config, stages=(replace(stage(), commands=(rewrite,)),)),
            git_environment,
        )
    after = git(repository, git_environment, "rev-parse", "HEAD")
    assert str(raised.value).splitlines()[-1] == (
        "Curtains did not push the release. "
        f"Branch main moved from {before[:12]} to {after[:12]}; the worktree is clean."
    )


def test_tag_left_by_failed_preparation_is_reported(
    repository: Path, config: ReleaseConfig, git_environment: dict[str, str]
) -> None:
    sneaky = stage(checks=(("git", "tag", "-a", "-m", "early", "v0.1.0"),))
    with pytest.raises(ReleaseError, match=r"only local: v0\.1\.0") as raised:
        run_release(repository, replace(config, stages=(sneaky,)), git_environment)
    assert (
        str(raised.value)
        .splitlines()[-1]
        .endswith("(1 new commit); local tag v0.1.0 was created; the worktree is clean.")
    )


@pytest.mark.parametrize("left", ["nothing", "commit", "file"])
def test_interrupted_preparation_reports_leftovers(
    repository: Path,
    config: ReleaseConfig,
    git_environment: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    left: str,
) -> None:
    before = git(repository, git_environment, "rev-parse", "HEAD")

    def interrupted(*_: object, **__: object) -> None:
        if left == "commit":
            git(repository, git_environment, "commit", "--allow-empty", "-m", "chore: prepare")
        if left == "file":
            (repository / "tracked.txt").write_text("partial")
        raise KeyboardInterrupt

    monkeypatch.setattr("curtaincall.release.prepare", interrupted)
    cancelled = raised_by(lambda: run_release(repository, config, git_environment))
    after = git(repository, git_environment, "rev-parse", "HEAD")
    expected = {
        "nothing": "Branch main is unchanged; the worktree is clean.",
        "commit": f"Branch main moved from {before[:12]} to {after[:12]} (1 new commit); "
        "the worktree is clean.",
        "file": "Branch main is unchanged; uncommitted changes: 'tracked.txt'.",
    }[left]
    assert isinstance(cancelled, ReleaseCancelled)
    assert str(cancelled) == f"Release cancelled before the push. {expected}"
    assert cancelled.left_changes is (left != "nothing")


def interrupt_inspection(monkeypatch: pytest.MonkeyPatch, first: BaseException) -> None:
    def interrupted(*_: object, **__: object) -> None:
        raise first

    def interrupted_again(*_: object) -> frozenset[str]:
        raise KeyboardInterrupt

    monkeypatch.setattr("curtaincall.release.prepare", interrupted)
    monkeypatch.setattr("curtaincall.leftovers.changed_paths", interrupted_again)


def test_second_interrupt_during_cancellation_keeps_cancellation(
    repository: Path,
    config: ReleaseConfig,
    git_environment: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    interrupt_inspection(monkeypatch, KeyboardInterrupt())
    cancelled = raised_by(lambda: run_release(repository, config, git_environment))
    assert isinstance(cancelled, ReleaseCancelled)
    assert str(cancelled) == f"Release cancelled before the push. {FALLBACK}"
    assert cancelled.left_changes is True


def test_interrupt_during_failure_inspection_keeps_failure(
    repository: Path,
    config: ReleaseConfig,
    git_environment: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    interrupt_inspection(monkeypatch, ReleaseError("stage failed"))
    failed = raised_by(lambda: run_release(repository, config, git_environment))
    assert isinstance(failed, ReleaseError)
    assert str(failed) == f"stage failed\nCurtains did not push the release. {FALLBACK}"


def test_leftover_inspection_failure_keeps_original_error(
    repository: Path,
    config: ReleaseConfig,
    git_environment: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken(*_: object) -> frozenset[str]:
        raise ReleaseError("inspection broke")

    monkeypatch.setattr("curtaincall.leftovers.changed_paths", broken)
    failing = replace(stage(), commands=(command("raise SystemExit(4)"),))
    with pytest.raises(ReleaseError) as raised:
        run_release(repository, replace(config, stages=(failing,)), git_environment)
    assert str(raised.value).splitlines()[0].endswith("'raise SystemExit(4)' failed (4)")
    assert str(raised.value).splitlines()[-1] == f"Curtains did not push the release. {FALLBACK}"


@pytest.mark.parametrize(
    "found, expected",
    [
        (leftovers(), "Branch main is unchanged; the worktree is clean."),
        (
            leftovers(
                tip=MOVED_ID,
                new_commits=2,
                head=MOVED_ID,
                head_ref="refs/heads/other",
                tag="v1.0.0",
                uncommitted=frozenset({"b.txt", "a.txt"}),
            ),
            (
                f"Branch main moved from {START_ID[:12]} to {MOVED_ID[:12]} (2 new commits); "
                f"HEAD is on branch 'other' at {MOVED_ID[:12]}; local tag v1.0.0 was created; "
                "uncommitted changes: 'a.txt', 'b.txt'."
            ),
        ),
        (
            leftovers(tip=None, head=MOVED_ID, head_ref=None),
            f"Branch main was deleted; HEAD is detached at {MOVED_ID[:12]}; the worktree is clean.",
        ),
        (
            leftovers(head=None, head_ref="refs/heads/x\u009b2J\u202eevil"),
            (
                "Branch main is unchanged; HEAD is on branch 'x\\x9b2J\\u202eevil'; "
                "the worktree is clean."
            ),
        ),
        (
            leftovers(tip=MOVED_ID, uncommitted=frozenset({f"{index}.txt" for index in range(7)})),
            (
                f"Branch main moved from {START_ID[:12]} to {MOVED_ID[:12]}; uncommitted changes: "
                "'0.txt', '1.txt', '2.txt', '3.txt', '4.txt' and 2 more."
            ),
        ),
        (
            leftovers(uncommitted=frozenset({"new\nline\x1b[2J"})),
            "Branch main is unchanged; uncommitted changes: 'new\\nline\\x1b[2J'.",
        ),
        (None, FALLBACK),
    ],
)
def testdescribe_leftovers(found: Leftovers | None, expected: str) -> None:
    assert describe_leftovers(found) == expected


@pytest.mark.parametrize(
    "found, changed",
    [
        (leftovers(), False),
        (leftovers(tip=MOVED_ID), True),
        (leftovers(head_ref=None), True),
        (leftovers(head_ref="refs/heads/other"), True),
        (leftovers(tag="v1.0.0"), True),
        (leftovers(uncommitted=frozenset({"a.txt"})), True),
    ],
)
def test_leftovers_changed(found: Leftovers, changed: bool) -> None:
    assert found.changed is changed


def test_state_changes_name_each_difference() -> None:
    reviewed = state(
        remote=(
            ("refs/heads/main", START_ID),
            ("refs/tags/v1.0.0", START_ID),
            ("refs/tags/v1.0.0^{}", START_ID),
        ),
        tags=(TagState("v1.0.0", START_ID, START_ID, (1, 0, 0)),),
    )
    current = state(
        head=MOVED_ID,
        origin="elsewhere.git",
        remote=(("refs/heads/main", MOVED_ID), ("refs/tags/v1.1.0", MOVED_ID)),
        tags=(TagState("v1.0.0", MOVED_ID, MOVED_ID, (1, 0, 0)),),
    )
    assert _state_changes(reviewed, current, START_ID) == [
        f"HEAD moved from {START_ID[:12]} to {MOVED_ID[:12]}",
        "origin's URL changed",
        f"origin's tag v1.1.0 appeared at {MOVED_ID[:12]}",
        f"origin's tag v1.0.0 was deleted (was {START_ID[:12]})",
        f"origin's main moved from {START_ID[:12]} to {MOVED_ID[:12]}",
        f"local tag v1.0.0 moved from {START_ID[:12]} to {MOVED_ID[:12]}",
    ]


RELEASE_DAY = datetime(2026, 12, 2, 23, 30, tzinfo=UTC).timestamp()


@pytest.fixture
def far_east(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("TZ", "Pacific/Kiritimati")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def with_changelog(
    config: ReleaseConfig, path: str = "CHANGELOG.md", first: Stage | None = None
) -> ReleaseConfig:
    return replace(config, changelog=path, stages=(first or stage(files=("tracked.txt", path)),))


def released_without_a_bump(root: Path, environment: dict[str, str], changelog: str) -> None:
    git(root, environment, "tag", "-a", "-m", "previous", "v0.1.0")
    git(root, environment, "push", "origin", "refs/tags/v0.1.0")
    commit_changelog(root, environment, changelog, "chore: draft notes")


@pytest.mark.usefixtures("far_east")
def test_release_commit_carries_the_changelog_entry(
    repository: Path, config: ReleaseConfig, git_environment: dict[str, str]
) -> None:
    released(repository, git_environment)
    commit_changelog(
        repository,
        git_environment,
        "# Changelog\n\n## 0.1.0 - 2026-11-01\n\n- First\n",
        "feat: add a changelog",
    )
    git(repository, git_environment, "commit", "--allow-empty", "-m", "chore: tidy")
    git(repository, git_environment, "commit", "--allow-empty", "-m", "feat: add notes")
    run_release(repository, with_changelog(config), git_environment, clock=lambda: RELEASE_DAY)
    assert git(repository, git_environment, "log", "-1", "--format=%s", "v0.2.0") == (
        "chore: prepare 0.2.0"
    )
    assert git(repository, git_environment, "show", "v0.2.0:CHANGELOG.md") == (
        "# Changelog\n\n"
        "## 0.2.0 - 2026-12-02\n\n"
        "### Features\n\n- Add a changelog\n- Add notes\n\n"
        "### Fixes\n\n- Improve\n\n"
        "## 0.1.0 - 2026-11-01\n\n- First"
    )
    assert git(repository, git_environment, "status", "--porcelain") == ""


def test_first_stage_commands_run_on_a_clean_tree_and_checks_see_the_entry(
    repository: Path, config: ReleaseConfig, git_environment: dict[str, str]
) -> None:
    released(repository, git_environment)
    clean = (
        "import subprocess; from pathlib import Path; "
        "assert subprocess.run(['git', 'status', '--porcelain'], capture_output=True, "
        "check=True).stdout == b''; Path('tracked.txt').write_text('{version}')"
    )
    entry = "from pathlib import Path; assert '## 0.1.1 - ' in Path('CHANGELOG.md').read_text()"
    first = stage(clean, files=("tracked.txt", "CHANGELOG.md"), checks=(command(entry),))
    run_release(repository, with_changelog(config, first=first), git_environment)
    assert git(
        repository, git_environment, "show", "--name-only", "--format=", "v0.1.1^{commit}"
    ) == ("CHANGELOG.md\ntracked.txt")


def test_first_release_creates_the_changelog_in_a_subdirectory(
    repository: Path, config: ReleaseConfig, git_environment: dict[str, str]
) -> None:
    (repository / "python").mkdir()
    run_release(
        repository,
        with_changelog(config, "python/CHANGELOG.md"),
        git_environment,
        clock=lambda: RELEASE_DAY,
    )
    assert git(repository, git_environment, "show", "v0.1.0:python/CHANGELOG.md") == (
        f"{NEW_CHANGELOG}## 0.1.0 - 2026-12-02\n\n### Features\n\n- Initial"
    )


def test_dry_run_prints_the_changelog_entry_without_writing(
    repository: Path,
    config: ReleaseConfig,
    git_environment: dict[str, str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    released(repository, git_environment)
    run_release(
        repository, with_changelog(config), git_environment, dry_run=True, clock=lambda: RELEASE_DAY
    )
    assert capsys.readouterr().out.splitlines()[-10:] == [
        "",
        "Changelog entry for CHANGELOG.md:",
        "",
        "## 0.1.1 - 2026-12-02",
        "",
        "### Fixes",
        "",
        "- Improve",
        "",
        "Dry run: checks, preparation, tagging and publication skipped.",
    ]
    assert (repository / "CHANGELOG.md").exists() is False


@pytest.mark.parametrize(
    "text, message",
    [
        (
            "# Changelog\n\n## Unreleased\n\n- Draft\n",
            "^CHANGELOG.md starts with an Unreleased section; ",
        ),
        (
            "# Changelog\n\n## 0.1.1 - 2026-12-01\n\n- Early\n",
            r"^CHANGELOG.md already has an entry for 0\.1\.1\.$",
        ),
    ],
)
@pytest.mark.parametrize("dry_run", [False, True])
def test_unusable_changelog_stops_the_release_before_preflight(
    repository: Path,
    config: ReleaseConfig,
    git_environment: dict[str, str],
    dry_run: bool,
    text: str,
    message: str,
) -> None:
    released(repository, git_environment)
    commit_changelog(repository, git_environment, text, "chore: draft notes")
    marker = repository.parent / "marker"
    trap = command(f"from pathlib import Path; Path({str(marker)!r}).write_text('ran')")
    before = inspect_repository(repository, config, git_environment)
    with pytest.raises(ReleaseError, match=message):
        run_release(
            repository,
            replace(with_changelog(config), preflight=(trap,)),
            git_environment,
            dry_run=dry_run,
        )
    assert marker.exists() is False
    assert inspect_repository(repository, config, git_environment) == before


def test_interactive_release_shows_and_writes_the_chosen_version(
    repository: Path,
    config: ReleaseConfig,
    git_environment: dict[str, str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    released(repository, git_environment)
    answers = iter(("0.3.0", "y"))
    shown: list[str] = []

    def answer(_: str) -> str:
        shown.append(capsys.readouterr().out)
        return next(answers)

    run_release(
        repository,
        with_changelog(config),
        git_environment,
        yes=False,
        prompt=answer,
        clock=lambda: RELEASE_DAY,
    )
    assert "Changelog entry for CHANGELOG.md:\n\n## 0.1.1 - 2026-12-02\n" in shown[0]
    assert "Changelog entry for CHANGELOG.md:\n\n## 0.3.0 - 2026-12-02\n" in shown[1]
    assert git(repository, git_environment, "show", "v0.3.0:CHANGELOG.md") == (
        f"{NEW_CHANGELOG}## 0.3.0 - 2026-12-02\n\n### Fixes\n\n- Improve"
    )


def test_chosen_version_with_an_entry_is_asked_again(
    repository: Path,
    config: ReleaseConfig,
    git_environment: dict[str, str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    released(repository, git_environment)
    commit_changelog(
        repository,
        git_environment,
        "# Changelog\n\n## 0.3.0 - 2026-11-01\n\n- Planned\n",
        "chore: plan notes",
    )
    answers = iter(("0.3.0", "0.4.0", "y"))
    shown: list[str] = []

    def answer(_: str) -> str:
        shown.append(capsys.readouterr().out)
        return next(answers)

    run_release(repository, with_changelog(config), git_environment, yes=False, prompt=answer)
    assert shown[1].startswith("CHANGELOG.md already has an entry for 0.3.0.\n")
    assert git(repository, git_environment, "tag", "--list") == "v0.1.0\nv0.4.0"


def test_unreleased_changelog_without_a_bump_stops_before_preflight(
    repository: Path, config: ReleaseConfig, git_environment: dict[str, str]
) -> None:
    released_without_a_bump(
        repository, git_environment, "# Changelog\n\n## Unreleased\n\n- Draft\n"
    )
    marker = repository.parent / "marker"
    trap = command(f"from pathlib import Path; Path({str(marker)!r}).write_text('ran')")
    before = inspect_repository(repository, config, git_environment)
    with pytest.raises(ReleaseError, match=r"^CHANGELOG\.md starts with an Unreleased section; "):
        run_release(
            repository,
            replace(with_changelog(config), preflight=(trap,)),
            git_environment,
            yes=False,
            prompt=lambda _: "0.2.0",
        )
    assert marker.exists() is False
    assert inspect_repository(repository, config, git_environment) == before


def test_unattended_release_without_a_bump_reports_nothing_to_release(
    repository: Path, config: ReleaseConfig, git_environment: dict[str, str]
) -> None:
    released_without_a_bump(
        repository, git_environment, "# Changelog\n\n## Unreleased\n\n- Draft\n"
    )
    with pytest.raises(NothingToRelease, match=r"^No automatic release; "):
        run_release(repository, with_changelog(config), git_environment)


def test_later_stages_commit_after_the_changelog_stage(
    repository: Path, config: ReleaseConfig, git_environment: dict[str, str]
) -> None:
    released(repository, git_environment)
    entry = "from pathlib import Path; assert '## 0.1.1 - ' in Path('CHANGELOG.md').read_text()"
    later = stage(
        "from pathlib import Path; Path('next.txt').write_text('{version}')",
        files=("next.txt",),
        checks=(command(entry),),
    )
    policy = replace(with_changelog(config), stages=(*with_changelog(config).stages, later))
    run_release(repository, policy, git_environment)
    assert [
        git(repository, git_environment, "show", "--name-only", "--format=", revision)
        for revision in ("v0.1.1^{commit}~1", "v0.1.1^{commit}")
    ] == ["CHANGELOG.md\ntracked.txt", "next.txt"]
