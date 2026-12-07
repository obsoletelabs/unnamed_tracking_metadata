"""Split the pytest run into balanced shards by test file, one set of files per CI job.

Atlas tests that use PostgreSQL (``ATLAS_TEST_PG_URL``) create and drop schemas in one database, so the
shards must never share a database: each shard runs in its own CI job with its own ``postgres:16`` service
container and receives WHOLE test files (never single tests, so a file's module-level state and fixtures stay
in one process, exactly as in a serial run). Files are balanced by the durations in
``tools/ci_test_shards_timings.json``; a file with no recorded duration gets a default weight.

Balance: greedy longest-first placement (sort by weight, descending; put each file on the shard with the least
total so far; ties break on file name and shard index), so the plan is deterministic and independent of the
order the files are discovered in. The recorded durations were derived from the timestamps of the progress
lines of the serial ``pytest -q`` run in CI (see ``update-timings`` for how to refresh them from JUnit XML).

Commands (run from anywhere; paths are relative to the repository root, POSIX style):

* ``github-output``: print ``matrix=`` and ``count=`` lines to append to ``$GITHUB_OUTPUT``.
* ``files --shard N``: print the test files of shard ``N`` (1-based), one per line.
* ``check [--against-pytest]``: fail unless every test file is in exactly one shard and no shard is empty;
  with ``--against-pytest`` also fail unless the files found here are exactly the files ``pytest --collect-only``
  collects (needs the dev dependencies).
* ``update-timings REPORT.xml...``: rewrite the timing file from pytest JUnit XML reports.

``--shards`` (default ``$ATLAS_TEST_SHARDS`` or 4) is the shard count for every command except ``update-timings``.
Only the standard library is used, so the planning job needs no dependency install.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import xml.etree.ElementTree as ET
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path

DEFAULT_SHARDS = 4
# Seconds assumed for a test file with no recorded duration: roughly the median file, so a new file lands
# somewhere sensible until the timings are refreshed.
DEFAULT_WEIGHT = 10.0

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
TIMINGS_PATH = Path(__file__).resolve().with_name("ci_test_shards_timings.json")
TIMINGS_FORMAT = 1
# The same patterns pytest collects by default; pyproject.toml sets testpaths = ["tests"].
TEST_FILE_PATTERNS = ("test_*.py", "*_test.py")
TESTS_DIRECTORY = "tests"


class ShardError(Exception):
    """The shard plan is not a valid partition of the test files."""


def discover_test_files(root: Path = REPOSITORY_ROOT) -> list[str]:
    """Every collected test file as a sorted POSIX path relative to ``root``."""
    found: set[str] = set()
    for pattern in TEST_FILE_PATTERNS:
        for path in (root / TESTS_DIRECTORY).rglob(pattern):
            if path.is_file() and "__pycache__" not in path.parts:
                found.add(path.relative_to(root).as_posix())
    return sorted(found)


def load_timings(path: Path = TIMINGS_PATH) -> dict[str, float]:
    if not path.exists():
        return {}
    document = json.loads(path.read_text(encoding="utf-8"))
    if document.get("format") != TIMINGS_FORMAT:
        raise ShardError(f"{path} has an unsupported format: {document.get('format')!r}")
    return {name: float(seconds) for name, seconds in document["files"].items()}


def assign_shards(
    files: Iterable[str],
    timings: Mapping[str, float],
    shard_count: int,
    default_weight: float = DEFAULT_WEIGHT,
) -> list[list[str]]:
    """Greedy longest-first placement; deterministic because ties break on name and shard index."""
    if shard_count < 1:
        raise ShardError("The shard count must be at least 1")
    weights = {name: timings.get(name, default_weight) for name in files}
    shards: list[list[str]] = [[] for _ in range(shard_count)]
    totals = [0.0] * shard_count
    for name in sorted(weights, key=lambda item: (-weights[item], item)):
        lightest = min(range(shard_count), key=lambda index: (totals[index], index))
        shards[lightest].append(name)
        totals[lightest] += weights[name]
    return [sorted(shard) for shard in shards]


def verify_assignment(shards: Sequence[Sequence[str]], files: Iterable[str]) -> None:
    """Raise unless every file appears in exactly one shard and no shard is empty."""
    expected = set(files)
    seen: dict[str, int] = {}
    duplicated: list[str] = []
    for index, shard in enumerate(shards, start=1):
        for name in shard:
            if name in seen:
                duplicated.append(f"{name} (shards {seen[name]} and {index})")
            seen[name] = index
    problems = []
    if duplicated:
        problems.append("assigned to more than one shard: " + ", ".join(sorted(duplicated)))
    unassigned = sorted(expected - set(seen))
    if unassigned:
        problems.append("not assigned to any shard: " + ", ".join(unassigned))
    unknown = sorted(set(seen) - expected)
    if unknown:
        problems.append("assigned but not a test file: " + ", ".join(unknown))
    empty = [str(index) for index, shard in enumerate(shards, start=1) if not shard]
    if empty and expected:
        problems.append("empty shards: " + ", ".join(empty))
    if problems:
        raise ShardError("Invalid test shard plan; " + "; ".join(problems))


def plan(
    root: Path = REPOSITORY_ROOT,
    timings: Mapping[str, float] | None = None,
    shard_count: int = DEFAULT_SHARDS,
) -> tuple[list[list[str]], list[str]]:
    """Discover the files, assign them and verify the partition."""
    files = discover_test_files(root)
    if not files:
        raise ShardError(f"No test files found under {root / TESTS_DIRECTORY}")
    recorded = load_timings() if timings is None else timings
    shards = assign_shards(files, recorded, shard_count)
    verify_assignment(shards, files)
    return shards, files


def estimated_seconds(shard: Iterable[str], timings: Mapping[str, float]) -> float:
    return sum(timings.get(name, DEFAULT_WEIGHT) for name in shard)


def pytest_collected_files(root: Path = REPOSITORY_ROOT) -> set[str]:
    """The test files ``pytest --collect-only`` finds, as POSIX paths relative to ``root``."""
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider"],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    # Exit 0 collects fine; any other status (collection error, no tests) means the file set is not trustworthy.
    if result.returncode != 0:
        output = result.stdout[-2000:] + result.stderr[-2000:]
        raise ShardError(f"pytest --collect-only failed ({result.returncode}):\n{output}")
    return {line.split("::", 1)[0] for line in result.stdout.splitlines() if "::" in line}


def verify_against_pytest(files: Iterable[str], collected: set[str]) -> None:
    ours = set(files)
    problems = []
    if collected - ours:
        problems.append("collected by pytest but not found here: " + ", ".join(sorted(collected - ours)))
    if ours - collected:
        problems.append("found here but collects no tests in pytest: " + ", ".join(sorted(ours - collected)))
    if problems:
        raise ShardError("Test file discovery disagrees with pytest; " + "; ".join(problems))


def timings_from_reports(reports: Iterable[Path], files: Sequence[str]) -> dict[str, float]:
    """Sum JUnit test durations per test file.

    Pytest's default JUnit output names tests by dotted module path (``tests.sub.test_x.Class``) rather
    than by file, so the module is matched against the known test files.
    """
    known = set(files)
    modules = {name.removesuffix(".py").replace("/", "."): name for name in files}
    totals: dict[str, float] = {}
    unmatched = 0
    for report in reports:
        for case in ET.parse(report).getroot().iter("testcase"):
            name = case.get("file")
            if name is None:
                parts = (case.get("classname") or "").split(".")
                name = next(
                    (
                        modules[".".join(parts[:length])]
                        for length in range(len(parts), 0, -1)
                        if ".".join(parts[:length]) in modules
                    ),
                    None,
                )
            if name is None or name not in known:
                unmatched += 1
                continue
            totals[name] = totals.get(name, 0.0) + float(case.get("time") or 0.0)
    if not totals:
        raise ShardError("No test case in the reports matched a test file")
    if unmatched:
        print(f"Ignored {unmatched} test cases that matched no test file", file=sys.stderr)
    return totals


def write_timings(timings: Mapping[str, float], note: str, path: Path = TIMINGS_PATH) -> None:
    document = {
        "format": TIMINGS_FORMAT,
        "unit": "seconds",
        "note": note,
        "files": {name: round(timings[name], 1) for name in sorted(timings)},
    }
    path.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")


def _describe(shards: Sequence[Sequence[str]], timings: Mapping[str, float]) -> str:
    totals = [estimated_seconds(shard, timings) for shard in shards]
    lines = [
        f"shard {index}: {len(shard)} files, estimated {total / 60:.1f} min"
        for index, (shard, total) in enumerate(zip(shards, totals, strict=True), start=1)
    ]
    unrecorded = sum(1 for shard in shards for name in shard if name not in timings)
    lines.append(
        f"spread {(max(totals) - min(totals)) / 60:.1f} min; "
        f"{unrecorded} files use the default weight of {DEFAULT_WEIGHT:g}s"
    )
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    github_output = commands.add_parser("github-output", help="print the matrix and shard count for Actions")
    files_command = commands.add_parser("files", help="print the test files of one shard")
    files_command.add_argument("--shard", type=int, required=True, help="1-based shard number")
    check_command = commands.add_parser("check", help="verify that every test file is in exactly one shard")
    check_command.add_argument("--against-pytest", action="store_true", help="also compare with pytest --collect-only")
    for sized in (files_command, check_command, github_output):
        sized.add_argument(
            "--shards", type=int, default=int(os.environ.get("ATLAS_TEST_SHARDS") or DEFAULT_SHARDS), help="shard count"
        )
    update = commands.add_parser("update-timings", help="rewrite the timing file from JUnit XML")
    update.add_argument("reports", nargs="+", type=Path)
    arguments = parser.parse_args(argv)

    try:
        if arguments.command == "update-timings":
            files = discover_test_files()
            measured = timings_from_reports(arguments.reports, files)
            # Keep recorded files the reports did not cover; drop files that no longer exist.
            merged = {name: seconds for name, seconds in load_timings().items() if name in files}
            merged.update(measured)
            write_timings(merged, "Seconds per test file, summed from pytest JUnit XML (setup and teardown included).")
            print(f"Recorded {len(measured)} of {len(files)} test files in {TIMINGS_PATH.name}")
            return 0

        shards, files = plan(shard_count=arguments.shards)
        if arguments.command == "github-output":
            print(f"matrix={json.dumps({'shard': list(range(1, len(shards) + 1))})}")
            print(f"count={len(shards)}")
        elif arguments.command == "files":
            if not 1 <= arguments.shard <= len(shards):
                raise ShardError(f"--shard must be between 1 and {len(shards)}")
            print("\n".join(shards[arguments.shard - 1]))
        else:
            if arguments.against_pytest:
                verify_against_pytest(files, pytest_collected_files())
            print(f"{len(files)} test files, each in exactly one of {len(shards)} shards")
            print(_describe(shards, load_timings()))
    except (ShardError, OSError, ET.ParseError, ValueError, KeyError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
