"""checks/daedalus_checks.py: what it decides, and the files it leaves for the agent. systemctl and docker are not run here."""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path

import pytest

from adapter import checks_source

_spec = importlib.util.spec_from_file_location("daedalus_checks", Path(__file__).resolve().parents[1] / "checks" / "daedalus_checks.py")
checks = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(checks)

NOW = 1_793_400_000.0
VCB = [1_516_316_417, 1_528_134_012, 1_525_080_218, 1_529_178_165, 1_541_365_777, 1_554_663_895, 1_546_702_024]


# ------------------------------------------------------------------ dumps ---

def test_a_fresh_readable_dump_of_the_usual_size_is_ok():
    ok, detail = checks.judge_dump("VCB_20261102_100057.dump", 4, 1_546_704_106, VCB, True, "", 26)
    assert ok and detail == "VCB_20261102_100057.dump: 1.55 GB, 4 h old"


def test_backups_that_stopped_are_named_as_such():
    ok, detail = checks.judge_dump("CCB_20261016_100028.dump", 400, 1_000_000, [1_000_000], True, "", 26)
    assert not ok and detail.startswith("newest dump is 400 h old: backups stopped")


def test_an_unreadable_or_shrunken_dump_is_a_failure():
    assert checks.judge_dump("x.dump", 4, 1_500_000_000, VCB, False, "unexpected end of file", 26) == \
        (False, "x.dump is unreadable: unexpected end of file")
    ok, detail = checks.judge_dump("x.dump", 4, 11_899, VCB, True, "", 26)
    assert not ok and "data is missing" in detail


def test_growth_is_news_not_a_fault():
    """ATLANTIC went from an empty schema (11 899 bytes) to 6.6 MB when the project went live."""
    ok, detail = checks.judge_dump("ATLANTIC_20261101_100022.dump", 4, 6_651_225, [11_899] * 7, True, "", 26)
    assert ok and detail.endswith("559× the usual 0.0 MB")


# ------------------------------------------------------------------- jobs ---

FAILED = {"LoadState": "loaded", "Result": "exit-code", "ExecMainStatus": "1", "ExecMainExitTimestampMonotonic": "123",
          "ExecMainExitTimestamp_unix": str(int(NOW - 3 * 3600))}


def test_a_failed_job_says_why():
    ok, detail = checks.judge_job(FAILED, "Host key verification failed.", NOW)
    assert not ok and detail == "last run 3 h ago failed (exit 1): Host key verification failed."


def test_a_job_that_succeeded_or_never_ran_is_ok():
    assert checks.judge_job({**FAILED, "Result": "success"}, None, NOW) == (True, "last run 3 h ago: ok")
    assert checks.judge_job({"LoadState": "loaded", "ExecMainExitTimestampMonotonic": "0"}, None, NOW)[0]


def test_a_missing_unit_or_a_failed_systemctl_is_not_green():
    """On systemd 249 `--timestamp=unix` made systemctl fail, and every job read as \"has not run\": green."""
    assert checks.judge_job({"LoadState": "not-found"}, None, NOW) == (False, "no such systemd unit")
    assert checks.judge_job({}, None, NOW) == (False, "cannot read the unit (systemctl failed)")


def test_wall_time_comes_from_the_monotonic_stamps():
    shown = "LoadState=loaded\nResult=exit-code\nExecMainStatus=1\nExecMainStartTimestampMonotonic=1000000000\n" \
            "ExecMainExitTimestampMonotonic=1060000000\n"
    props = checks.parse_props(shown, NOW, monotonic_now=1060 + 3 * 3600)          # exited 3 h ago
    assert props["ExecMainExitTimestamp_unix"] == str(int(NOW - 3 * 3600))
    assert props["ExecMainStartTimestamp_unix"] == str(int(NOW - 3 * 3600 - 60))
    assert checks.judge_job(props, None, NOW) == (False, "last run 3 h ago failed (exit 1)")
    assert checks.parse_props("LoadState=loaded\nExecMainStartTimestampMonotonic=0\n", NOW, 5)["ExecMainStartTimestamp_unix"] == "0"


