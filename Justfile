[private]
default:
    @just --list

setup:
    @uv sync --locked --all-groups
    @lefthook install
    @just doctor

doctor:
    @python3 scripts/doctor.py

test:
    @uv run --locked pytest -m 'not packaging' -q

coverage:
    @uv run --locked pytest -m 'not packaging' --cov --cov-report=term-missing --cov-report=html --cov-report=xml -q

check-package:
    @uv run --locked pytest -m packaging -q

lint:
    @uv run --locked ruff check

lint-imports:
    @uv run --locked pylint src/curtaincall

format:
    @uv run --locked ruff format

typecheck:
    @uv run --locked mypy

check-static:
    @uv run --locked ruff check
    @uv run --locked ruff format --check
    @uv run --locked pylint src/curtaincall
    @uv run --locked mypy

check: check-static test

build:
    @rm -rf dist build
    @uv build --sdist
    @uv build --wheel dist/curtaincall-*.tar.gz

# Build the sdist and wheel, then install each into a fresh environment and smoke-test it.
check-dist: build
    #!/usr/bin/env bash
    set -euo pipefail
    version=$(uv version --short)
    work=$(mktemp -d)
    trap 'rm -rf "$work"' EXIT
    for archive in "dist/curtaincall-${version}-py3-none-any.whl" "dist/curtaincall-${version}.tar.gz"; do
        if [ ! -f "$archive" ]; then
            echo "check-dist: $archive was not built" >&2
            exit 1
        fi
        env_dir="$work/$(basename "$archive")-env"
        uv venv --quiet --python 3.13 "$env_dir"
        uv pip install --quiet --offline --no-deps --python "$env_dir/bin/python" "$archive"
        (cd "$work" && "$env_dir/bin/curtains" --help > /dev/null)
        reported=$(cd "$work" && "$env_dir/bin/curtains" --version)
        if [ "$reported" != "curtains $version" ]; then
            echo "check-dist: $archive reports '$reported', expected 'curtains $version'" >&2
            exit 1
        fi
    done

# Render dist/formula/curtaincall.rb from HEAD's source archive, or from a release tag's GitHub archive.
render-formula tag="":
    #!/usr/bin/env bash
    set -euo pipefail
    name=curtaincall
    tag={{quote(tag)}}
    formula="dist/formula/$name.rb"
    mkdir -p dist/formula
    if [ -z "$tag" ]; then
        version=$(uv version --short)
        archive="$PWD/dist/formula/$name-$version.tar.gz"
        git archive --format=tar.gz --prefix="$name-$version/" -o "$archive" HEAD
        python3 {{quote(justfile_directory() / "scripts" / "release_workflow.py")}} formula "v$version" "$archive" "$formula.tmp"
        awk -v url="file://$archive" -v version="$version" '
            /^  url / && !found { print "  url \"" url "\""; print "  version \"" version "\""; found = 1; next }
            { print }
            END { if (!found) { print "render-formula: no url line in the rendered formula" > "/dev/stderr"; exit 1 } }
        ' "$formula.tmp" > "$formula"
        rm "$formula.tmp"
    else
        work=$(mktemp -d)
        trap 'rm -rf "$work"' EXIT
        curl --fail --location --retry 3 --silent --show-error --output "$work/source.tar.gz" \
            "https://github.com/nielsmadan/$name/archive/refs/tags/$tag.tar.gz"
        python3 {{quote(justfile_directory() / "scripts" / "release_workflow.py")}} formula "$tag" "$work/source.tar.gz" "$formula"
    fi

# Install and test dist/formula/curtaincall.rb through a throwaway Homebrew tap; CI only.
check-formula:
    #!/usr/bin/env bash
    set -euo pipefail
    if [ -z "${CI:-}" ]; then
        echo "check-formula installs into Homebrew, so it runs only in CI (with CI set)" >&2
        exit 1
    fi
    name=curtaincall
    tap="nielsmadan/$name-check"
    formula="dist/formula/$name.rb"
    if [ ! -f "$formula" ]; then
        echo "check-formula: $formula is missing; run just render-formula first" >&2
        exit 1
    fi
    cleanup() {
        brew uninstall --force "$tap/$name" > /dev/null 2>&1 || true
        brew untap --force "$tap" > /dev/null 2>&1 || true
    }
    trap cleanup EXIT
    cleanup
    brew tap-new --no-git "$tap"
    cp "$formula" "$(brew --repository "$tap")/Formula/$name.rb"
    brew install --build-from-source "$tap/$name"
    brew test "$tap/$name"

install:
    @uv tool install --reinstall --force .

install-editable:
    @uv tool install --reinstall --force --editable .

uninstall:
    @uv tool uninstall curtaincall

clean:
    @rm -rf dist build .pytest_cache .mypy_cache .ruff_cache htmlcov .coverage coverage.xml

release *args:
    @LEFTHOOK=0 uv run --locked curtains {{args}}
