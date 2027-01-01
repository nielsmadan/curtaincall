# Release configuration

The parser in [config.py](../src/curtaincall/config.py) rejects duplicate or unknown keys, incorrect types and malformed templates before release commands run. JSON policy is trusted repository code: argv execution prevents shell interpretation, but a configured executable can still perform arbitrary actions.

## Location and paths

`--directory DIR` selects the starting directory, defaulting to the current directory. Git determines the worktree root. The default policy is `<root>/scripts/release.json`; a relative `--config PATH` resolves from the starting directory and must resolve inside that worktree. Installed package location never selects the target repository. Nested policies require explicit selection.

Commands run at the Git root. Stage files, history paths and the changelog path are literal root-relative paths: no absolute paths, `.`/`..` segments, `.git`, backslashes, glob or pathspec syntax. Symlinks must resolve inside the root and outside `.git`. A directory allows its descendants at slash boundaries: `dist` includes `dist/file`, never `dist-other`.

Required-tool lookup uses the same root as command execution: relative `PATH` entries resolve from the Git root, and an empty entry denotes that root. Search order is preserved. When `PATH` is absent, lookup and execution use the system default search path (`os.defpath`); an explicitly empty `PATH` still denotes the Git root.

## Top-level fields

| Field | Meaning / default |
| --- | --- |
| `name` | Required nonempty display name. |
| `initial_version` | Required canonical numeric version for the first release. |
| `branch` | Release branch; `main`. Must be a valid Git branch name. |
| `version_parts` | Number of version parts: integer `2` (`MAJOR.MINOR`) or `3` (`MAJOR.MINOR.PATCH`); `3`. Booleans are rejected. |
| `tag_prefix` | Nonempty prefix; `v`. Prefix + initial version must form a valid tag ref. |
| `history_paths` | Paths whose commits count toward the next version, literal path array; `[]` means whole repository. Unrelated to a stage's `files` allowlist. |
| `tools` | Executables required for a real run; `[]`. Slash-containing names resolve from root. |
| `preflight` | Preflight argv arrays; `[]`. Run once before confirmation, or after the pin stages when a pin update is pending. A command that [`curtains run`](release.md#skipping-checks-that-already-passed) recorded as passed for the same tree in the last 4 hours is skipped. Unrelated to a stage's `checks`, which run after that stage's commands. |
| `stages` | Sequential preparation stages; `[]` means tag only. |
| `changelog` | Optional literal root-relative path of the changelog that each release adds an entry to; requires a stage. The first stage commits it: the path joins that stage's `files` when they don't already cover it, and a policy where only a later stage's `files` cover it is rejected. `curtains ci notes` reads it. See [Changelog](release.md#changelog). |
| `pins` | Names of pins in `scripts/pins.json` that every release updates first; `[]`. See [pins in a release](release.md#pins-in-a-release). |
| `suggest` | Optional single argv array returning a canonical version, optionally prefixed. |
| `success_message` | Line printed after a successful push; `Version tag pushed.` With `workflow` set, any other text is labeled as what the workflow is expected to publish, not a completed result; without one it prints as written. It does not configure `curtains ci publish`. |
| `repository` | Optional GitHub `owner/name`; requires origin identity to match exactly. |
| `workflow` | Optional `.yml`/`.yaml` filename; requires `repository`. Prints a link to the workflow runs filtered to the pushed tag. |
| `draft` | Boolean; `false`. `true` requires `repository`: `curtains ci publish` leaves a complete draft for review, and the release command prints a draft review link. |
| `sign` | Boolean; `false`. `true` signs preparation commits (`git commit --gpg-sign`) and the release tag (`git tag --sign`), and any merge into a moved release branch, with the configured Git signing key. A real run first signs a throwaway commit object, before preflight checks and stages run, so a missing or unusable key fails early; any later signing failure still stops the release before the push. `false` leaves signing to Git's `commit.gpgSign` and `tag.gpgSign`. |
| `on_moved_branch` | `"merge"` or `"fail"`; `"merge"`. What happens when origin's release branch moves during a release: `merge` merges the release into the moved branch and pushes the merge to the branch, leaving the tag on the release commit; `fail` stops the release. See [Before running](release.md#before-running). |

Every command is a nonempty array of strings. The executable must be nonempty; later arguments may be empty. NUL is rejected. There are no shell command strings. `preflight` and `suggest` arguments are literal, with no interpolation.

Version 2.0 renamed four top-level keys; the old names are rejected as unknown keys: `components` → `version_parts`, `paths` → `history_paths`, `checks` → `preflight` and `publication` → `success_message`. Stage keys are unchanged.

## Stages

Each stage requires nonempty `files` and `commands` arrays and a nonempty `message`; `checks` defaults to `[]`. Only stage command/check arguments and commit messages interpolate:

| Field | Value |
| --- | --- |
| `{version}` | Selected numeric version, without tag prefix. |
| `{revision}` | HEAD at this stage's start; later stages see earlier preparation commits. |
| `{python}` | Curtains' own interpreter, for standard-library-only helper scripts. |
| `{tag}` | Release tag: `tag_prefix` followed by the selected version. |
| `{tag_prefix}` | The policy's `tag_prefix`. |

Scripts needing consumer dependencies should use the repository's package runner, for example `uv run --locked python scripts/prepare_release.py {version}`.

Escape literal braces as `{{` and `}}`. Attribute/index access, conversions and format specs are rejected.

```json
{
  "name": "Example",
  "initial_version": "0.1.0",
  "changelog": "CHANGELOG.md",
  "stages": [{
    "files": ["pyproject.toml", "uv.lock"],
    "commands": [["{python}", "scripts/prepare_release.py", "{version}"], ["uv", "lock"]],
    "checks": [["just", "check-package"]],
    "message": "chore: release {version}"
  }]
}
```

The preparation script is consumer-owned. The stage allowlist must cover everything its commands and hooks change. The engine commits only changed declared files; a no-change stage creates no commit. With `changelog` set, the engine writes the entry after the first stage's commands and before its checks, so the commands see a clean tree and the checks see the entry. See the [self-release policy](../scripts/release.json) for prepared-package verification.

## Version selection

Without release tags, propose `initial_version`; a `patch`, `minor` or `major` override on a first release also selects `initial_version`. Otherwise `feat` bumps minor, `fix`/`perf` bumps patch, and a breaking conventional header or footer bumps major (minor while a three-part version is `0.x`). Two-part policies use minor for fixes and reject `patch`. Chores alone produce no automatic bump. Numeric components have no leading zeros; prereleases are unsupported.

A CLI override accepts `patch`, `minor`, `major`, or a canonical version with an optional configured prefix. An existing release requires a strictly greater version and relevant commits or a pending pin update, even with an override. A real custom suggestion runs only after an existing release and without an override. Invalid or failing output aborts; a valid nonincreasing suggestion means no automatic bump unless a pin update is pending, which falls back to the conventional bump. Dry-run skips it and labels its conventional estimate.
