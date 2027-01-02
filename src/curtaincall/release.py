import os
import shlex
import shutil
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Final
from urllib.parse import quote, urlencode

from curtaincall.changelog import Changelog
from curtaincall.config import DEFAULT_SUCCESS_MESSAGE
from curtaincall.errors import (
    NothingToRelease,
    ReleaseCancelled,
    ReleaseError,
    short_id,
)
from curtaincall.git import (
    BRANCH_REFS,
    PEELED,
    TAG_REFS,
    branch_ref,
    changed_paths,
    git_command,
    github_url,
    head_commit,
    object_type,
    tag_ref,
)
from curtaincall.inspection import inspect_candidate, inspect_repository, inspect_snapshot
from curtaincall.leftovers import collect_leftovers, describe_leftovers
from curtaincall.models import (
    Clock,
    PinUpdate,
    PreparedRelease,
    Proposal,
    RefSnapshot,
    ReleaseConfig,
    ReleaseRequest,
    ReleaseState,
    RepositorySnapshot,
    Version,
)
from curtaincall.pins import pending_updates, pin_message, pin_stage
from curtaincall.preflight import Preflight
from curtaincall.prepared import (
    origin_digest,
    policy_key,
    prepared_path,
    read_prepared,
    save_prepared,
)
from curtaincall.process import run_command
from curtaincall.push import Release, fast_forward, push_release
from curtaincall.stages import prepare
from curtaincall.versions import (
    classify,
    format_version,
    make_proposal,
    release_tag,
    select_version,
)

type Prompt = Callable[[str], str]


def _ref_changes(
    before: Mapping[str, str], after: Mapping[str, str], label: Callable[[str], str]
) -> list[str]:
    return [
        *(
            f"{label(name)} appeared at {short_id(after[name])}"
            for name in sorted(after.keys() - before.keys())
        ),
        *(
            f"{label(name)} was deleted (was {short_id(before[name])})"
            for name in sorted(before.keys() - after.keys())
        ),
        *(
            f"{label(name)} moved from {short_id(before[name])} to {short_id(after[name])}"
            for name in sorted(before.keys() & after.keys())
            if before[name] != after[name]
        ),
    ]


def _remote_label(ref: str) -> str:
    if ref.startswith(TAG_REFS):
        return f"origin's tag {ref.removeprefix(TAG_REFS)}"
    return f"origin's {ref.removeprefix(BRANCH_REFS)}"


def _unpeeled(refs: RefSnapshot, ignored: str | None) -> dict[str, str]:
    return {
        ref: object_id for ref, object_id in refs if not ref.endswith(PEELED) and ref != ignored
    }


def _state_changes(
    reviewed: RepositorySnapshot,
    current: RepositorySnapshot,
    head: str,
    *,
    ignored: str | None = None,
) -> list[str]:
    return [
        *(
            [f"HEAD moved from {short_id(head)} to {short_id(current.head)}"]
            if current.head != head
            else []
        ),
        *(["origin's URL changed"] if current.origin != reviewed.origin else []),
        *_ref_changes(
            _unpeeled(reviewed.remote_refs, ignored),
            _unpeeled(current.remote_refs, ignored),
            _remote_label,
        ),
        *_ref_changes(
            {tag.name: tag.object_id for tag in reviewed.local_tags},
            {tag.name: tag.object_id for tag in current.local_tags},
            lambda name: f"local tag {name}",
        ),
    ]


def _revalidate(
    root: Path,
    config: ReleaseConfig,
    reviewed: RepositorySnapshot,
    head: str,
    environment: Mapping[str, str],
    *,
    branch: str | None = None,
) -> None:
    ignored = (
        branch_ref(config.branch) if branch is None and config.on_moved_branch == "merge" else None
    )
    _require_reviewed(
        reviewed,
        inspect_snapshot(root, config, environment, branch=branch),
        head,
        ignored=ignored,
    )


def _require_reviewed(
    reviewed: RepositorySnapshot,
    current: RepositorySnapshot,
    head: str,
    *,
    ignored: str | None,
) -> None:
    changes = _state_changes(reviewed, current, head, ignored=ignored)
    if changes:
        raise ReleaseError(
            f"The reviewed repository state changed ({'; '.join(changes)}); "
            "inspect it and start a new release."
        )


def _require_tools(root: Path, config: ReleaseConfig, environment: Mapping[str, str]) -> None:
    search_path = os.pathsep.join(
        str(root / part) for part in environment.get("PATH", os.defpath).split(os.pathsep)
    )
    for tool in config.tools:
        executable = str(root / tool) if "/" in tool else tool
        if shutil.which(executable, path=search_path) is None:
            raise ReleaseError(f"Required release tool is unavailable: {tool}")


