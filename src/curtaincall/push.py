import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Literal

from curtaincall.errors import ReleaseCancelled, ReleaseError, name_list, short_id
from curtaincall.git import (
    OBJECT_ID,
    branch_ref,
    git_command,
    git_process,
    head_commit,
    head_ref,
    is_ancestor,
    resolve_revision,
    signs_commits,
    tag_ref,
)
from curtaincall.models import ReleaseConfig
from curtaincall.process import process_failure

PUSH_ATTEMPTS: Final = 3

type BranchAction = Literal["push", "merge", "rewritten"]


@dataclass(frozen=True, slots=True)
class Release:
    commit: str
    tag: str
    tag_object: str


@dataclass(frozen=True, slots=True)
class _Remote:
    tip: str | None
    tagged: bool


def branch_action(
    tip: str, reviewed_tip: str, *, reviewed_in_tip: bool, tip_in_release: bool
) -> BranchAction:
    if tip == reviewed_tip:
        return "push"
    if not reviewed_in_tip:
        return "rewritten"
    return "push" if tip_in_release else "merge"


def push(
    root: Path,
    origin: str,
    targets: Mapping[str, str],
    environment: Mapping[str, str],
    *,
    lease: tuple[str, str] | None = None,
) -> None:
    try:
        git_command(
            root,
            (
                "push",
                "--no-verify",
                "--atomic",
                "--no-follow-tags",
                "--recurse-submodules=no",
                *(() if lease is None else (f"--force-with-lease={lease[0]}:{lease[1]}",)),
                "--",
                origin,
                *(f"{object_id}:{ref}" for ref, object_id in targets.items()),
            ),
            environment,
            capture=False,
        )
    except (ReleaseError, KeyboardInterrupt) as error:
        raise ReleaseError(
            f"{error}\nPublication failed; local commits and tag are preserved. "
            "The remote outcome may be uncertain: inspect remote refs before taking further action."
        ) from error


def _remote(
    root: Path, origin: str, config: ReleaseConfig, tag: str, environment: Mapping[str, str]
) -> _Remote:
    branch, tagged = branch_ref(config.branch), tag_ref(tag)
    output = git_command(root, ("ls-remote", "--", origin, branch, tagged), environment)
    refs = {
        ref: object_id
        for object_id, _, ref in (line.partition("\t") for line in output.splitlines())
    }
    tip = refs.get(branch)
    if tip is not None and OBJECT_ID.fullmatch(tip) is None:
        raise ReleaseError(f"Origin reported an invalid object for {config.branch}: {tip!r}")
    return _Remote(tip, tagged in refs)


def fetch_branch(
    root: Path, origin: str, config: ReleaseConfig, environment: Mapping[str, str]
) -> None:
    git_command(
        root,
        (
            "fetch",
            "--quiet",
            "--no-tags",
            "--no-recurse-submodules",
            "--no-write-fetch-head",
            "--",
            origin,
            branch_ref(config.branch),
        ),
        environment,
    )


def _require_object(
    root: Path, origin: str, config: ReleaseConfig, tip: str, environment: Mapping[str, str]
) -> None:
    if resolve_revision(root, f"{tip}^{{commit}}", environment) is not None:
        return
    fetch_branch(root, origin, config, environment)
    if resolve_revision(root, f"{tip}^{{commit}}", environment) is None:
        raise ReleaseError(f"Origin's {config.branch} moved again while fetching {short_id(tip)}.")


def _merge_commit(
    root: Path,
    config: ReleaseConfig,
    release: Release,
    environment: Mapping[str, str],
    *,
    tip: str,
) -> str:
    result = git_process(
        root,
        ("merge-tree", "--write-tree", "-z", "--name-only", "--no-messages", tip, release.commit),
        environment,
    )
    fields = [field for field in result.stdout.split("\0") if field]
    if result.code == 1:
        names = fields[1:]
        where = f" in {name_list(names)}" if names else ""
        raise ReleaseError(
            f"Merging the release into origin's {config.branch} at {short_id(tip)} "
            f"conflicts{where}."
        )
    if result.code:
        raise ReleaseError(process_failure("git merge-tree", result))
    tree = fields[0]
    return git_command(
        root,
        (
            "commit-tree",
            *(("--gpg-sign",) if signs_commits(root, environment, sign=config.sign) else ()),
            "-p",
            tip,
            "-p",
            release.commit,
            "-m",
            f"chore: merge release {release.tag} into {config.branch}",
            tree,
        ),
        environment,
    ).strip()


