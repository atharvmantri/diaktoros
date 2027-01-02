#!/usr/bin/env python3
"""The report's shadow-found issue count holds past SQLite's bind limit (#3559).

``shadow_found`` looks up the fixes of every issue filed in the window. It bound them all into
one ``IN (...)`` list, so at SQLite's oldest limit (999 host parameters) 999 issues failed the
read, and the whole section came back empty as if the table were missing. Each connection here
carries that limit, whatever the local SQLite's own is.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import pathlib
import sqlite3
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import test_stats as ts  # noqa: E402
from diaktoros import stats, stats_shadow  # noqa: E402
from diaktoros.state import ledger  # noqa: E402

REPO, NOW, DAY = ts.REPO, ts.NOW, ts.DAY
SINCE = NOW - 7 * DAY
OLD_LIMIT = 999


class ShadowFoundBatches(ts.Ledger):
    for _name in [n for n in dir(ts.Ledger) if n.startswith("test")]:      # not its base's
        locals()[_name] = None
    del _name

    def setUp(self):
        super().setUp()
        real_open = stats_shadow.read_only

        def limited(*args, **kwargs):
            con = real_open(*args, **kwargs)
            con.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, OLD_LIMIT)
            return con
        patched = mock.patch.object(stats_shadow, "read_only", limited)
        patched.start()
        self.addCleanup(patched.stop)

    def file_issues(self, count):
        """Issues 1 to ``count``, and only those, filed in the window by one shadow run."""
        run_id = self.turn(10, "shadow", NOW - 5000)
        with ledger.connect(self.db) as con:
            con.execute("DELETE FROM shadow_issues")
            con.executemany(
                "INSERT INTO shadow_issues(run_id,seq,repo,pr,head,title,title_key,body,labels,"
                "state,issue_number,created,updated) VALUES(?,?,?,10,?,?,?,'b','[]','posted',?,?,?)",
                [(run_id, n, REPO, "a" * 40, f"t{n}", f"t{n}", n, NOW - 5000, NOW - 5000)
                 for n in range(1, count + 1)])

    def found(self, pr_state=lambda number: "open"):
        """The section as the weekly report gives it."""
        return stats.report({"repo": REPO, "id": "w"}, self.db, SINCE, NOW, breaches={},
                            pr_state=pr_state, tracked={})["shadow_found"]

    def test_every_filed_issue_is_counted_at_and_past_the_bind_limit(self):
        self.assertEqual(self.found(), {})
        for count in (500, 501, 998, 999, 1000):
            with self.subTest(count=count):
                self.file_issues(count)
                self.assertEqual(self.found(), {
                    "filed": count, "fixed": 0, "partial": False,
                    "models": {"unknown": {"filed": count, "fixed": 0}}})

    def test_fixes_in_every_batch_count_once_per_issue_and_keep_the_read_cap(self):
        self.file_issues(1000)
        self.proposal(1, "pr", 2001, NOW - 1000)              # two fixes for one issue: one merged
        self.proposal(1, "pr", 2002, NOW - 900)
        self.proposal(500, "pr", 2003, NOW - 800)             # the last of the first batch
        self.proposal(501, "pr", 2004, NOW - 700)             # the first of the second
        self.proposal(1000, "pr", 2005, NOW + 30 * DAY)       # proposed after the window
        states = {2001: "closed", 2002: "merged", 2003: "merged", 2004: "open", 2005: "merged"}
        read = []

        def pr_state(number):
            read.append(number)
            return states[number]
        found = self.found(pr_state)
        self.assertEqual((found["filed"], found["fixed"], found["partial"]), (1000, 3, False))
        read.clear()
        with mock.patch.object(stats, "FIX_READS_MAX", 2):
            found = stats_shadow.shadow_found(self.db, REPO, SINCE, NOW, pr_state)
        self.assertEqual(read, [2001, 2002])                  # in issue order, up to the cap
        self.assertEqual((found["filed"], found["fixed"], found["partial"]), (1000, 1, True))

    def test_a_ledger_without_a_table_still_reads_as_none_filed(self):
        self.file_issues(3)
        for table in ("issue_fixes", "shadow_issues"):
            with self.subTest(missing=table):
                with ledger.connect(self.db) as con:
                    con.execute(f"DROP TABLE {table}")
                self.assertEqual(
                    stats_shadow.shadow_found(self.db, REPO, SINCE, NOW, lambda n: "open"), {})

    def test_shadow_outcomes_missing_table_returns_empty(self):
        with ledger.connect(self.db) as con:
            con.execute("DROP TABLE shadow_reviews")
        self.assertEqual(stats_shadow.shadow_outcomes(self.db, REPO, SINCE, NOW, {}), {})

    def test_unexpected_operational_error_is_raised(self):
        import sqlite3
        self.file_issues(1)

        class LockedCon:
            row_factory = None

            def execute(self, *_args, **_kwargs):
                raise sqlite3.OperationalError("database is locked")

            def close(self):
                pass

        with mock.patch.object(stats_shadow, "read_only", return_value=LockedCon()):
            with self.assertRaisesRegex(sqlite3.OperationalError, "database is locked"):
                stats_shadow.shadow_found(self.db, REPO, SINCE, NOW, lambda n: "open")
            with self.assertRaisesRegex(sqlite3.OperationalError, "database is locked"):
                stats_shadow.shadow_outcomes(self.db, REPO, SINCE, NOW, {})


if __name__ == "__main__":
    unittest.main()