def require_signing(
    root: Path, environment: Mapping[str, str], *, tree: str = "HEAD^{tree}"
) -> None:
    try:
        git_command(root, ("commit-tree", "--gpg-sign", "-m", "Signing check", tree), environment)
    except ReleaseError as error:
        raise ReleaseError(f"The policy requires signing, but Git cannot sign: {error}") from error


_KEEP_PINS: Final = "To release without updating pins, run curtains with --keep-pins."
_DEFERRED_PREFLIGHT: Final = "Preflight: runs after the pin updates"
_DISCARD_PINS: Final = (
    "To release without updating pins, discard the preparation changes and run "
    "curtains with --keep-pins."
)


@dataclass(frozen=True, slots=True)
class _PinPlan:
    updates: tuple[PinUpdate, ...]
    summary: str | None

    @property
    def messages(self) -> tuple[str, ...]:
        return tuple(pin_message(update) for update in self.updates)


def _pin_plan(
    root: Path, config: ReleaseConfig, request: ReleaseRequest, environment: Mapping[str, str]
) -> _PinPlan:
    if not config.pins:
        return _PinPlan((), None)
    if request.keep_pins:
        return _PinPlan((), "Pins: not checked (--keep-pins)")
    try:
        updates = pending_updates(root, config.pins, environment)
    except ReleaseError as error:
        raise ReleaseError(f"{error}\n{_KEEP_PINS}") from error
    summary = "; ".join(
        f"{update.pin.name} {format_version(update.pin.version)} -> {format_version(update.latest)}"
        for update in updates
    )
    return _PinPlan(updates, f"Pins: {summary or 'current'}")


def _preview(
    config: ReleaseConfig,
    state: ReleaseState,
    proposal: Proposal,
    pins: _PinPlan,
    *,
    candidate_branch: str | None = None,
) -> None:
    version = (
        release_tag(config, proposal.version)
        if proposal.version is not None
        else "no automatic bump"
    )
    previous = release_tag(config, state.latest) if state.latest is not None else "first release"
    print(f"\n{config.name}: {previous} -> {version}")
    scope = " (history paths)" if config.history_paths else ""
    since = "previous release" if state.latest else "repository start"
    print(f"Commits since {since}{scope}: {len(state.messages)}")
    branch_label = (
        config.branch
        if candidate_branch is None
        else f"{candidate_branch} (candidate for {config.branch})"
    )
    print(f"Branch: {branch_label}; {state.ahead} commit(s) ahead of origin")
    if config.sign:
        print("Signing: required for preparation commits and the release tag")
    if pins.summary is not None:
        print(pins.summary)
    from_pins = f" ({len(pins.updates)} from pin updates)" if pins.updates else ""
    print(
        f"Changes: {proposal.counts.features} feature(s), "
        f"{proposal.counts.fixes} fix(es){from_pins}, "
        f"{proposal.counts.breaking} breaking change(s)"
    )
    if proposal.suggestion_skipped and config.suggest is not None:
        print(f"Built-in estimate only; dry-run skipped suggestion: {shlex.join(config.suggest)}")
    changes = [(message.partition("\n")[0], classify(message)) for message in state.messages]
    for label, subjects in (
        ("Features", [subject for subject, counts in changes if counts.features]),
        ("Breaking changes", [subject for subject, counts in changes if counts.breaking]),
    ):
        print(f"{label}:" if subjects else f"{label}: none")
        for subject in subjects:
            print(f"  - {subject}")


def _changelog(
    root: Path, config: ReleaseConfig, state: ReleaseState, pins: _PinPlan, clock: Clock
) -> Changelog | None:
    if config.changelog is None:
        return None
    return Changelog(
        root,
        config.changelog,
        datetime.fromtimestamp(clock(), UTC).date().isoformat(),
        (*reversed(state.messages), *pins.messages),
    )


def _describe(changelog: Changelog | None, version: Version | None) -> None:
    if changelog is not None and version is not None:
        print(f"\nChangelog entry for {changelog.path}:\n")
        print(changelog.section(version))


def _check(changelog: Changelog | None, version: Version | None) -> None:
    if changelog is not None:
        changelog.check(version)


