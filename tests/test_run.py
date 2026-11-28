import subprocess
import sys
from pathlib import Path

import pytest

from curtaincall.ledger import Pass, ledger_path, record_pass
from curtaincall.run import main, run
from tests.helpers import commit, git, passes

pytestmark = pytest.mark.integration

NOW = 1_000_000.0
USAGE = "usage: curtains run [--] COMMAND [ARGUMENT ...]\n"


def invoke(
    directory: Path, environment: dict[str, str], *arguments: str
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        (sys.executable, "-m", "curtaincall", "run", *arguments),
        cwd=directory,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )


def python(code: str) -> tuple[str, ...]:
    return (sys.executable, "-c", code)


def tree(root: Path, environment: dict[str, str]) -> str:
    return git(root, environment, "rev-parse", "HEAD^{tree}")


def test_passing_command_on_a_clean_tree_is_recorded(
    repository: Path, git_environment: dict[str, str]
) -> None:
    result = invoke(repository, git_environment, "--", *python("print('checked')"))
    assert result.returncode == 0
    assert result.stdout == "checked\n"
    current = tree(repository, git_environment)
    assert result.stderr == f"curtains: recorded a pass for tree {current[:12]}\n"
    [recorded] = passes(repository, git_environment)
    assert (recorded.tree, recorded.command, recorded.directory) == (
        current,
        python("print('checked')"),
        ".",
    )
    assert ledger_path(repository, git_environment) == (
        repository / ".git" / "curtains" / "passes.jsonl"
    )


def test_command_without_separator_is_recorded(
    repository: Path, git_environment: dict[str, str]
) -> None:
    assert invoke(repository, git_environment, *python("pass")).returncode == 0
    [recorded] = passes(repository, git_environment)
    assert recorded.command == python("pass")


def test_record_carries_the_start_time(repository: Path, git_environment: dict[str, str]) -> None:
    assert run(python("pass"), repository, git_environment, lambda: NOW) == 0
    assert passes(repository, git_environment) == (
        Pass(tree(repository, git_environment), python("pass"), ".", NOW),
    )


def test_failing_command_returns_its_status_and_records_nothing(
    repository: Path, git_environment: dict[str, str]
) -> None:
    result = invoke(repository, git_environment, "--", *python("raise SystemExit(7)"))
    assert (result.returncode, result.stderr) == (7, "")
    assert ledger_path(repository, git_environment).exists() is False


def test_failing_command_forgets_an_earlier_pass(
    repository: Path, git_environment: dict[str, str]
) -> None:
    check = python("import pathlib, sys; sys.exit(pathlib.Path('../fail').exists())")
    other = Pass("b" * 40, check, ".", NOW)
    assert run(check, repository, git_environment, lambda: NOW) == 0
    assert record_pass(ledger_path(repository, git_environment), other, NOW) is None
    (repository.parent / "fail").write_text("")
    assert run(check, repository, git_environment, lambda: NOW + 60) == 1
    assert passes(repository, git_environment) == (other,)


def test_earlier_pass_is_forgotten_before_the_command_runs(
    repository: Path, git_environment: dict[str, str]
) -> None:
    ledger = ledger_path(repository, git_environment)
    check = python(
        f"import pathlib, sys; sys.exit(pathlib.Path({str(ledger)!r}).read_text() != '')"
    )
    assert (
        record_pass(ledger, Pass(tree(repository, git_environment), check, ".", NOW), NOW) is None
    )
    assert run(check, repository, git_environment, lambda: NOW + 60) == 0


def test_unborn_head_runs_the_command_without_recording(
    tmp_path: Path, git_environment: dict[str, str]
) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()
    git(empty, git_environment, "init", "--quiet")
    result = invoke(empty, git_environment, "--", *python("pass"))
    assert (result.returncode, result.stderr) == (
        0,
        "curtains: not recorded: the worktree had uncommitted or untracked changes, or no commit\n",
    )
    assert ledger_path(empty, git_environment).exists() is False


def test_dirty_tree_runs_the_command_without_recording(
    repository: Path, git_environment: dict[str, str]
) -> None:
    (repository / "untracked.txt").write_text("draft\n")
    result = invoke(repository, git_environment, "--", *python("print('checked')"))
    assert (result.returncode, result.stdout) == (0, "checked\n")
    assert result.stderr == (
        "curtains: not recorded: the worktree had uncommitted or untracked changes, or no commit\n"
    )
    assert ledger_path(repository, git_environment).exists() is False


