import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from curtaincall.config import validate_paths
from curtaincall.errors import ReleaseCancelled, ReleaseError, short_id
from curtaincall.git import (
    OBJECT_ID,
    is_ancestor,
    is_shallow,
    resolve_revision,
    tag_ref,
)
from curtaincall.inspection import (
    local_release_tags,
    remote_release_refs,
    validate_origin,
    validate_tag_history,
)
from curtaincall.models import FinalizeRequest, PreparedRelease, ReleaseConfig, Version
from curtaincall.prepared import (
    find_prepared,
    origin_digest,
    policy_key,
    prepared_path,
    remove_prepared,
)
from curtaincall.push import Release, fetch_branch, push_tag
from curtaincall.release import Prompt, create_tag, report_published, require_signing
from curtaincall.versions import format_version, require_release_tag


@dataclass(frozen=True, slots=True)
class _FinalizeContext:
    root: Path
    config: ReleaseConfig
    origin: str
    record: PreparedRelease
    version: Version
    target_commit: str
    environment: Mapping[str, str]


def _require_explicit_sha(value: str, label: str) -> str:
    if OBJECT_ID.fullmatch(value) is None:
        raise ReleaseError(f"Invalid {label} {value!r}; supply an explicit full commit SHA.")
    return value


def _validate_record(
    root: Path,
    config: ReleaseConfig,
    record: PreparedRelease,
    environment: Mapping[str, str],
    *,
    origin: str,
    prepared: str | None,
) -> None:
    expected_version = format_version(require_release_tag(config, record.tag))
    if record.version != expected_version:
        raise ReleaseError(
            f"Prepared release {record.tag} recorded version {record.version}, "
            f"not {expected_version}."
        )
    if record.branch != config.branch:
        raise ReleaseError(
            f"Prepared release {record.tag} targeted branch {record.branch}, not {config.branch}."
        )
    if record.origin_digest != origin_digest(origin):
        raise ReleaseError(
            f"Prepared release {record.tag} targeted a different origin destination."
        )
    if record.repository != config.repository:
        raise ReleaseError(
            f"Prepared release {record.tag} targeted repository {record.repository}, "
            f"not {config.repository}."
        )
    if record.sign and not config.sign:
        raise ReleaseError(
            f"Prepared release {record.tag} required signing, "
            "but the current policy has sign disabled."
        )
    if prepared is not None and record.prepared_commit != prepared:
        raise ReleaseError(
            f"Prepared release {record.tag} recorded candidate {record.prepared_commit}, "
            f"not {prepared}."
        )
    if (
        resolve_revision(root, f"{record.prepared_commit}^{{commit}}", environment)
        != record.prepared_commit
    ):
        raise ReleaseError(
            f"Prepared candidate commit {record.prepared_commit} is not in this repository."
        )
    candidate_tree = resolve_revision(root, f"{record.prepared_commit}^{{tree}}", environment)
    if candidate_tree != record.prepared_tree:
        raise ReleaseError(
            f"Prepared candidate {record.prepared_commit} tree {candidate_tree} does not match "
            f"recorded tree {record.prepared_tree}."
        )


def _ensure_branch_tip(ctx: _FinalizeContext, remote_branch_tip: str, *, allow_fetch: bool) -> None:
    if resolve_revision(ctx.root, f"{remote_branch_tip}^{{commit}}", ctx.environment) is not None:
        return
    if not allow_fetch:
        raise ReleaseError(
            f"Origin's {ctx.config.branch} is at {short_id(remote_branch_tip)}, which is not in "
            "this repository; fetch origin before running --dry-run."
        )
    fetch_branch(ctx.root, ctx.origin, ctx.config, ctx.environment)
    if resolve_revision(ctx.root, f"{remote_branch_tip}^{{commit}}", ctx.environment) is None:
        raise ReleaseError(
            f"Origin's {ctx.config.branch} moved while fetching {short_id(remote_branch_tip)}; "
            "inspect origin and retry."
        )


