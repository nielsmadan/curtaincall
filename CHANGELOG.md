# Changelog

`curtains` writes each release's section from its commit messages when the release is cut.
Don't edit this file by hand or add an `Unreleased` section; `curtains` refuses to release while
one is present.

## 2.7.0 - 2026-12-29

### Features

- Add two-step prepare and finalize commands for protected branches (#16)

## 2.6.0 - 2026-12-28

### Features

- Merge the release into a moved branch instead of failing

## 2.5.0 - 2026-12-26

### Features

- Open new changelogs with a note that curtains writes them

### Fixes

- Pin the documented action to the release that has ci notes

## 2.4.0 - 2026-12-03

### Features

- Generate the changelog and release notes natively

## v2.3.0

### Features

- Skip preflight checks a pre-push hook already passed


### Maintenance

- Show the action pinned by tag with a lockfile

- Render the formula alongside release verification

## v2.2.0

### Features

- Update policy pins during releases


### Maintenance

- Bump the non-breaking group with 2 updates (#8)

## v2.1.0

### Features

- Add pins command for other repositories' release assets


### Maintenance

- Update docs

## v2.0.1

### Fixes

- Sort test imports with tests as a first-party package (#7)

## v2.0.0

### Features

- Rename policy keys and restructure the release engine


### Maintenance

- Inject tool lookup into doctor checks

- Harden CI and release workflows

## v1.4.0

### Features

- Improve release error reporting

## v1.3.1

### Fixes

- Explain release history check failures

## v1.3.0

### Features

- Add sign policy option for signed release commits and tags


### Fixes

- Lock the repository's own action in workflows


### Maintenance

- Bump ruff (#6)

- Keep release retries from downgrading the tap

- Lock workflow actions by tag

## v1.2.0

### Features

- Add release confirmation summary


### Maintenance

- Auto-merge dependabot patch and minor updates

## v1.1.0

### Features

- Add tag and tag_prefix stage placeholders

- Add curtains ci commands and a GitHub Action to run them


### Maintenance

- Bump ruff (#1)

- Bump ruff (#3)

- Bump the non-breaking group with 2 updates (#2)

- Bump the non-breaking group with 3 updates (#5)

- Bump astral-sh/setup-uv (#4)

## v1.0.0

### Features

- Add curtains release CLI

- Add self-release automation

- Document installing curtains from GitHub Releases

- Publish a Homebrew formula with each release


### Maintenance

- Target 1.0.0 and run each release gate once

- Stage the release bundle outside the checkout and require notes

- Note reproducible rebuilds for release retries

