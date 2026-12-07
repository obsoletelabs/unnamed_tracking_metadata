"""The CI test sharding plan (tools/ci_test_shards.py): every test file runs in exactly one shard."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tools import ci_test_shards as shards_tool

ROOT = Path(__file__).resolve().parents[1]

JUNIT = """<?xml version="1.0" encoding="utf-8"?>
<testsuites><testsuite name="pytest">
<testcase classname="tests.test_a" name="test_one" time="1.50"/>
<testcase classname="tests.test_a.TestGroup" name="test_two" time="2.25"/>
<testcase classname="tests.sub.test_b" name="test_three" time="4.00"/>
<testcase classname="tests.test_unknown" name="test_four" time="9.00"/>
</testsuite></testsuites>
"""


def test_every_file_lands_in_exactly_one_shard():
    files = [f"tests/test_{index}.py" for index in range(23)]
    timings = {name: float(index + 1) for index, name in enumerate(files)}
    shards = shards_tool.assign_shards(files, timings, 4)
    shards_tool.verify_assignment(shards, files)
    assert sorted(name for shard in shards for name in shard) == sorted(files)


def test_assignment_is_deterministic_and_independent_of_input_order():
    files = [f"tests/test_{index}.py" for index in range(17)]
    timings = {name: float(index % 5 + 1) for index, name in enumerate(files)}
    first = shards_tool.assign_shards(files, timings, 3)
    assert first == shards_tool.assign_shards(list(reversed(files)), timings, 3)
    assert first == shards_tool.assign_shards(files, timings, 3)


def test_shards_are_balanced_by_recorded_duration():
    files = ["tests/test_big.py", "tests/test_mid.py", "tests/test_a.py", "tests/test_b.py"]
    timings = {"tests/test_big.py": 100, "tests/test_mid.py": 50, "tests/test_a.py": 50, "tests/test_b.py": 50}
    shards = shards_tool.assign_shards(files, timings, 2)
    assert sorted(shards_tool.estimated_seconds(shard, timings) for shard in shards) == [100, 150]


def test_unrecorded_files_use_the_default_weight():
    files = [f"tests/test_{index}.py" for index in range(8)]
    assert [len(shard) for shard in shards_tool.assign_shards(files, {}, 4)] == [2, 2, 2, 2]


def test_verification_rejects_missing_duplicate_unknown_and_empty():
    files = ["tests/test_a.py", "tests/test_b.py"]
    with pytest.raises(shards_tool.ShardError, match="not assigned to any shard: tests/test_b"):
        shards_tool.verify_assignment([["tests/test_a.py"], []], files)
    with pytest.raises(shards_tool.ShardError, match="more than one shard: tests/test_a.py"):
        shards_tool.verify_assignment([files, ["tests/test_a.py"]], files)
    with pytest.raises(shards_tool.ShardError, match="not a test file: tests/test_c.py"):
        shards_tool.verify_assignment([files, ["tests/test_c.py"]], files)
    with pytest.raises(shards_tool.ShardError, match="empty shards: 2"):
        shards_tool.verify_assignment([files, []], files)


def test_discovery_uses_the_pytest_file_patterns_and_skips_pycache(tmp_path):
    (tmp_path / "tests" / "sub" / "__pycache__").mkdir(parents=True)
    for name in ("tests/test_a.py", "tests/sub/test_b.py", "tests/sub/c_test.py", "tests/helper.py"):
        (tmp_path / name).write_text("", encoding="utf-8")
    (tmp_path / "tests" / "sub" / "__pycache__" / "test_cached.py").write_text("", encoding="utf-8")
    assert shards_tool.discover_test_files(tmp_path) == ["tests/sub/c_test.py", "tests/sub/test_b.py", "tests/test_a.py"]


def test_collected_but_undiscovered_and_discovered_but_uncollected_files_fail():
    with pytest.raises(shards_tool.ShardError, match="collected by pytest but not found here: tests/test_x.py"):
        shards_tool.verify_against_pytest(["tests/test_a.py"], {"tests/test_a.py", "tests/test_x.py"})
    with pytest.raises(shards_tool.ShardError, match="found here but collects no tests in pytest: tests/test_b.py"):
        shards_tool.verify_against_pytest(["tests/test_a.py", "tests/test_b.py"], {"tests/test_a.py"})
    shards_tool.verify_against_pytest(["tests/test_a.py"], {"tests/test_a.py"})


def test_timings_are_summed_per_file_from_junit(tmp_path):
    report = tmp_path / "junit.xml"
    report.write_text(JUNIT, encoding="utf-8")
    totals = shards_tool.timings_from_reports([report], ["tests/test_a.py", "tests/sub/test_b.py"])
    assert totals == {"tests/test_a.py": 3.75, "tests/sub/test_b.py": 4.0}


@pytest.mark.parametrize("count", [1, 2, 3, 4, 5, 8])
def test_the_real_test_tree_is_partitioned_exactly_once(count):
    """Every file under tests/ (this one included) is in exactly one shard, for any shard count."""
    shards, files = shards_tool.plan(ROOT, shard_count=count)
    shards_tool.verify_assignment(shards, files)
    assert len(files) > 100
    assert sum(len(shard) for shard in shards) == len(files) == len(set(files))
    assert "tests/test_ci_test_shards.py" in files


def test_recorded_timings_name_existing_files_only():
    recorded = shards_tool.load_timings()
    files = set(shards_tool.discover_test_files(ROOT))
    assert recorded, "tools/ci_test_shards_timings.json is empty"
    assert set(recorded) <= files, sorted(set(recorded) - files)
    document = json.loads(shards_tool.TIMINGS_PATH.read_text(encoding="utf-8"))
    assert document["format"] == shards_tool.TIMINGS_FORMAT


def test_the_cli_prints_the_matrix_and_refuses_an_out_of_range_shard(capsys):
    assert shards_tool.main(["github-output", "--shards", "4"]) == 0
    assert capsys.readouterr().out.splitlines() == ['matrix={"shard": [1, 2, 3, 4]}', "count=4"]
    assert shards_tool.main(["files", "--shard", "5", "--shards", "4"]) == 1
    assert "--shard must be between 1 and 4" in capsys.readouterr().err