def _check_remote_and_target(
    ctx: _FinalizeContext,
    *,
    allow_fetch: bool,
    created_tag_object: str | None = None,
) -> str:
    if validate_origin(ctx.root, ctx.config, ctx.environment) != ctx.origin:
        raise ReleaseError("Origin destination changed during finalization.")
    local_tags = local_release_tags(ctx.root, ctx.config, ctx.environment)
    remote_refs = remote_release_refs(ctx.root, ctx.origin, ctx.config, ctx.environment)
    ref = tag_ref(ctx.record.tag)
    if ref in dict(remote_refs):
        raise ReleaseError(f"Release tag {ctx.record.tag} already exists on origin.")
    local_tag = resolve_revision(ctx.root, ref, ctx.environment)
    if created_tag_object is None:
        if local_tag is not None:
            raise ReleaseError(f"Release tag {ctx.record.tag} already exists locally.")
        comparable_tags = local_tags
    else:
        if local_tag != created_tag_object:
            raise ReleaseError(
                f"Local release tag {ctx.record.tag} changed before push; inspect local artifacts."
            )
        comparable_tags = tuple(tag for tag in local_tags if tag.name != ctx.record.tag)
    remote_branch_tip = validate_tag_history(ctx.config, comparable_tags, remote_refs)
    latest_tag = max(comparable_tags, key=lambda tag: tag.version, default=None)
    if latest_tag is not None and ctx.version <= latest_tag.version:
        raise ReleaseError(
            f"Prepared release {ctx.record.tag} is superseded by existing release "
            f"{latest_tag.name}."
        )
    if (None if latest_tag is None else latest_tag.name) != ctx.record.latest_tag or (
        None if latest_tag is None else latest_tag.commit_id
    ) != ctx.record.latest_commit:
        raise ReleaseError(
            f"Release state is stale: latest release tag changed since {ctx.record.tag} "
            "was prepared."
        )
    _ensure_branch_tip(ctx, remote_branch_tip, allow_fetch=allow_fetch)
    if (
        resolve_revision(ctx.root, f"{ctx.target_commit}^{{commit}}", ctx.environment)
        != ctx.target_commit
    ):
        raise ReleaseError(
            f"Target commit {ctx.target_commit} does not exist as a commit in this repository."
        )
    if not is_ancestor(ctx.root, ctx.target_commit, remote_branch_tip, ctx.environment):
        raise ReleaseError(
            f"Target commit {ctx.target_commit} is not contained in origin's "
            f"{ctx.config.branch} ({remote_branch_tip})."
        )
    if (
        resolve_revision(ctx.root, f"{ctx.record.reviewed_branch_tip}^{{commit}}", ctx.environment)
        != ctx.record.reviewed_branch_tip
    ):
        raise ReleaseError(
            f"Reviewed {ctx.config.branch} tip {ctx.record.reviewed_branch_tip} "
            "is not in this repository."
        )
    if not is_ancestor(
        ctx.root, ctx.record.reviewed_branch_tip, ctx.target_commit, ctx.environment
    ):
        raise ReleaseError(
            f"Target commit {ctx.target_commit} does not contain the reviewed "
            f"{ctx.config.branch} tip ({short_id(ctx.record.reviewed_branch_tip)})."
        )
    if latest_tag is not None and not is_ancestor(
        ctx.root, latest_tag.commit_id, ctx.target_commit, ctx.environment
    ):
        raise ReleaseError(
            f"Target commit {ctx.target_commit} does not contain the latest release tag "
            f"{latest_tag.name} ({short_id(latest_tag.commit_id)})."
        )
    target_tree = resolve_revision(ctx.root, f"{ctx.target_commit}^{{tree}}", ctx.environment)
    if target_tree != ctx.record.prepared_tree:
        raise ReleaseError(
            f"Target commit {ctx.target_commit} has tree {target_tree}, which does not match "
            f"prepared candidate {ctx.record.prepared_commit} (tree {ctx.record.prepared_tree})."
        )
    return remote_branch_tip


def _preview_finalize(ctx: _FinalizeContext, remote_branch_tip: str) -> None:
    print(f"\n{ctx.config.name}: finalize {ctx.record.tag}")
    print(
        f"Target commit: {ctx.target_commit} "
        f"(on origin/{ctx.config.branch}, tip {remote_branch_tip})"
    )
    print(
        f"Prepared candidate: {ctx.record.prepared_commit} on {ctx.record.candidate_branch} "
        f"(tree {ctx.record.prepared_tree})"
    )
    if ctx.record.sign or ctx.config.sign:
        print("Signing: required for the release tag")