def _branch_commit(  # noqa: PLR0913
    root: Path,
    origin: str,
    config: ReleaseConfig,
    release: Release,
    environment: Mapping[str, str],
    *,
    reviewed_tip: str,
    tip: str,
) -> str:
    if tip != reviewed_tip:
        _require_object(root, origin, config, tip, environment)
    action = branch_action(
        tip,
        reviewed_tip,
        reviewed_in_tip=tip == reviewed_tip or is_ancestor(root, reviewed_tip, tip, environment),
        tip_in_release=is_ancestor(root, tip, release.commit, environment),
    )
    if action == "rewritten":
        raise ReleaseError(
            f"Origin's {config.branch} was rewritten: {short_id(tip)} no longer contains the "
            f"reviewed {short_id(reviewed_tip)}."
        )
    if action == "push":
        return release.commit
    merge = _merge_commit(root, config, release, environment, tip=tip)
    print(
        f"Origin's {config.branch} moved to {short_id(tip)}; merging the release into it.",
        flush=True,
    )
    return merge


def _moved_tip(
    root: Path,
    origin: str,
    config: ReleaseConfig,
    tag: str,
    environment: Mapping[str, str],
    *,
    previous: str,
) -> str | None:
    try:
        remote = _remote(root, origin, config, tag, environment)
    except (ReleaseError, KeyboardInterrupt):
        return None
    if remote.tagged or remote.tip == previous:
        return None
    return remote.tip


def push_release(  # noqa: PLR0913
    root: Path,
    origin: str,
    config: ReleaseConfig,
    release: Release,
    environment: Mapping[str, str],
    *,
    reviewed_tip: str,
    not_pushed: Callable[[], str],
) -> str | None:
    ref = branch_ref(config.branch)

    def targets(commit: str) -> dict[str, str]:
        return {ref: commit, tag_ref(release.tag): release.tag_object}

    if config.on_moved_branch == "fail":
        push(root, origin, targets(release.commit), environment)
        return None
    try:
        tip = _remote(root, origin, config, release.tag, environment).tip
    except KeyboardInterrupt as error:
        raise ReleaseCancelled(
            f"Release cancelled before the push. {not_pushed()}", left_changes=True
        ) from error
    except ReleaseError as error:
        raise ReleaseError(f"{error}\nCurtains did not push the release. {not_pushed()}") from error
    for attempt in range(1, PUSH_ATTEMPTS + 1):
        try:
            if tip is None:
                raise ReleaseError(f"Origin has no {config.branch} branch.")
            commit = _branch_commit(
                root, origin, config, release, environment, reviewed_tip=reviewed_tip, tip=tip
            )
        except KeyboardInterrupt as error:
            raise ReleaseCancelled(
                f"Release cancelled before the push. {not_pushed()}", left_changes=True
            ) from error
        except ReleaseError as error:
            raise ReleaseError(
                f"{error}\nCurtains did not push the release. {not_pushed()}"
            ) from error
        try:
            push(root, origin, targets(commit), environment, lease=(ref, tip))
        except ReleaseError as error:
            moved = (
                None
                if attempt == PUSH_ATTEMPTS or isinstance(error.__cause__, KeyboardInterrupt)
                else _moved_tip(root, origin, config, release.tag, environment, previous=tip)
            )
            if moved is None:
                merged = (
                    ""
                    if commit == release.commit
                    else f"\nThat attempt tried to set {config.branch} to the merge {commit}; "
                    f"check origin's {config.branch} before acting."
                )
                raise ReleaseError(f"{error}{merged}") from error
            print(f"Origin's {config.branch} moved during the push; trying again.", flush=True)
            tip = moved
            continue
        return None if commit == release.commit else commit
    raise AssertionError("unreachable")


def push_tag(
    root: Path,
    origin: str,
    release: Release,
    environment: Mapping[str, str],
) -> None:
    ref = tag_ref(release.tag)
    try:
        git_command(
            root,
            (
                "push",
                "--no-verify",
                "--no-follow-tags",
                "--recurse-submodules=no",
                "--",
                origin,
                f"{release.tag_object}:{ref}",
            ),
            environment,
            capture=False,
        )
    except (ReleaseError, KeyboardInterrupt) as error:
        raise ReleaseError(
            f"{error}\nPublication failed; local tag {release.tag} is preserved. "
            "The remote outcome may be uncertain: inspect origin's tag "
            f"{release.tag} (including its peeled commit) and compare with "
            f"{release.tag_object} (commit {release.commit}) before taking further action."
        ) from error


def fast_forward(
    root: Path,
    config: ReleaseConfig,
    environment: Mapping[str, str],
    *,
    release_commit: str,
    merge: str,
) -> None:
    try:
        moved = (
            head_ref(root, environment) == branch_ref(config.branch)
            and head_commit(root, environment) == release_commit
            and git_process(root, ("merge", "--ff-only", "--quiet", merge), environment).code == 0
        )
    except (ReleaseError, KeyboardInterrupt):
        moved = False
    if not moved:
        print(
            f"Could not fast-forward the local {config.branch} to the pushed merge "
            f"{short_id(merge)}; pull origin's {config.branch} to pick it up.",
            file=sys.stderr,
        )
