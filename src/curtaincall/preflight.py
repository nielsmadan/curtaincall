import shlex
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from curtaincall.ledger import (
    ROOT_DIRECTORY,
    Pass,
    PassKey,
    forget_pass,
    last_passed_at,
    ledger_path,
    read_passes,
    record_pass,
    tree_if_clean,
)
from curtaincall.models import Clock, Command
from curtaincall.process import run_command


def describe_age(seconds: float) -> str:
    minutes = int(seconds // 60)
    if minutes < 1:
        return "under a minute ago"
    hours, minutes = divmod(minutes, 60)
    return f"{hours} h {minutes} min ago" if hours else f"{minutes} min ago"


def _passed_note(age: float) -> str:
    return f"passed for this tree {describe_age(age)}"


@dataclass(frozen=True, slots=True)
class Step:
    command: Command
    passed_at: float | None


@dataclass(frozen=True, slots=True)
class Plan:
    tree: str | None
    decided_at: float
    steps: tuple[Step, ...]

    @property
    def checks_any(self) -> bool:
        return any(step.passed_at is None for step in self.steps)


@dataclass(frozen=True, slots=True)
class Preflight:
    root: Path
    commands: tuple[Command, ...]
    recheck: bool
    environment: Mapping[str, str]
    clock: Clock

    def decide(self) -> Plan:
        now = self.clock()
        tree = tree_if_clean(self.root, self.environment)
        passes = read_passes(ledger_path(self.root, self.environment))
        return Plan(
            tree,
            now,
            tuple(
                Step(
                    command,
                    None
                    if self.recheck or tree is None
                    else last_passed_at(
                        passes,
                        PassKey(tree=tree, command=command, directory=ROOT_DIRECTORY),
                        now,
                    ),
                )
                for command in self.commands
            ),
        )

    def describe(self, plan: Plan) -> None:
        for step in plan.steps:
            shown = shlex.join(step.command)
            print(
                f"Would check: {shown}"
                if step.passed_at is None
                else f"Would skip: {shown} ({_passed_note(plan.decided_at - step.passed_at)})"
            )

    def run(self, plan: Plan) -> None:
        path = ledger_path(self.root, self.environment)
        for step in plan.steps:
            shown = shlex.join(step.command)
            if step.passed_at is not None:
                print(
                    f"Skipping: {shown} ({_passed_note(plan.decided_at - step.passed_at)})",
                    flush=True,
                )
                continue
            print(f"Checking: {shown}", flush=True)
            entry = (
                None
                if plan.tree is None
                else Pass(plan.tree, step.command, ROOT_DIRECTORY, self.clock())
            )
            if entry is not None:
                self._report("forget", forget_pass(path, entry.key, entry.passed_at), shown)
            run_command(self.root, step.command, self.environment, capture=False)
            if entry is not None and tree_if_clean(self.root, self.environment) == plan.tree:
                self._report("record", record_pass(path, entry, self.clock()), shown)

    @staticmethod
    def _report(action: str, reason: str | None, shown: str) -> None:
        if reason is not None:
            print(f"Could not {action} the pass of {shown}: {reason}", file=sys.stderr)
