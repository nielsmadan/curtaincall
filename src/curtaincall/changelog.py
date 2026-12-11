import re
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from curtaincall.errors import ReleaseError
from curtaincall.models import ChangeCounts, Version
from curtaincall.versions import classify, description, format_version

_TITLE: Final = (
    "# Changelog\n\n"
    "`curtains` writes each release's section from its commit messages when the release is cut.\n"
    "Don't edit this file by hand or add an `Unreleased` section; `curtains` refuses to release while\n"
    "one is present.\n"
)
_NO_CHANGES: Final = "No user-facing changes."
_BREAKING: Final = "Breaking changes"
_FEATURES: Final = "Features"
_FIXES: Final = "Fixes"
_GROUPS: Final = (_BREAKING, _FEATURES, _FIXES)
_SECTION: Final = re.compile(r"^## ", re.MULTILINE)
_UNRELEASED: Final = re.compile(r"## \[?unreleased\]?\s*", re.IGNORECASE)
_LINK_DEFINITION: Final = re.compile(r"\[[^\]]+\]: \S+")


def _group(counts: ChangeCounts) -> str | None:
    if counts.breaking:
        return _BREAKING
    if counts.features:
        return _FEATURES
    return _FIXES if counts.fixes else None


def _entry(message: str) -> str:
    text = description(message)
    return text[:1].upper() + text[1:]


def _groups(messages: Iterable[str]) -> tuple[tuple[str, tuple[str, ...]], ...]:
    changes = [(_group(classify(message)), message) for message in messages]
    groups = (
        (title, tuple(_entry(message) for group, message in changes if group == title))
        for title in _GROUPS
    )
    return tuple((title, entries) for title, entries in groups if entries)


def render_section(version: str, date: str, messages: Iterable[str]) -> str:
    groups = _groups(messages)
    body = (
        "\n\n".join(
            f"### {title}\n\n" + "\n".join(f"- {entry}" for entry in entries)
            for title, entries in groups
        )
        if groups
        else _NO_CHANGES
    )
    return f"## {version} - {date}\n\n{body}\n"


def _heading(version: str) -> re.Pattern[str]:
    return re.compile(rf"^## \[?v?{re.escape(version)}\]?(?:[ \t].*)?$", re.MULTILINE)


def _check_insertable(text: str | None, version: str | None, subject: str) -> None:
    if text is None:
        return
    first = _SECTION.search(text)
    if first is not None and _UNRELEASED.fullmatch(text[first.start() :].partition("\n")[0]):
        raise ReleaseError(
            f"{subject} starts with an Unreleased section; curtains writes each release's "
            "section from the commit messages, so move its entries into them and remove the "
            "section."
        )
    if version is not None and _heading(version).search(text):
        raise ReleaseError(f"{subject} already has an entry for {version}.")


def insert_section(text: str | None, version: str, section: str, subject: str) -> str:
    _check_insertable(text, version, subject)
    if text is None or not text.strip():
        return f"{_TITLE}\n{section}"
    first = _SECTION.search(text)
    if first is None:
        return f"{text.rstrip()}\n\n{section}"
    return f"{text[: first.start()]}{section}\n{text[first.start() :]}"


def extract_section(text: str, version: str, subject: str) -> str:
    heading = _heading(version).search(text)
    if heading is None:
        raise ReleaseError(f"{subject} has no entry for {version}.")
    following = _SECTION.search(text, heading.end())
    lines = text[heading.end() : None if following is None else following.start()].splitlines()
    while lines and (not lines[-1].strip() or _LINK_DEFINITION.fullmatch(lines[-1].strip())):
        lines.pop()
    body = "\n".join(lines).strip("\n")
    if not body.strip():
        raise ReleaseError(f"{subject} has an empty entry for {version}.")
    return body + "\n"


@dataclass(frozen=True, slots=True)
class Changelog:
    root: Path
    path: str
    date: str
    messages: tuple[str, ...]

    def section(self, version: Version) -> str:
        return render_section(format_version(version), self.date, self.messages)

    def _read(self) -> str | None:
        try:
            return (self.root / self.path).read_text(encoding="utf-8", newline="")
        except FileNotFoundError:
            return None
        except (OSError, UnicodeError) as error:
            raise ReleaseError(f"Cannot read the changelog {self.path}: {error}") from error

    def check(self, version: Version | None) -> None:
        _check_insertable(
            self._read(), None if version is None else format_version(version), self.path
        )

    def write(self, version: Version) -> None:
        text = insert_section(
            self._read(), format_version(version), self.section(version), self.path
        )
        try:
            (self.root / self.path).write_text(text, encoding="utf-8", newline="")
        except OSError as error:
            raise ReleaseError(f"Cannot write the changelog {self.path}: {error}") from error
