"""Regression tests for showing open findings omitted from the PR record (#3979)."""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from diaktoros import ci, findings, issue_facts, state
from diaktoros.run_supervisor import pr_facts, turn_prompts

REPO = "acme/widget"
HEAD1 = "a" * 40
HEAD2 = "b" * 40
F1_TEXT = "[correctness]: src/app.py:12: handles empty list wrongly"
F2_TEXT = "[test]: tests/test_app.py: missing edge-case test"


class OpenFindingsPromptTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.loop = {
            "repo": REPO,
            "state_dir": str(Path(self.tmp.name) / "state"),
            "cap": 3,
            "fixers": ["fix"],
            "reviewers": ["review"],
            "reviewer_seat": "review",
            "seats": {
                "reviewer": {"login": "review", "agent": "Rex"},
                "fixer": {"login": "fix", "agent": "Fix"},
            },
        }
        self.st = state.state_for(self.loop)
        self.change = pr_facts.PRChange("## The change under review", "", description="")
        self.row = {"seat": "reviewer", "repo": REPO, "pr": 7, "head": HEAD2}

    def _review(self, rid: int, state_name: str, body: str, at: str, commit: str = HEAD1) -> dict:
        return {
            "id": rid,
            "user": {"login": "review"},
            "state": state_name,
            "body": body,
            "commit_id": commit,
            "submitted_at": at,
        }

    def _prompt(self, reviews: list, seat: str = "reviewer", seen=None) -> str:
        with mock.patch.object(ci, "read", return_value=ci.CIState()), \
                mock.patch.object(issue_facts, "section", return_value=""), \
                mock.patch.object(turn_prompts, "reproduction_section", return_value=""), \
                mock.patch.object(turn_prompts, "reconsider_section", return_value=""), \
                mock.patch.object(turn_prompts, "answered_findings_section", return_value=""), \
                mock.patch("diaktoros.ci_tests.read", return_value=None), \
                mock.patch("diaktoros.ci_tests.section", return_value=""), \
                mock.patch("diaktoros.ci_fix.fix_history", return_value=""), \
                mock.patch("diaktoros.ci_fix.still_red", return_value=""), \
                mock.patch("diaktoros.gh.issue_comments_read", return_value=([], "")), \
                mock.patch("diaktoros.accepted_findings.settle", side_effect=lambda _l, _n, e: e):
            return str(turn_prompts.isolated_prompt(
                self.loop, {**self.row, "seat": seat}, reviews, change=self.change, seen=seen,
            ))

    def test_dismissed_review_finding_is_shown_with_its_text(self):
        """F1 raised, its review dismissed by a person, no answer: the next prompt shows F1's text."""
        entry = findings.apply({}, HEAD1, f"F1 {F1_TEXT}\n", at=100.0, review=10)
        self.st.findings_put(7, entry)

        dismissed = self._review(10, "DISMISSED", f"F1 {F1_TEXT}", "2026-12-01T00:00:00Z")
        text = self._prompt([dismissed])

        self.assertIn("## Open findings not shown in the PR record below", text)
        self.assertIn(f"> F1: {F1_TEXT}", text)
        self.assertLess(
            text.index("## Open findings not shown in the PR record below"),
            text.index("## PR record (read by the host from GitHub"),
        )
        # Fixer seat does not receive this reviewer-only section.
        self.assertNotIn("## Open findings not shown in the PR record below",
                         self._prompt([dismissed], seat="fixer"))

    def test_finding_whose_review_is_shown_is_not_repeated(self):
        """A finding whose review is shown in the PR record isn't repeated."""
        entry = findings.apply({}, HEAD1, f"F1 {F1_TEXT}\n", at=100.0, review=10)
        self.st.findings_put(7, entry)

        shown = self._review(10, "CHANGES_REQUESTED", f"F1 {F1_TEXT}", "2026-12-01T00:00:00Z")
        seen = []
        text = self._prompt([shown], seen=seen)

        self.assertEqual(seen, [10])
        self.assertNotIn("## Open findings not shown in the PR record below", text)
        self.assertIn(f"F1 {F1_TEXT}", text)

    def test_finding_in_review_left_out_for_length_is_shown(self):
        """A finding in a review the record left out for length (RECORD_ITEMS cap) is shown."""
        entry = findings.apply({}, HEAD1, f"F1 {F1_TEXT}\n", at=100.0, review=10)
        entry = findings.apply(entry, HEAD2, f"F2 {F2_TEXT}\n", at=200.0, review=20)
        self.st.findings_put(7, entry)

        old_review = self._review(10, "CHANGES_REQUESTED", f"F1 {F1_TEXT}", "2026-12-01T00:00:00Z")
        new_review = self._review(20, "CHANGES_REQUESTED", f"F2 {F2_TEXT}", "2026-12-02T00:00:00Z",
                                  commit=HEAD2)
        seen = []
        with mock.patch.object(pr_facts, "RECORD_ITEMS", 1):
            text = self._prompt([old_review, new_review], seen=seen)

        self.assertEqual(seen, [20])
        self.assertIn("## Open findings not shown in the PR record below", text)
        self.assertIn(f"> F1: {F1_TEXT}", text)
        self.assertNotIn("> F2:", text)


if __name__ == "__main__":
    unittest.main()
