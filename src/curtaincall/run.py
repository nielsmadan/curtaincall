import os
import sys
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Final

from curtaincall.errors import ReleaseError, short_id
from curtaincall.git import worktree_root
from curtaincall.ledger import (
    ROOT_DIRECTORY,
    Pass,
    forget_pass,
    ledger_path,
    record_pass,
    tree_if_clean,
)
from curtaincall.models import Clock, Command
from curtaincall.process import command_environment, run_streaming

USAGE: Final = "usage: curtains run [--] COMMAND [ARGUMENT ...]"
_HELP: Final = (
    f"{USAGE}\n\n"
    "Run COMMAND in the current directory and, when it succeeds on a clean worktree that it\n"
    "leaves unchanged, record that HEAD's tree passed it. Release preflight skips a command\n"
    "recorded at the worktree root for the same tree and command within the last 4 hours.\n"
    "COMMAND's exit status is returned.\n"
)
_MISSING: Final = "curtains run: error: the following arguments are required: COMMAND"


def _command(arguments: list[str]) -> Command:
    return tuple(arguments[1:] if arguments[:1] == ["--"] else arguments)


def _exit_code(returncode: int) -> int:
    return 128 - returncode if returncode < 0 else returncode


def _execute(command: Command, start: Path, environment: Mapping[str, str]) -> int:
    try:
        return _exit_code(run_streaming(start, command, environment))
    except ReleaseError as error:
        print(f"curtains: {error}", file=sys.stderr)
        return 127


def _recorded(entry: Pass) -> str:
    where = (
        ""
        if entry.directory == ROOT_DIRECTORY
        else f" in {entry.directory}; release preflight only uses passes from the worktree root"
    )
    return f"recorded a pass for tree {short_id(entry.tree)}{where}"


def _record(
    root: Path, path: Path, entry: Pass | None, environment: Mapping[str, str], clock: Clock
) -> str:
    if entry is None:
        return "not recorded: the worktree had uncommitted or untracked changes, or no commit"
    if tree_if_clean(root, environment) != entry.tree:
        return "not recorded: the command changed the worktree"
    reason = record_pass(path, entry, clock())
    return _recorded(entry) if reason is None else f"not recorded: {reason}"


def run(command: Command, start: Path, source: Mapping[str, str], clock: Clock) -> int:
    environment = command_environment(source)
    root = worktree_root(start, environment)
    path = ledger_path(root, environment)
    tree = tree_if_clean(root, environment)
    directory = start.resolve().relative_to(root).as_posix()
    entry = None if tree is None else Pass(tree, command, directory, clock())
    if entry is not None:
        reason = forget_pass(path, entry.key, entry.passed_at)
        if reason is not None:
            print(f"curtains: could not forget the earlier pass: {reason}", file=sys.stderr)
    code = _execute(command, start, environment)
    if code:
        return code
    print(f"curtains: {_record(root, path, entry, environment, clock)}", file=sys.stderr)
    return 0


def main(argv: Sequence[str]) -> int:
    arguments = list(argv)
    if arguments[:1] in (["-h"], ["--help"]):
        print(_HELP, end="")
        return 0
    command = _command(arguments)
    if not command:
        print(f"{USAGE}\n{_MISSING}", file=sys.stderr)
        return 2
    try:
        return run(command, Path.cwd(), os.environ, time.time)
    except KeyboardInterrupt:
        print("curtains: interrupted", file=sys.stderr)
        return 130
    except ReleaseError as error:
        print(f"curtains: {error}", file=sys.stderr)
        return 1