def _confirm_finalize(prompt: Prompt, tag: str, target_commit: str) -> bool:
    while True:
        answer = prompt(f"Publish tag {tag} at {short_id(target_commit)}? [y/N] ").strip().lower()
        if not answer or answer in {"n", "no"}:
            print("Release finalization cancelled.")
            return False
        if answer in {"y", "yes"}:
            return True
        print("Enter y to publish the tag or n to cancel.")


def _tag_and_recheck(ctx: _FinalizeContext) -> str:
    try:
        _check_remote_and_target(ctx, allow_fetch=True)
        tag_object = create_tag(
            ctx.root,
            sign=ctx.record.sign or ctx.config.sign,
            head=ctx.target_commit,
            tag=ctx.record.tag,
            environment=ctx.environment,
        )
        _check_remote_and_target(ctx, allow_fetch=True, created_tag_object=tag_object)
        return tag_object
    except (KeyboardInterrupt, ReleaseError) as error:
        try:
            tag_exists = (
                resolve_revision(ctx.root, tag_ref(ctx.record.tag), ctx.environment) is not None
            )
            note = f"Local tag {ctx.record.tag} exists." if tag_exists else "No local tag exists."
        except (ReleaseError, KeyboardInterrupt):
            tag_exists = True
            note = f"Inspect the repository for local tag {ctx.record.tag}."
        if isinstance(error, KeyboardInterrupt):
            raise ReleaseCancelled(
                f"Release finalization cancelled before the push. {note}",
                left_changes=tag_exists,
            ) from error
        raise ReleaseError(f"{error}\nCurtains did not push the release. {note}") from error


def finalize_release(
    root: Path,
    config_path: Path,
    config: ReleaseConfig,
    request: FinalizeRequest,
    environment: Mapping[str, str],
    *,
    prompt: Prompt | None,
) -> None:
    if not request.dry_run and not request.yes and prompt is None:
        raise ReleaseError(
            "Interactive confirmation requires a terminal; use --yes for unattended releases."
        )
    version = require_release_tag(config, request.tag)
    target_commit = _require_explicit_sha(request.commit, "target commit")
    if request.prepared is not None:
        _require_explicit_sha(request.prepared, "prepared candidate commit")
    validate_paths(root, config)
    if is_shallow(root, environment):
        raise ReleaseError("Release finalization requires a complete, non-shallow repository.")
    origin = validate_origin(root, config, environment)
    store = prepared_path(root, environment)
    policy = policy_key(root, config_path)
    record = find_prepared(store, policy=policy, tag=request.tag)
    if record is None:
        raise ReleaseError(
            f"No prepared release found for {request.tag} (policy {policy}); "
            "run 'curtains prepare' first."
        )
    _validate_record(root, config, record, environment, origin=origin, prepared=request.prepared)
    ctx = _FinalizeContext(root, config, origin, record, version, target_commit, environment)
    remote_branch_tip = _check_remote_and_target(ctx, allow_fetch=not request.dry_run)
    if not request.dry_run and (record.sign or config.sign):
        require_signing(root, environment, tree=record.prepared_tree)
    _preview_finalize(ctx, remote_branch_tip)
    if request.dry_run:
        print("Dry run: tagging and publication skipped.")
        return
    if (
        not request.yes
        and prompt is not None
        and not _confirm_finalize(prompt, record.tag, target_commit)
    ):
        return
    tag_object = _tag_and_recheck(ctx)
    push_tag(root, origin, Release(target_commit, record.tag, tag_object), environment)
    try:
        cleanup_error = remove_prepared(store, policy=policy, tag=record.tag)
    except KeyboardInterrupt:
        cleanup_error = "interrupted"
    if cleanup_error is not None:
        print(
            f"Could not remove prepared release record for {record.tag}: {cleanup_error}",
            file=sys.stderr,
        )
    report_published(config, record.tag, target_commit)