def _confirm(  # noqa: PLR0913
    config: ReleaseConfig,
    state: ReleaseState,
    proposal: Proposal,
    prompt: Prompt,
    pins: _PinPlan,
    changelog: Changelog | None,
    *,
    candidate_branch: str | None = None,
    action: str = "Release",
    cancelled_message: str = "Release cancelled.",
) -> Version | None:
    candidate = proposal.version
    _describe(changelog, candidate)
    while True:
        answer = prompt(
            f"{action}? [y/N/version] " if candidate else f"{action} version (Enter cancels): "
        ).strip()
        if not answer or answer.lower() in {"n", "no"}:
            print(cancelled_message)
            return None
        if answer.lower() in {"y", "yes"} and candidate is not None:
            return candidate
        try:
            chosen = select_version(config, answer, state.latest)
            _check(changelog, chosen)
        except ReleaseError as error:
            print(error)
            continue
        candidate = chosen
        _preview(
            config,
            state,
            make_proposal(
                config, state, override=format_version(candidate), pending_messages=pins.messages
            ),
            pins,
            candidate_branch=candidate_branch,
        )
        _describe(changelog, candidate)


def create_tag(
    root: Path, *, sign: bool, head: str, tag: str, environment: Mapping[str, str]
) -> str:
    git_command(
        root,
        ("tag", "--sign" if sign else "--annotate", "-m", f"Release {tag}", "--", tag, head),
        environment,
    )
    tag_object = git_command(root, ("rev-parse", "--verify", tag_ref(tag)), environment).strip()
    if (
        object_type(root, tag_object, environment) != "tag"
        or git_command(root, ("rev-parse", f"{tag_object}^{{commit}}"), environment).strip() != head
    ):
        raise ReleaseError(
            "The new annotated tag does not target the prepared commit; inspect local artifacts."
        )
    return tag_object


def _preflight_after_pins(preflight: Preflight) -> None:
    head = head_commit(preflight.root, preflight.environment)
    try:
        preflight.run(preflight.decide())
    except ReleaseError as error:
        raise ReleaseError(
            f"Preflight failed after the pin updates: {error}\n{_DISCARD_PINS}"
        ) from error
    if head_commit(preflight.root, preflight.environment) != head or changed_paths(
        preflight.root, preflight.environment
    ):
        raise ReleaseError(
            "Preflight changed the repository after the pin updates; inspect local artifacts.\n"
            f"{_DISCARD_PINS}"
        )


def _update_pin(
    root: Path,
    config: ReleaseConfig,
    update: PinUpdate,
    version: Version,
    environment: Mapping[str, str],
    *,
    branch: str | None = None,
) -> None:
    stage = pin_stage(update)
    try:
        prepare(
            root,
            replace(config, stages=(stage,)),
            version,
            sys.executable,
            environment,
            branch=branch,
        )
    except ReleaseError as error:
        raise ReleaseError(
            f"Updating {update.pin.name} to {format_version(update.latest)} failed: {error}\n"
            f"{_DISCARD_PINS}"
        ) from error


def _prepare_and_tag(
    root: Path,
    config: ReleaseConfig,
    reviewed: RepositorySnapshot,
    version: Version,
    environment: Mapping[str, str],
    prepare_release_steps: Callable[[], None],
) -> Release:
    tag = release_tag(config, version)
    try:
        prepare_release_steps()
        prepared = head_commit(root, environment)
        _revalidate(root, config, reviewed, prepared, environment)
        return Release(
            prepared,
            tag,
            create_tag(root, sign=config.sign, head=prepared, tag=tag, environment=environment),
        )
    except (KeyboardInterrupt, ReleaseError) as error:
        leftovers = collect_leftovers(
            root, branch=config.branch, start=reviewed.head, tag=tag, environment=environment
        )
        description = describe_leftovers(leftovers)
        if isinstance(error, KeyboardInterrupt):
            raise ReleaseCancelled(
                f"Release cancelled before the push. {description}",
                left_changes=leftovers is None or leftovers.changed,
            ) from error
        raise ReleaseError(f"{error}\nCurtains did not push the release. {description}") from error


def report_published(
    config: ReleaseConfig, tag: str, head: str, *, merge: str | None = None
) -> None:
    print(f"Pushed {tag} at {head}.")
    if merge is not None:
        print(f"Origin's {config.branch} moved during the release; pushed the merge {merge}.")
    # The default message describes the push itself, so only custom text becomes a workflow expectation.
    if config.workflow is not None and config.success_message != DEFAULT_SUCCESS_MESSAGE:
        print(f"Expected from the release workflow: {config.success_message}")
    else:
        print(config.success_message)
    if config.repository is not None:
        base = github_url(config.repository)
        print(f"Tag: {base}/releases/tag/{quote(tag, safe='')}")
        if config.workflow is not None:
            query = urlencode({"query": "branch:" + tag})
            workflow = quote(config.workflow, safe="")
            print(f"Watch the workflow for {tag}: {base}/actions/workflows/{workflow}?{query}")
        if config.draft:
            when = "the workflow finishes" if config.workflow is not None else "it is ready"
            print(f"Review and publish the draft when {when}: {base}/releases")


