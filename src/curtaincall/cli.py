import argparse
import os
import sys
import time
from collections.abc import Sequence
from importlib.metadata import version
from typing import Final

from curtaincall import ci, pins, run
from curtaincall.arguments import add_location_arguments
from curtaincall.config import load_config
from curtaincall.errors import NothingToRelease, ReleaseCancelled, ReleaseError
from curtaincall.finalize import finalize_release
from curtaincall.git import resolve_location
from curtaincall.models import FinalizeRequest, ReleaseRequest
from curtaincall.process import command_environment
from curtaincall.release import prepare_release, release

NOTHING_RELEASED: Final = 3


_LOCATION_OPTIONS: Final = ("--config", "--directory")


def _subcommand_arguments(arguments: list[str], name: str) -> list[str] | None:
    index = 0
    while index < len(arguments):
        token = arguments[index]
        if token in _LOCATION_OPTIONS:
            index += 2
        elif token.startswith(tuple(f"{option}=" for option in _LOCATION_OPTIONS)):
            index += 1
        else:
            break
    if arguments[index : index + 1] != [name]:
        return None
    return [*arguments[:index], *arguments[index + 1 :]]


def _add_release_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("version", nargs="?", metavar="patch|minor|major|VERSION")
    add_location_arguments(parser)
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview the release without running checks or changing anything",
    )
    parser.add_argument("--yes", action="store_true", help="Confirm an unattended release")
    parser.add_argument(
        "--keep-pins",
        action="store_true",
        help="Release without checking or updating the policy's pins",
    )
    parser.add_argument(
        "--recheck",
        action="store_true",
        help="Run every preflight command, even those recorded as passed for this tree",
    )


def _run_prepare(arguments: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="curtains prepare",
        description=(
            "Prepare a release locally on a candidate branch without creating a tag or pushing."
        ),
    )
    _add_release_options(parser)
    args = parser.parse_args(arguments)
    try:
        environment = command_environment(os.environ)
        location = resolve_location(args.directory, args.config, environment)
        prepare_release(
            location.root,
            location.config_path,
            load_config(location.config_path),
            ReleaseRequest(
                version=args.version,
                dry_run=args.dry_run,
                yes=args.yes,
                keep_pins=args.keep_pins,
                recheck=args.recheck,
            ),
            environment,
            prompt=input if sys.stdin.isatty() else None,
            clock=time.time,
        )
    except NothingToRelease as nothing:
        print(nothing)
        return NOTHING_RELEASED
    except ReleaseCancelled as cancelled:
        print(f"\n{cancelled}", file=sys.stderr)
        return 130 if cancelled.left_changes else 0
    except (EOFError, KeyboardInterrupt):
        print("\nRelease preparation cancelled.", file=sys.stderr)
        return 0
    except ReleaseError as error:
        print(f"curtains: {error}", file=sys.stderr)
        return 1
    return 0


def _run_finalize(arguments: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="curtains finalize",
        description=(
            "Create and push an annotated release tag on an explicit merged commit "
            "whose tree matches a prepared release."
        ),
    )
    add_location_arguments(parser)
    parser.add_argument("tag", metavar="TAG", help="Prepared release tag to publish")
    parser.add_argument(
        "commit",
        metavar="COMMIT",
        help="Full commit SHA merged onto the configured release branch",
    )
    parser.add_argument(
        "--prepared",
        metavar="CANDIDATE_COMMIT",
        help="Require the prepared release record to match this full candidate commit SHA",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate and preview tag publication without fetching, tagging or pushing",
    )
    parser.add_argument("--yes", action="store_true", help="Confirm unattended tag publication")
    args = parser.parse_args(arguments)
    try:
        environment = command_environment(os.environ)
        location = resolve_location(args.directory, args.config, environment)
        finalize_release(
            location.root,
            location.config_path,
            load_config(location.config_path),
            FinalizeRequest(
                tag=args.tag,
                commit=args.commit,
                prepared=args.prepared,
                dry_run=args.dry_run,
                yes=args.yes,
            ),
            environment,
            prompt=input if sys.stdin.isatty() else None,
        )
    except ReleaseCancelled as cancelled:
        print(f"\n{cancelled}", file=sys.stderr)
        return 130 if cancelled.left_changes else 0
    except (EOFError, KeyboardInterrupt):
        print("\nRelease finalization cancelled.", file=sys.stderr)
        return 0
    except ReleaseError as error:
        print(f"curtains: {error}", file=sys.stderr)
        return 1
    return 0


def _dispatch_subcommand(arguments: list[str]) -> int | None:
    for name, handler in (
        ("ci", ci.main),
        ("prepare", _run_prepare),
        ("finalize", _run_finalize),
    ):
        sub_arguments = _subcommand_arguments(arguments, name)
        if sub_arguments is not None:
            return handler(sub_arguments)
    if arguments[:1] == ["pins"]:
        return pins.main(arguments[1:])
    if arguments[:1] == ["run"]:
        return run.main(arguments[1:])
    return None


def main(argv: Sequence[str] | None = None) -> int:
    arguments = sys.argv[1:] if argv is None else list(argv)
    dispatched = _dispatch_subcommand(arguments)
    if dispatched is not None:
        return dispatched
    parser = argparse.ArgumentParser(
        prog="curtains",
        usage=(
            "%(prog)s [options] [patch|minor|major|VERSION]\n"
            "       %(prog)s [--config CONFIG] [--directory DIRECTORY] prepare [options] [patch|minor|major|VERSION]\n"
            "       %(prog)s [--config CONFIG] [--directory DIRECTORY] finalize [options] TAG COMMIT\n"
            "       %(prog)s [--config CONFIG] [--directory DIRECTORY] ci COMMAND ...\n"
            "       %(prog)s pins COMMAND ...\n"
            "       %(prog)s run [--] COMMAND ..."
        ),
        description="Prepare, tag and push a Git release.",
        epilog=(
            "Two-step releases: run 'curtains prepare --help' and 'curtains finalize --help'. "
            "CI commands: run 'curtains ci --help'. Pins: run 'curtains pins --help'. "
            "Recording passes: run 'curtains run --help'."
        ),
    )
    _add_release_options(parser)
    parser.add_argument(
        "--version",
        action="version",
        version=f"curtains {version('curtaincall')}",
        help="Show the curtains version and exit",
    )
    args = parser.parse_args(arguments)
    try:
        environment = command_environment(os.environ)
        location = resolve_location(args.directory, args.config, environment)
        release(
            location.root,
            load_config(location.config_path),
            ReleaseRequest(
                version=args.version,
                dry_run=args.dry_run,
                yes=args.yes,
                keep_pins=args.keep_pins,
                recheck=args.recheck,
            ),
            environment,
            prompt=input if sys.stdin.isatty() else None,
            clock=time.time,
        )
    except NothingToRelease as nothing:
        print(nothing)
        return NOTHING_RELEASED
    except ReleaseCancelled as cancelled:
        print(f"\n{cancelled}", file=sys.stderr)
        return 130 if cancelled.left_changes else 0
    except (EOFError, KeyboardInterrupt):
        print("\nRelease cancelled.", file=sys.stderr)
        return 0
    except ReleaseError as error:
        print(f"curtains: {error}", file=sys.stderr)
        return 1
    return 0
