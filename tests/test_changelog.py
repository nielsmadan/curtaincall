import pytest

from curtaincall.changelog import extract_section, insert_section, render_section
from curtaincall.errors import ReleaseError
from tests.helpers import NEW_CHANGELOG

SECTION = "## 1.1.0 - 2026-12-02\n\n### Features\n\n- Add export\n"
RELEASES = "## 1.0.0 - 2026-11-01\n\n### Fixes\n\n- Fix import\n"
EXISTING = f"# Changelog\n\n{RELEASES}"


def test_section_groups_user_facing_commits_in_order() -> None:
    messages = (
        "fix: handle empty input",
        "feat: add export",
        "chore: bump dependencies",
        "perf: cache the index",
        "feat(cli)!: rename the sync command",
        "fix!: drop the legacy flag",
        "chore: drop Python 3.10\n\nBREAKING CHANGE: Python 3.11 is required.",
        "feat: add import",
        "Merge branch 'main'",
    )
    assert render_section("2.0.0", "2026-12-02", messages) == (
        "## 2.0.0 - 2026-12-02\n"
        "\n"
        "### Breaking changes\n"
        "\n"
        "- Rename the sync command\n"
        "- Drop the legacy flag\n"
        "- Drop Python 3.10\n"
        "\n"
        "### Features\n"
        "\n"
        "- Add export\n"
        "- Add import\n"
        "\n"
        "### Fixes\n"
        "\n"
        "- Handle empty input\n"
        "- Cache the index\n"
    )


def test_section_without_user_facing_commits_says_so() -> None:
    assert render_section("1.0.1", "2026-12-02", ("chore: tidy", "docs: typo")) == (
        "## 1.0.1 - 2026-12-02\n\nNo user-facing changes.\n"
    )


def test_section_keeps_the_rest_of_the_subject_verbatim() -> None:
    assert render_section("1.0.1", "2026-12-02", ("fix: `curtains ci` keeps (#12)",)) == (
        "## 1.0.1 - 2026-12-02\n\n### Fixes\n\n- `curtains ci` keeps (#12)\n"
    )


def test_new_changelog_gets_a_title() -> None:
    assert insert_section(None, "1.1.0", SECTION, "CHANGELOG.md") == f"{NEW_CHANGELOG}{SECTION}"


def test_section_goes_above_the_newest_release() -> None:
    assert insert_section(EXISTING, "1.1.0", SECTION, "CHANGELOG.md") == (
        f"# Changelog\n\n{SECTION}\n## 1.0.0 - 2026-11-01\n\n### Fixes\n\n- Fix import\n"
    )


@pytest.mark.parametrize("text", ["", "\n  \n"])
def test_blank_changelog_gets_a_title(text: str) -> None:
    assert insert_section(text, "1.1.0", SECTION, "CHANGELOG.md") == f"{NEW_CHANGELOG}{SECTION}"


def test_scope_ends_at_the_first_closing_parenthesis() -> None:
    assert render_section("1.0.1", "2026-12-02", ("fix(cli): document run(args): retry",)) == (
        "## 1.0.1 - 2026-12-02\n\n### Fixes\n\n- Document run(args): retry\n"
    )


def test_subject_line_breaks_stay_in_one_entry() -> None:
    assert render_section("1.0.1", "2026-12-02", ("fix: one\rtwo\u2028three",)) == (
        "## 1.0.1 - 2026-12-02\n\n### Fixes\n\n- One two three\n"
    )


def test_section_follows_a_changelog_without_releases() -> None:
    assert insert_section("# Changelog\n\nNotes.\n\n", "1.1.0", SECTION, "CHANGELOG.md") == (
        f"# Changelog\n\nNotes.\n\n{SECTION}"
    )


@pytest.mark.parametrize("heading", ["## Unreleased", "## [Unreleased]", "## [unreleased]  "])
def test_unreleased_section_is_refused(heading: str) -> None:
    with pytest.raises(ReleaseError, match=r"^CHANGELOG\.md starts with an Unreleased section; "):
        insert_section(
            f"# Changelog\n\n{heading}\n\n- Draft\n\n{RELEASES}",
            "1.1.0",
            SECTION,
            "CHANGELOG.md",
        )


@pytest.mark.parametrize(
    "heading", ["## 1.1.0 - 2026-12-01", "## [1.1.0] - 2026-12-01", "## v1.1.0", "## 1.1.0"]
)
def test_existing_entry_for_the_version_is_refused(heading: str) -> None:
    with pytest.raises(ReleaseError, match=r"^CHANGELOG\.md already has an entry for 1\.1\.0\.$"):
        insert_section(f"# Changelog\n\n{heading}\n\n- Done\n", "1.1.0", SECTION, "CHANGELOG.md")


def test_extract_returns_the_body_of_the_section() -> None:
    text = insert_section(EXISTING, "1.1.0", SECTION, "CHANGELOG.md")
    assert extract_section(text, "1.1.0", "CHANGELOG.md") == "### Features\n\n- Add export\n"
    assert extract_section(text, "1.0.0", "CHANGELOG.md") == "### Fixes\n\n- Fix import\n"


@pytest.mark.parametrize(
    "text",
    [
        (
            "# Changelog\n\n## [1.0.0] - 2026-11-01\n\n### Fixes\n\n- Fix import\n\n"
            "## [0.9.0] - 2026-10-01\n\n- Older\n"
        ),
        "# Changelog\n\n## v1.0.0\n\n### Fixes\n\n- Fix import\n\n\n## v0.9.0\n",
        (
            "# Changelog\n\n## [1.0.0] - 2026-11-01\n\n### Fixes\n\n- Fix import\n\n"
            "[1.0.0]: https://github.com/example/project/tree/v1.0.0\n"
        ),
    ],
)
def test_extract_reads_earlier_heading_styles(text: str) -> None:
    assert extract_section(text, "1.0.0", "CHANGELOG.md") == "### Fixes\n\n- Fix import\n"


def test_extract_matches_the_whole_version() -> None:
    text = "# Changelog\n\n## 1.0.10 - 2026-11-02\n\n- Later\n\n## 1.0.1 - 2026-11-01\n\n- Fix\n"
    assert extract_section(text, "1.0.1", "CHANGELOG.md") == "- Fix\n"


def test_extract_requires_the_section() -> None:
    with pytest.raises(ReleaseError, match=r"^CHANGELOG\.md has no entry for 1\.2\.0\.$"):
        extract_section(EXISTING, "1.2.0", "CHANGELOG.md")


def test_extract_requires_a_nonempty_section() -> None:
    with pytest.raises(ReleaseError, match=r"^CHANGELOG\.md has an empty entry for 1\.0\.0\.$"):
        extract_section(
            "# Changelog\n\n## 1.0.0 - 2026-11-01\n\n## 0.9.0\n\n- Old\n", "1.0.0", "CHANGELOG.md"
        )