def _suggestion(root: Path, config: ReleaseConfig, environment: Mapping[str, str]) -> str | None:
    return (
        None if config.suggest is None else run_command(root, config.suggest, environment).strip()
    )


@dataclass(frozen=True, slots=True)
class _PlannedRelease:
    reviewed: ReleaseState
    pins: _PinPlan
    changelog: Changelog | None
    preflight: Preflight
    deferred: bool
    version: Version


def _plan_release(  # noqa: PLR0913
    root: Path,
    config: ReleaseConfig,
    reviewed: ReleaseState,
    request: ReleaseRequest,
    environment: Mapping[str, str],
    *,
    prompt: Prompt | None,
    clock: Clock,
    candidate_branch: str | None = None,
) -> _PlannedRelease | None:
    pins = _pin_plan(root, config, request, environment)
    if not any(reviewed.messages) and not pins.updates:
        raise ReleaseError("There are no relevant commits to release.")
    use_suggestion = (
        config.suggest is not None and reviewed.latest is not None and request.version is None
    )
    if not request.dry_run:
        _require_tools(root, config, environment)
        if config.sign:
            require_signing(root, environment)
    proposal = make_proposal(
        config,
        reviewed,
        override=request.version,
        suggested=_suggestion(root, config, environment)
        if use_suggestion and not request.dry_run
        else None,
        suggestion_skipped=request.dry_run and use_suggestion,
        pending_messages=pins.messages,
    )
    _preview(config, reviewed, proposal, pins, candidate_branch=candidate_branch)
    changelog = _changelog(root, config, reviewed, pins, clock)
    preflight = Preflight(root, config.preflight, request.recheck, environment, clock)
    deferred = bool(pins.updates and config.preflight)
    if request.dry_run:
        _check(changelog, proposal.version)
        _describe(changelog, proposal.version)
        if deferred:
            print(_DEFERRED_PREFLIGHT)
        else:
            preflight.describe(preflight.decide())
        if candidate_branch is None:
            print("Dry run: checks, preparation, tagging and publication skipped.")
        else:
            print(
                "Dry run: checks and preparation skipped; prepare creates no tag and never pushes."
            )
        return None
    if request.yes and proposal.version is None:
        raise NothingToRelease(
            "No automatic release; supply a version override to release these changes."
        )
    _check(changelog, proposal.version)
    if deferred:
        print(_DEFERRED_PREFLIGHT)
    else:
        plan = preflight.decide()
        preflight.run(plan)
        if plan.checks_any:
            _preview(config, reviewed, proposal, pins, candidate_branch=candidate_branch)
    version = (
        proposal.version
        if request.yes or prompt is None
        else _confirm(
            config,
            reviewed,
            proposal,
            prompt,
            pins,
            changelog,
            candidate_branch=candidate_branch,
            action="Release" if candidate_branch is None else "Prepare release",
            cancelled_message=(
                "Release cancelled."
                if candidate_branch is None
                else "Release preparation cancelled."
            ),
        )
    )
    if version is None:
        return None
    _check(changelog, version)
    return _PlannedRelease(reviewed, pins, changelog, preflight, deferred, version)


def _run_preparation_steps(
    root: Path,
    config: ReleaseConfig,
    planned: _PlannedRelease,
    environment: Mapping[str, str],
    *,
    branch: str | None = None,
) -> None:
    for update in planned.pins.updates:
        _update_pin(root, config, update, planned.version, environment, branch=branch)
    if planned.deferred:
        _preflight_after_pins(planned.preflight)
    prepare(
        root,
        config,
        planned.version,
        sys.executable,
        environment,
        branch=branch,
        first_stage_edit=None
        if planned.changelog is None
        else partial(planned.changelog.write, planned.version),
    )


