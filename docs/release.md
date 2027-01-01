# Releases and recovery

## Before running

Use Git 2.45+ and a server supporting atomic pushes. The worktree must be clean, including index and untracked files, on the configured branch with a born, attached HEAD. Shallow history is rejected. Origin must have exactly one effective fetch and push destination, and they must match. A single-step URL rewrite is allowed; a resolved destination still subject to another rewrite is rejected.

Inspection reads `ls-remote` without fetching. The remote release branch must already exist locally as an object and be an ancestor of HEAD. Missing objects fail, including in partial clones with lazy fetching disabled. Fetch or repair deliberately outside the release command, then restart.

Once inspection has passed, origin's release branch may move on while the release runs, for example when pull requests merge during preflight. With `on_moved_branch` at its default, `merge`, the release goes ahead on the reviewed commits and the push deals with the move. Just before pushing, curtains reads origin's branch and the release tag with one `ls-remote`. A branch that no longer contains the reviewed commit, because it was rewound or rewritten, stops the release, and so does a deleted branch. If the branch is unchanged, or moved only to a commit the release already contains, curtains pushes the release commit as usual. Otherwise it fetches that branch when its new commits are missing locally (without writing `FETCH_HEAD`) and merges the release into it without touching the worktree. The merge commit has origin's tip as its first parent and the release commit as its second, the subject `chore: merge release TAG into BRANCH`, so changelogs skip it, and a signature whenever preparation commits get one (`sign`, or Git's `commit.gpgSign`). The atomic push then sets the branch to the merge and the tag to the release commit, so the tag still names exactly the reviewed and checked tree. The merged tree itself runs no commit hooks, preflight or stage checks; the branch's own CI tests it. The branch update is conditional on the tip curtains saw (`--force-with-lease` with that commit), so a push never overwrites a newer branch. If the branch moves again before the push lands, curtains merges the new tip and pushes again, up to three attempts in all, but never after an interruption or once the tag exists on origin. After a merged push it fast-forwards the local branch to the merge when HEAD is still on the release commit, and otherwise only says so. A failure before the push, such as a merge conflict or a rewritten branch, ends with the usual `Curtains did not push the release.` summary of what was left locally (see [Failure handling](#failure-handling)), and an interruption there is a cancellation with leftovers. The merge needs the branch's objects locally, so a partial clone may fail at the merge, and a branch protected by a linear-history or signed-commit rule that your login cannot bypass rejects the merge push. With `"on_moved_branch": "fail"`, any move of origin's branch stops the release as a reviewed-state change, and the push is a single unconditional attempt as before.