def test_command_that_changes_the_tree_is_not_recorded(
    repository: Path, git_environment: dict[str, str]
) -> None:
    result = invoke(
        repository, git_environment, "--", *python("open('output.txt', 'w').write('x')")
    )
    assert result.returncode == 0
    assert result.stderr == "curtains: not recorded: the command changed the worktree\n"
    assert ledger_path(repository, git_environment).exists() is False


def test_subdirectory_is_part_of_the_record_and_named(
    repository: Path, git_environment: dict[str, str]
) -> None:
    commit(repository, git_environment, "chore: add sub", "sub/file.txt")
    result = invoke(repository / "sub", git_environment, "--", *python("pass"))
    assert result.stderr.endswith(
        " in sub; release preflight only uses passes from the worktree root\n"
    )
    [recorded] = passes(repository, git_environment)
    assert recorded.directory == "sub"


def test_linked_worktree_shares_the_ledger(
    repository: Path, git_environment: dict[str, str]
) -> None:
    linked = repository.parent / "linked"
    git(repository, git_environment, "worktree", "add", "--detach", str(linked))
    assert run(python("pass"), linked, git_environment, lambda: NOW) == 0
    assert ledger_path(linked, git_environment) == ledger_path(repository, git_environment)
    assert len(passes(repository, git_environment)) == 1


def test_command_runs_without_inherited_git_context(
    repository: Path, git_environment: dict[str, str]
) -> None:
    elsewhere = repository.parent / "elsewhere"
    elsewhere.mkdir()
    check = python("import os, sys; sys.exit('GIT_DIR' in os.environ)")
    environment = {**git_environment, "GIT_DIR": str(elsewhere)}
    assert run(check, repository, environment, lambda: NOW) == 0
    assert len(passes(repository, git_environment)) == 1


def test_missing_command_is_a_usage_error(
    repository: Path, git_environment: dict[str, str]
) -> None:
    for arguments in ((), ("--",)):
        result = invoke(repository, git_environment, *arguments)
        assert (result.returncode, result.stderr) == (
            2,
            f"{USAGE}curtains run: error: the following arguments are required: COMMAND\n",
        )


@pytest.mark.parametrize("option", ["--help", "-h"])
def test_help(tmp_path: Path, git_environment: dict[str, str], option: str) -> None:
    result = invoke(tmp_path, git_environment, option)
    assert result.returncode == 0
    assert result.stdout.startswith(USAGE)
    assert "within the last 4 hours" in result.stdout


def test_unknown_executable_exits_127(repository: Path, git_environment: dict[str, str]) -> None:
    result = invoke(repository, git_environment, "--", "curtaincall-missing-executable")
    assert result.returncode == 127
    assert result.stderr.startswith("curtains: Cannot run curtaincall-missing-executable: ")


def test_signal_status_is_shell_style(repository: Path, git_environment: dict[str, str]) -> None:
    code = "import os, signal; os.kill(os.getpid(), signal.SIGTERM)"
    assert invoke(repository, git_environment, "--", *python(code)).returncode == 143


def test_interruption_reports_and_exits_130(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def interrupted(*_: object) -> int:
        raise KeyboardInterrupt

    monkeypatch.setattr("curtaincall.run.run", interrupted)
    assert main(("--", "true")) == 130
    assert capsys.readouterr().err == "curtains: interrupted\n"


def test_outside_a_repository_fails(tmp_path: Path, git_environment: dict[str, str]) -> None:
    result = invoke(tmp_path, git_environment, "--", *python("pass"))
    assert result.returncode == 1
    assert result.stderr.startswith("curtains: git rev-parse --show-toplevel failed (128): ")
    assert "not a git repository" in result.stderr


def test_unwritable_record_still_returns_the_command_status(
    repository: Path, git_environment: dict[str, str], capsys: pytest.CaptureFixture[str]
) -> None:
    (repository / ".git" / "curtains").write_text("not a directory\n")
    assert run(python("pass"), repository, git_environment, lambda: NOW) == 0
    assert capsys.readouterr().err.startswith("curtains: not recorded: ")