def release(
    root: Path,
    config: ReleaseConfig,
    request: ReleaseRequest,
    environment: Mapping[str, str],
    *,
    prompt: Prompt | None,
    clock: Clock,
) -> None:
    if not request.dry_run and not request.yes and prompt is None:
        raise ReleaseError(
            "Interactive confirmation requires a terminal; use --yes for unattended releases."
        )
    reviewed = inspect_repository(root, config, environment)
    planned = _plan_release(
        root, config, reviewed, request, environment, prompt=prompt, clock=clock
    )
    if planned is None:
        return
    snapshot = planned.reviewed.snapshot
    _revalidate(root, config, snapshot, snapshot.head, environment)

    prepared = _prepare_and_tag(
        root,
        config,
        snapshot,
        planned.version,
        environment,
        partial(_run_preparation_steps, root, config, planned, environment),
    )

    def not_pushed() -> str:
        return describe_leftovers(
            collect_leftovers(
                root,
                branch=config.branch,
                start=snapshot.head,
                tag=prepared.tag,
                environment=environment,
            )
        )

    merge = push_release(
        root,
        snapshot.origin,
        config,
        prepared,
        environment,
        reviewed_tip=dict(snapshot.remote_refs)[branch_ref(config.branch)],
        not_pushed=not_pushed,
    )
    if merge is not None:
        fast_forward(root, config, environment, release_commit=prepared.commit, merge=merge)
    report_published(config, prepared.tag, prepared.commit, merge=merge)


def prepare_release(  # noqa: PLR0913
    root: Path,
    config_path: Path,
    config: ReleaseConfig,
    request: ReleaseRequest,
    environment: Mapping[str, str],
    *,
    prompt: Prompt | None,
    clock: Clock,
) -> PreparedRelease | None:
    if not request.dry_run and not request.yes and prompt is None:
        raise ReleaseError(
            "Interactive confirmation requires a terminal; use --yes for unattended releases."
        )
    reviewed, candidate_branch = inspect_candidate(root, config, environment)
    planned = _plan_release(
        root,
        config,
        reviewed,
        request,
        environment,
        prompt=prompt,
        clock=clock,
        candidate_branch=candidate_branch,
    )
    if planned is None:
        return None
    snapshot = planned.reviewed.snapshot
    store = prepared_path(root, environment)
    read_prepared(store)
    _revalidate(root, config, snapshot, snapshot.head, environment, branch=candidate_branch)
    tag = release_tag(config, planned.version)
    try:
        _run_preparation_steps(root, config, planned, environment, branch=candidate_branch)
        prepared_commit = head_commit(root, environment)
        _revalidate(root, config, snapshot, prepared_commit, environment, branch=candidate_branch)
        prepared_tree = git_command(
            root, ("rev-parse", "--verify", f"{prepared_commit}^{{tree}}"), environment
        ).strip()
        latest_tag = max(snapshot.local_tags, key=lambda item: item.version, default=None)
        record = PreparedRelease(
            tag=tag,
            version=format_version(planned.version),
            policy=policy_key(root, config_path),
            branch=config.branch,
            candidate_branch=candidate_branch,
            origin_digest=origin_digest(snapshot.origin),
            repository=config.repository,
            sign=config.sign,
            reviewed_branch_tip=dict(snapshot.remote_refs)[branch_ref(config.branch)],
            prepared_commit=prepared_commit,
            prepared_tree=prepared_tree,
            latest_tag=None if latest_tag is None else latest_tag.name,
            latest_commit=None if latest_tag is None else latest_tag.commit_id,
            prepared_at=datetime.fromtimestamp(clock(), UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        )
        save_prepared(store, record)
    except (KeyboardInterrupt, ReleaseError) as error:
        leftovers = collect_leftovers(
            root, branch=candidate_branch, start=snapshot.head, tag=tag, environment=environment
        )
        description = describe_leftovers(leftovers)
        if isinstance(error, KeyboardInterrupt):
            raise ReleaseCancelled(
                f"Release preparation cancelled. {description}",
                left_changes=leftovers is None or leftovers.changed,
            ) from error
        raise ReleaseError(
            f"{error}\nCurtains did not tag or push the release. {description}"
        ) from error
    print(
        f"Prepared {record.tag} on branch {candidate_branch} at {prepared_commit} "
        f"(tree {prepared_tree})."
    )
    print("No tag was created and nothing was pushed.")
    config_flag = (
        "" if record.policy == "scripts/release.json" else f" --config {shlex.quote(record.policy)}"
    )
    print(
        f"Next: push {candidate_branch}, review and merge it into {config.branch}, "
        f"then run from the repository root:\n"
        f"  curtains finalize{config_flag} {shlex.quote(record.tag)} <MERGED_COMMIT_SHA>"
    )
    return record