Every canonical release tag in the configured prefix must exist both locally and remotely and peel to the same commit, including old tags. The newest version must be an ancestor of HEAD. Tags with another number of version parts, unrelated tags and prerelease-shaped tags are ignored. There must be relevant commits since the latest release, or a pending [pin update](#pins-in-a-release), even for an explicit override. Scoped history affects proposals, while the displayed ahead count includes all branch commits.

Two uncommon inspection limitations remain: a relevant commit range containing only empty messages is rejected, even with a version override; ref names containing Unicode line separators can cause inspection to fail.

## Invocation

`curtains [patch|minor|major|VERSION] [--config PATH] [--directory DIR] [--dry-run] [--yes] [--keep-pins] [--recheck]`.

Bare invocation previews a proposal, runs preflight commands (except those that [already passed](#skipping-checks-that-already-passed)), then asks for confirmation. Enter or `n` cancels; entering a version or bump keyword previews it again before confirmation, and an entry that is not a valid version prints why and asks again. Non-terminal use requires `--yes`; without it a real run stops before any configured command runs. If no automatic bump exists, `--yes` prints `No automatic release; supply a version override to release these changes.` and exits 3 without running preflight commands; provide an override. `--version` prints the curtains version, never a release version. `--help` and `--version` work outside Git repositories.

The summary shows the previous and proposed release tags, the number of commits since the previous release (or repository start), a `Pins:` line when the policy names pins, change counts (fixes include pending pin updates, counted separately in brackets), a signing requirement when `sign` is enabled, and lists of feature and breaking-change commit subjects. It repeats after checks so it sits directly above confirmation, unless every preflight command was skipped. Commit counts and lists respect `history_paths`; the ahead-of-origin count covers the whole branch. Breaking changes use the same conventional-commit rules as version selection: a `!` header or a `BREAKING CHANGE:` / `BREAKING-CHANGE:` line in a conventional commit. A breaking feature appears in both lists.

Dry-run uses read-only inspection and contacts origin, and GitHub through `gh` when the policy names pins. It skips tool requirements and every configured command, including preflight checks, preparation and custom suggestions. A skipped custom suggestion produces a labelled built-in estimate; it is not the custom tool's result. For each preflight command it prints `Would check: COMMAND` or `Would skip: COMMAND (passed for this tree AGE)`, or a single `Preflight: runs after the pin updates` when a pin update is pending.

Preflight commands run before confirmation, or after the pin stages when a pin update is pending (see [pins in a release](#pins-in-a-release)), and are trusted commands: they may leave artifacts even if you cancel afterward. A cancellation, EOF or interruption before preparation returns 0. An interruption during preparation, tagging or the merge step before the push prints `Release cancelled before the push.` with a summary of what was left (see [Failure handling](#failure-handling)) and returns 130 when preparation left commits, a moved or deleted release branch, a switched HEAD, a tag or uncommitted changes, or when that state could not be inspected; otherwise it returns 0. Failures return 1; argument usage errors return 2; an unattended run with nothing to release returns 3. An interruption during the push is a push failure with uncertain outcome.

## Skipping checks that already passed

`curtains run [--] COMMAND [ARGUMENT ...]` runs a command and records a pass when it exits 0, the worktree and index were clean (including untracked files) before it started, and they are clean with the same HEAD tree afterwards. The record holds HEAD's tree, the exact argv, the directory relative to the worktree root and the start time, in `passes.jsonl` under `curtains/` in Git's common directory, so linked worktrees share it and it never enters the repository. The command runs in the current directory with the caller's environment minus inherited Git context, the same filtering preflight uses; `curtains run` takes no location options. It exits with the command's status (`128 + N` when signal N ended it, 127 when it cannot start) and reports on stderr whether it recorded the pass and, if not, why. Before the command starts, any earlier pass for the same tree, argv and directory is removed, so a failed or interrupted run leaves no pass behind; a removal it cannot write is reported. Environment variables are not part of the record, so a pass recorded with, say, a narrowing `PYTEST_ADDOPTS` still counts.

A release skips a preflight command when the record holds a pass for HEAD's current tree, the identical argv, the worktree root and a start time within the last 4 hours, printing `Skipping: COMMAND (passed for this tree AGE)`. A pass recorded from a subdirectory never matches, and `curtains run` says so when it records one. Commits that keep the tree, such as a reworded message, keep the pass; any content change, a different argument or an expired pass runs the command. Preflight decides which commands to skip once, before running any; a command it runs forgets and records its pass the same way, and a record it could not write is reported as `Could not record the pass of COMMAND: REASON` (or `Could not forget …`) without stopping. `--recheck` runs every preflight command. Stage commands and stage checks always run.

The intended use is a pre-push hook that wraps the same argv as the policy's preflight, so pushing and then releasing runs the suite once:

```yaml
pre-push:
  commands:
    check:
      run: curtains run -- just check
```

The record cannot see inputs outside Git, such as installed toolchains, virtual environments or ignored build output, which is what the 4-hour limit bounds. A release from another clone, or after the pass expired, runs preflight as before; `--dry-run` shows which commands would be skipped, which is the quickest way to confirm that a hook's argv matches the policy's. Concurrent `curtains run` processes rewrite the record without a lock, so a write that loses the race only costs a rerun at release time. A dependent that needs a new pin release is fastest when the pin update is committed before pushing (`curtains pins update NAME`, then commit), so the pre-push run already covers the pinned tree.

The release push runs with `--no-verify`, so it skips every pre-push hook, whether or not the repository wraps its hooks in `curtains run`. Keep any push-time gate that matters, such as a secret scan, in `preflight`; it runs before the preparation stages, so content those stages generate is covered only by stage checks and the hooks on the stage commits. Git LFS uploads objects from its pre-push hook, so in an LFS repository push the branch with `git push` before releasing. When a moved branch is merged, the branch receives a merged tree that neither preflight nor any pre-push hook saw; only the tag's tree was checked.

## Failure handling

A failed command is reported as `COMMAND failed (CODE): DETAIL`, where DETAIL is its captured stderr (or stdout) when the command's output was captured. Engine-generated command errors redact URL userinfo, including credentials embedded in an origin URL, while retaining the operation and host. They show Git commands without the engine's fixed safety options (`--no-replace-objects --literal-pathspecs --no-optional-locks --no-lazy-fetch`). Inspection failures name what differs: a detached or unborn HEAD, a HEAD that does not contain origin's branch or the latest release tag, release tags present only locally or only on origin, and the refs that moved since the reviewed snapshot. Git receives the original destination. Configured commands and hooks still control their own terminal output.

The engine preserves local work: prepared files, commits and any created annotated tag remain available for inspection. Apart from merging a moved release branch and retrying that push (see [Before running](#before-running)), it does not repair, reset, retry, resume or delete/recreate public tags. If a stage fails, examine the worktree, index, commit parent/scope, hook output and stage checks before deciding how to recover. A rejection after preparation can leave a clean tree with unpublished preparation commits. When preparation, the revalidation after it, tagging or the merge with a moved release branch before the push fails, the error's last line starts with `Curtains did not push the release.` and summarizes the local state: whether the release branch is unchanged, moved from the reviewed commit (with a commit count when it only gained commits) or deleted; where HEAD is and at which commit if it left the branch; a release tag that was created; and the uncommitted paths, quoted, the first five followed by a count. If inspecting that state fails, it asks you to inspect the repository instead. The summary covers only local state: configured commands and hooks may still have pushed. With `sign` enabled, a signing check before preflight catches an unusable key; a signing failure after it, such as an unconfirmed hardware-key touch, on a preparation commit leaves the stage's changes staged; on the tag, it leaves the preparation commits without a tag; on the merge with a moved branch, it leaves the preparation commits and the tag, unpushed.

If the push fails or is interrupted, the remote outcome may be unknown. Inspect the remote branch and tag (including the tag's peeled target), compare them with the prepared local commit and tag object (or with the merge commit the error names, when the failed attempt pushed a merge), and decide explicitly what to do. Do not assume the remote is unchanged or rerun blindly. Unsupported atomic push is an error; the engine never falls back.

With `repository`/`workflow` configured, success prints the GitHub tag link and a link to the workflow runs filtered to the pushed tag. A custom `success_message` is then labeled `Expected from the release workflow:` because the push is complete while `curtains` has observed no workflow run; the default message prints unlabeled, and without a configured workflow no text is presented as a workflow outcome. `draft` adds a review link. Apart from updating policy pins, the release command does not invoke `gh`, create releases, wait for Actions, sign artifacts, upload packages or publish drafts; the consumer's tag-triggered workflow owns those steps. Inside that workflow, [`curtains ci`](#ci-commands) validates the tag and creates and verifies the GitHub release.

## Pins in a release

When the policy lists [`pins`](configuration.md#top-level-fields), the release looks up each named pin's latest GitHub release with `gh` right after inspection, on a dry run too. The summary shows `Pins: NAME OLD -> NEW` for each pin behind its latest release, or `Pins: current`. Each pending update counts as one fix, so it is enough to release on its own: a patch bump, or minor for `MAJOR.MINOR` policies. When a `suggest` command returns a version that is not newer than the latest release, pending pin updates fall back to the built-in bump.

After confirmation, one stage per outdated pin runs before the policy's stages. It runs [`curtains pins update`](pins.md) for the previewed version, which records the new commit and digests, rewrites the pin's references and runs its `after_update` commands, then commits the result as `fix: update NAME to VERSION`. The stage may change only `scripts/pins.json`, the pin's reference files and its declared `files`; other `after_update` output must be ignored by Git. A failed pin stage is handled like any other failed stage: its changes stay in place, and the error names the pin and suggests discarding the preparation changes and releasing with `--keep-pins`.

When a pin update is pending, preflight checks run after the pin stages instead of before confirmation, so they test the tree with the new pins. The summary says `Preflight: runs after the pin updates` in place of the post-check repeat. A failure, or a preflight command that changes the repository, stops the release before the policy's stages with the pin commits in place, the leftovers summary and the same `--keep-pins` hint. With `--keep-pins`, or when every pin is current, preflight runs before confirmation as usual.

`--keep-pins` skips the lookup and the pin stages, and the summary shows `Pins: not checked (--keep-pins)`. A failed lookup, or a policy pin that `scripts/pins.json` does not define, stops the release before any configured command runs, with the same hint.

## Changelog

With `changelog` in the policy, each release adds an entry to that file. The entry is `## VERSION - DATE` (the release date in UTC) followed by up to three groups built from the release's conventional commits, oldest first: `Breaking changes`, `Features` and `Fixes` (`fix` and `perf`). An entry is the commit's description with its first letter capitalised; line breaks inside a subject collapse to spaces. Pending pin updates appear as fixes. Other commits are left out, and a release with none of these gets `No user-facing changes.` Commits outside `history_paths` are not listed.

The entry goes above the newest `## ` section, so older entries stay exactly as written, whatever heading style they use. A missing or blank file starts with `# Changelog`. The release refuses a changelog whose first section is `Unreleased` (move those notes into commit messages instead) or one that already has an entry for the version. The check runs before preflight, again when you type a version at the prompt (which prints the reason and asks again), and once more before preparation. The engine writes the entry after the first stage's commands and before its checks, and that stage commits it with its own files.

Dry runs and interactive runs print the entry under `Changelog entry for PATH:` before confirmation, including for a version typed at the prompt.

## Protected branches: two-step releases

When the configured release branch accepts pull requests but rejects direct pushes, split the release into local preparation and tag-only finalization. The default one-step `curtains` command stays unchanged.

1. **Prepare on a candidate branch:** check out a clean branch other than the configured release branch, based on `origin/<branch>`, and run:

   ```sh
   curtains prepare [patch|minor|major|VERSION] [--config PATH] [--directory DIR] [--dry-run] [--yes] [--keep-pins] [--recheck]
   ```

   `prepare` runs the same version selection, pin lookup and stages, preflight (including deferred preflight), tool/signing checks, stage integrity checks and changelog generation as a direct release. Unlike a direct release with `on_moved_branch: "merge"`, `prepare` stops if `origin/<branch>` moves during preflight or preparation because two-step finalization requires an exact tree match. It commits the preparation stages on the candidate branch, creates no tag, never pushes, and records the prepared release identity (tag, version, policy path, release branch, candidate branch, SHA-256 digest of the validated origin destination, configured repository, signing requirement, reviewed release-branch tip, prepared commit and tree SHAs, previous latest release tag and commit, and timestamp) in `prepared.json` under `curtains/` in Git's common directory, serialized with an advisory file lock. `--dry-run` is read-only and skips checks, preparation and recording.

2. **Review and merge the pull request:** push the candidate branch, open a pull request, and merge it into the configured release branch through your normal review process. A squash merge or rebase that changes the commit SHA is supported as long as the merged commit's complete Git tree matches the prepared candidate commit.

3. **Finalize the tag on the merged commit:** once the pull request is merged, note the full 40- or 64-character merged commit SHA and run:

   ```sh
   curtains finalize TAG COMMIT [--prepared CANDIDATE_COMMIT] [--config PATH] [--directory DIR] [--dry-run] [--yes]
   ```

   `finalize` never infers the target from `HEAD`, a tracking ref, the candidate branch or the tip of `origin/<branch>`: you must pass both the prepared `TAG` and the explicit full `COMMIT` SHA. `--prepared` optionally verifies that the recorded candidate matches a specific commit SHA, without substituting for a missing preparation record.

   Before tagging, `finalize` validates the origin destination, checks that the preparation record matches the policy, branch, repository, origin digest and signing requirement (refusing if preparation required `sign` and the current policy disabled it), verifies that the prepared candidate commit and tree exist locally, checks via `ls-remote` that local and remote canonical release tags agree and that no conflicting local or remote tag exists, rejects a superseded version or stale release state (where another release landed after preparation), fetches the configured branch from the validated origin when its tip is missing locally (without writing `FETCH_HEAD` or moving tracking refs) so stale local tracking refs cannot mislead it, confirms that `COMMIT` is an ancestor of `origin`'s configured branch (even if later unrelated commits have landed on top of it) and contains both the reviewed branch tip and the previous release tag, and verifies that `COMMIT`'s complete Git tree equals the prepared candidate's tree. `--dry-run` validates and previews without fetching, tagging or pushing.

   When `sign` is enabled in either the prepared release record or the current policy, `finalize` checks signing up front and signs the annotated tag. After creating the tag locally (including after any signing delay), it rechecks origin's branch and tags before pushing. It then pushes only the explicit annotated tag object (`<tag_object>:refs/tags/<TAG>`) with `--no-verify --no-follow-tags --recurse-submodules=no` and no force flag or branch update. On success, it removes that entry from `prepared.json`.

### Concurrency and recovery in two-step releases

A single-ref Git tag push does not lock other tag names or the release branch. Git rejects replacing an existing different tag without force, so a same-name competitor that wins the race after the final pre-push check is not overwritten. During tagging or the post-tagging recheck before the push, a failure contains `Curtains did not push the release.` and an interruption prints `Release finalization cancelled before the push.`, each stating whether a local tag exists. If the push itself fails or is interrupted, the remote outcome may be uncertain: do not guess what landed or rerun blindly. Inspect origin's tag and peeled commit:

```sh
git ls-remote origin refs/tags/TAG 'refs/tags/TAG^{}'
```

Compare the remote tag object and peeled commit with the preserved local tag object and the intended merged `COMMIT` SHA before deciding whether to retry or clean up.

## CI commands

`curtains ci` runs inside a tag-triggered workflow, after the release command pushed the tag. It reads the same policy as the release command (`--config`, `--directory`, given before or after `ci` or the subcommand), but only its tag and publication fields: `name`, `branch`, `version_parts`, `initial_version`, `tag_prefix`, `repository`, `workflow`, `draft` and `changelog`. Other keys are ignored here, so a workflow pinned to an older `curtains` still reads a policy that gained release-only keys. In GitHub Actions, the [action](migration.md#replacing-a-ci-release-helper) installs `curtains`.

| Command | Behavior |
| --- | --- |
| `curtains ci validate-tag TAG [EXPECTED]` | Prints the commit of TAG. EXPECTED, if given, is a full commit SHA or `refs/tags/TAG` and must identify the same commit (`GITHUB_SHA` on a tag push). |
| `curtains ci previous-tag TAG` | Prints the highest release tag below TAG in the policy's prefix and number of version parts, or nothing when there is none. |
| `curtains ci notes TAG` | Prints TAG's entry from the policy's `changelog` as committed at TAG, without its heading, followed by a `**Full Changelog**` compare link to the previous tag when the policy names `repository` and a previous tag exists. |
| `curtains ci publish TAG TARGET --notes FILE [--title TITLE] [--prerelease] [--not-latest] [ASSET...]` | Creates or completes the GitHub release for TAG; prints one line per action. |

`validate-tag` requires TAG to be a canonical release tag of the policy, present locally, annotated, and contained in `refs/remotes/origin/<branch>`. When the policy has `repository`, the origin must match it. `previous-tag` reads local tags. `notes` also requires an annotated TAG and accepts the older `## [VERSION]` and `## vVERSION` headings, so it reads entries written before curtains managed the changelog; a missing or empty entry fails. All three reject a shallow clone, so check out with `fetch-depth: 0` and make sure the branch and tags are fetched (`actions/checkout` then fetches all branches and tags). Errors print `curtains: MESSAGE` on stderr; URL userinfo in quoted `git` or `gh` output is redacted. Exit statuses: 0 success, 1 failure, 2 usage error, 130 interrupted.

`publish` needs `repository` in the policy, the `gh` CLI and a `GH_TOKEN` with `contents: write`. Before any write it checks that the origin matches `repository`, TARGET is a full 40- or 64-digit lowercase hex commit, the notes and assets are readable, asset paths contain no `#`, `*`, `?` or `[`, asset names start with a letter or digit, contain only letters, digits, `.`, `_`, `+` and `-`, have no `..` and do not end in `.` (names GitHub would rename on upload), and are unique, and `git ls-remote origin` shows TAG as an annotated tag peeling to TARGET. That `ls-remote` needs read access to origin, so a private repository needs credentials in the checkout. The default title is `NAME VERSION` (policy `name`, version without the prefix). The notes file becomes the release body, and a retry must pass identical notes. Relative notes and asset paths resolve against `--directory` (default: the working directory), like `--config`.

The sequence is: create a draft release (`--verify-tag`), upload the assets, check the remote tag again and that the draft holds every expected asset, then publish with `--draft=false` (plus `--prerelease` and `--latest=false` when requested). `gh` runs non-interactively. `--not-latest` applies only when the draft is published: a retry against an already-published release does not check or change which release is latest.

A retry views the release first and only completes what is missing. Title, body, tag and prerelease state must equal the expected values. Uploaded assets must match size and SHA-256 digest; any divergence, unexpected asset or duplicate name stops the run without writing, so a retry depends on a reproducible build. On a draft, assets that never finished uploading are deleted and uploaded again, missing assets are uploaded, and the draft is published. A complete published release prints `Release TAG already complete` and changes nothing. An immutable release missing assets is refused. After any change, the run ends by viewing the release again and failing if it is not complete.

With `"draft": true` in the policy, the release stays a draft for manual review and the run prints `Draft TAG ready for review`; a published release under such a policy is refused, and so is `--not-latest`, because whoever publishes the draft decides whether it becomes the latest release.

If an upload to an already-published release failed part-way, later runs refuse with "incomplete assets" rather than replacing published files. Delete the named asset, then rerun the workflow:

```sh
gh release delete-asset --repo OWNER/NAME --yes -- TAG ASSET_NAME
```

## Releasing Curtaincall itself

[The self-policy](../scripts/release.json) uses `main`, prefix `v`, and initial version `1.0.0`. Run from this checkout:

```sh
just release --dry-run
just release             # version from commit messages; or: just release minor
# equivalent source command:
LEFTHOOK=0 uv run --locked curtains
```

This uses the locked source environment, independent of a global `curtains` installation. The self-policy sets `sign`, so the releasing checkout needs a working Git signing key (`user.signingkey`, plus `gpg.format` for SSH keys); the release commit and tag are signed and the run stops early without one. [prepare_release.py](../scripts/prepare_release.py) validates the requested three-part version and exactly one manifest version in `[project]` before writing. The stage then runs `uv lock`, and the engine adds the [changelog](#changelog) entry, so the commit changes only `pyproject.toml`, `uv.lock` and `CHANGELOG.md`. Preflight runs `just check-static` and `just coverage` on HEAD, skipping either when the pre-push hook already recorded it for the same tree; the stage edits only those three files, and `just build` plus `just check-package` verify their effect on the package before the engine commits it. `just release` disables Lefthook for the engine's commits, and the engine's push skips hooks itself. The tag workflow reruns every gate on the tagged source before publishing.

Package version comes from installed metadata, with `pyproject.toml` as the source manifest; there is no runtime version constant. Run the commands above from a clean checkout of `main`.

### GitHub publication

[release.yml](../.github/workflows/release.yml) runs when a `v*` tag is pushed. It requires a canonical three-part annotated tag whose commit is on `origin/main`, checks that the package version matches, and builds from that exact commit. It runs static analysis, tests with branch coverage and isolated package acceptance, then `just check-dist` from the workflow's own Justfile against the tagged source: it builds the sdist and the wheel (from the sdist) and smoke-tests each installed into a fresh environment.

The verification job has read-only permissions. A macOS job runs alongside it: `just render-formula <tag>` renders the Homebrew formula from [curtaincall.rb.in](../scripts/curtaincall.rb.in) into `dist/formula/curtaincall.rb`, pinned to the SHA-256 of GitHub's archive for the tag, and `just check-formula` installs it from source through a temporary tap and runs `brew test`, which checks `curtains --version` and a dry-run against a local bare remote. A separate publishing job rechecks the tag with `curtains ci validate-tag` and publishes with `curtains ci publish` a GitHub release containing the wheel, source archive and `SHA256SUMS`, with notes from `curtains ci notes`, using GitHub's automatic `GITHUB_TOKEN`. Only after that does a final job copy the tested formula to `Formula/curtaincall.rb` in [nielsmadan/homebrew-tap](https://github.com/nielsmadan/homebrew-tap), committing only when it changed. It leaves the tap alone when it already holds a newer version, so a retry of an older tag cannot downgrade it. Tags for the same version are serialized by workflow concurrency. PyPI publication is not configured.

[ci.yml](../.github/workflows/ci.yml) runs the same checks, so a release seldom finds a new failure: `just check-dist` on Ubuntu for every push and pull request, and, on every push to `main` and on a manual run, `just render-formula` on macOS with no tag, which builds the formula from `git archive` of `HEAD` with a `file://` url and an explicit `version`, then `just check-formula`. `just render-formula` is safe to run locally; `just check-formula` refuses to run outside CI because it installs into Homebrew.

The tag checks are integrity checks, not an authorization boundary. On a tag push GitHub runs `release.yml` from the tagged commit, and `curtains ci` and the policy come from that commit too, so anyone who can push a `v*` tag controls what the release jobs run. Restrict who can create and move `v*` tags with a tag ruleset, and keep `HOMEBREW_TAP_TOKEN` in a deployment environment limited to `v*` tags.

The tap update needs the `HOMEBREW_TAP_TOKEN` Actions secret: a fine-grained personal access token limited to `nielsmadan/homebrew-tap` with **Contents: Read and write**. The macOS job fails before anything is published when the secret is missing. Rotate it in the repository's Actions secrets when it expires.

After a release exists, `brew install nielsmadan/tap/curtaincall` installs it. Without Homebrew, install it directly from its asset URL with `uv tool install --reinstall https://github.com/nielsmadan/curtaincall/releases/download/vVERSION/curtaincall-VERSION-py3-none-any.whl`, or download the wheel from [GitHub Releases](https://github.com/nielsmadan/curtaincall/releases) and run `uv tool install --reinstall /path/to/curtaincall-VERSION-py3-none-any.whl`. To verify a download, fetch `SHA256SUMS` into the same directory and run `shasum -a 256 -c --ignore-missing SHA256SUMS` (macOS) or `sha256sum -c --ignore-missing SHA256SUMS` (Linux); `--ignore-missing` skips assets you did not download. The checkout's `just install` remains available.

### Publication recovery

If Actions fails after the tag was pushed, fix the workflow on `main` if needed and use **Run workflow** on the Release workflow, selecting branch `main` and the existing tag. The CLI equivalent is:

```sh
gh workflow run release.yml --ref main -f tag=v1.0.0
```

Manual dispatch uses the workflow, `curtains ci` (installed by the action from the same checkout) and formula template from `main` while rebuilding the original tagged source, so a formula fix ships without a new version. It never retags a newer commit. `curtains ci publish` accepts an identical existing release, uploads only missing assets, and finishes a matching draft, as described under [CI commands](#ci-commands). It compares existing asset sizes and SHA-256 digests and refuses divergent title, notes, assets, prerelease state or moved tags. [release_workflow.py](../scripts/release_workflow.py) provides the manifest version check, formula rendering and the tap's downgrade guard. A retry therefore depends on the rebuild being byte-identical: hatchling's wheel and sdist from the same commit are reproducible, so keep build-time inputs free of timestamps and host paths. An immutable release missing assets also fails, and so does a published release with an incomplete asset (see the manual deletion above). A retry after a successful publication but failed tap update re-tests the formula, accepts the existing release, and updates the tap. Tags up to v2.3.0 were published with git-cliff notes, which keep the version heading and have no compare link, so a retry of one whose release already exists stops at the notes comparison; edit that release's body to the `curtains ci notes` output first. Inspect the failed run and existing release before repairing anything; rerunning `just release` is not a publication retry.