# ------------------------------------------------------------------- disk ---

def _history(days, used_start, per_day, total=77e9):
    return [[d, used_start + d * per_day, total] for d in range(days)]


def test_the_disk_forecast_needs_a_week_of_samples_first():
    assert checks.judge_forecast(_history(3, 31e9, 1e9)) == (True, 2, "collecting history: 3 of 7 days")


@pytest.mark.parametrize(("per_day", "ok", "tier"), [(0.2e9, True, 2), (4e9, False, 2), (7e9, False, 1)])
def test_days_until_full_decide_the_tier(per_day, ok, tier):
    """77 GB disk, 31 GB on day 0, a week of samples: 0.2 GB a day leaves months, 4 GB under a week, 7 GB under a day."""
    history = _history(7, 31e9, per_day)
    assert checks.judge_forecast(history)[:2] == (ok, tier)


def test_a_disk_that_is_not_growing_has_no_forecast():
    assert checks.judge_forecast(_history(10, 31e9, -0.1e9)) == (True, 2, "not filling up over the last 30 days")


# --------------------------------------------------------------- restores ---

STDERR = """pg_restore: while PROCESSING TOC:
pg_restore: from TOC entry 2; 3079 16385 EXTENSION pg_stat_statements
pg_restore: error: could not execute query: ERROR:  extension "pg_stat_statements" is not available
Command was: CREATE EXTENSION IF NOT EXISTS pg_stat_statements WITH SCHEMA public;
pg_restore: from TOC entry 3401; 0 16400 TABLE DATA public users neondb_owner
pg_restore: error: could not execute query: ERROR:  type "vector" does not exist
pg_restore: warning: errors ignored on restore: 2
"""


def test_restore_errors_name_their_toc_entry():
    assert checks.restore_errors(STDERR) == [
        ("EXTENSION pg_stat_statements", 'extension "pg_stat_statements" is not available'),
        ("TABLE DATA public users neondb_owner", 'type "vector" does not exist')]


def test_restore_judgement():
    assert checks.judge_restore("VCB.dump", [], 42, 18_000_000, 600) == (True, "VCB.dump restores: 42 tables, 18000000 rows in 10 min")
    assert not checks.judge_restore("ATLANTIC.dump", [], 3, 0, 5)[0]             # an empty schema restores to nothing
    errors = checks.restore_errors(STDERR)
    ok, detail = checks.judge_restore("TCB.dump", errors[:1] * 47, 19, 8365, 60)  # extensions the cloud has and we do not
    assert ok and "47 restore errors ignored, first: extension" in detail
    ok, detail = checks.judge_restore("TCB.dump", errors, 19, 8365, 60)         # a table without its data is lost data
    assert not ok and detail.startswith("TCB.dump: 1 tables failed to restore, first TABLE DATA public users")


# ---------------------------------------------------------------- plumbing ---

def test_dumps_are_ordered_by_time(tmp_path):
    for i, name in enumerate(("CCB_2.dump", "CCB_1.dump")):
        (tmp_path / name).write_text("x")
        os.utime(tmp_path / name, (1_000 + i, 1_000 + i))
    (tmp_path / "notes.txt").write_text("x")
    assert [p.name for p in checks.dumps(tmp_path, "*.dump")] == ["CCB_2.dump", "CCB_1.dump"]


def test_the_agent_reads_what_the_script_writes(tmp_path):
    checks.write(tmp_path, checks.result("job/file-backup", False, "Host key verification failed.", 2, checks.HOURLY_MAX_AGE_S, NOW))
    (target,) = checks_source.read(str(tmp_path), NOW + 60)
    assert (target.name, target.ok, target.tier) == ("job/file-backup", False, 2)
    assert [p.name for p in tmp_path.iterdir()] == ["job-file-backup.json"]       # no temporary file left behind
    assert json.loads((tmp_path / "job-file-backup.json").read_text())["maxAgeS"] == 3 * 3600
