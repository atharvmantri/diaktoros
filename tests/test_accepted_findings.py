"""#3956: a finding open when the adjudicator accepted the PR is closed for the reviews after it.

Through the live broker (the enforcing entry point), the fixer's gate and the prompt builder, with a
real run ledger and findings record; GitHub is mocked. The ruling is made at ``OLD``; the review is
at ``HEAD``."""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import os
import sqlite3
import sys
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_broker_ipc as tb  # noqa: E402
import test_escalate as te  # noqa: E402
import test_fixer_gating as fg  # noqa: E402
from diaktoros import (bounce, findings, history, repeat_findings, ruling_rescue, stats,  # noqa: E402
                       state as state_mod, util)
from diaktoros.run_supervisor import Supervisor, production_ledger, turn_prompts  # noqa: E402

OLD, HEAD, REPO = "b" * 40, tb.HEAD, tb.REPO
CLAIM = ("[unchecked]: src/a.py:3: whether the CI fix weakened a test. Missing: its patch. "
         "Looked: /opt/review/pr.diff")
DEFECT = "[correctness]: src/a.py:9: the last page is skipped"
CLEAN = "No defect found.\nNot verified: nothing"


def ruled(db, repo, verdict="ACCEPT", launched=300, landed=200):
    """A ruling at ``OLD``: its turn launched, and its verdict recorded, that long ago."""
    now = time.time()
    with closing(sqlite3.connect(db)) as con, con:
        n = con.execute("SELECT COUNT(*) FROM rulings").fetchone()[0] + 1
        con.execute("INSERT INTO runs(id,delivery,repo,pr,head,seat,state,attempts,turn_key,"
                    "launch_intent,created,updated) VALUES(?,?,?,7,?,'adjudicator','succeeded',1,"
                    "?,?,?,?)", (f"r{n}", f"r{n}", repo, OLD, f"breach:{n}", now - launched,
                                 now - launched, now))
        con.execute("INSERT INTO rulings(run_id,repo,pr,head,turn_key,verdict,body,created,"
                    "updated) VALUES(?,?,7,?,?,?,'ruled',?,?)",
                    (f"r{n}", repo, OLD, f"breach:{n}", verdict, now - landed, now))


class Base(tb.BrokerIPCBase):
    def setUp(self):
        super().setUp()
        env = mock.patch.dict(os.environ, {"HERMES_HOME": str(self.root / "home")})
        env.start()
        self.addCleanup(env.stop)
        (self.root / "home" / "state").mkdir(parents=True)
        self.db = production_ledger()
        Supervisor(self.db)
        self.st = state_mod.state_for(self.loop)
        for name, value in (("changed_files", {"src/a.py"}), ("check_citations", "")):
            patch = mock.patch.object(findings, name, return_value=value)
            patch.start()
            self.addCleanup(patch.stop)

    def raised(self, *lines, ago=600):
        """The review at ``OLD`` that raised F1, F2, … this many seconds ago."""
        body = "\n".join(f"F{n} {line}" for n, line in enumerate(lines, 1))
        self.st.findings_put(7, findings.apply({}, OLD, body, at=time.time() - ago, review=41))

    def ruled(self, *args, **kw):
        ruled(self.db, REPO, *args, **kw)

    def post(self, body, verdict="APPROVE"):
        return self.send(self.start(), {"operation": "review", "verdict": verdict, "body": body})

    def item(self, fid="F1"):
        return self.st.findings_get(7)["findings"][fid]


class Review(Base):
    def test_an_accepted_finding_neither_needs_a_state_nor_stops_an_approve(self):
        self.raised(CLAIM, DEFECT)
        self.ruled()
        self.assertEqual(self.item()["state"], "open", "the record at the ruled head is as it was")
        self.assertEqual(self.post(CLEAN), {"ok": True, "result": {"accepted": True}})
        for fid in ("F1", "F2"):
            self.assertEqual((self.item(fid)["state"], self.item(fid)["accepted_at"]),
                             ("accepted", OLD))
        self.assertEqual(findings.open_ids(self.st.findings_get(7)), [])

    def test_it_stays_open_unless_the_newest_ruling_accepted_it_and_can_have_seen_it(self):
        def rejected_since():
            self.ruled()
            self.ruled("REJECT", launched=100, landed=50)

        def unreadable():
            self.ruled()
            self.db.write_bytes(b"not a ledger")
        for name, make in (("no ruling", lambda: None), ("a REJECT", lambda: self.ruled("REJECT")),
                           ("a REJECT since", rejected_since),
                           ("stated after its launch", lambda: self.ruled(launched=700)),
                           ("an unreadable ledger", unreadable)):
            with self.subTest(name):
                self.db.unlink(missing_ok=True)
                Supervisor(self.db)
                self.raised(CLAIM)
                make()
                answer = self.post(CLEAN)
                self.assertFalse(answer["ok"], answer)
                self.assertIn("cannot APPROVE with open finding(s) F1", answer["error"])
                self.assertEqual(self.item()["state"], "open")

    def test_a_claim_comes_back_only_as_a_defect_and_a_defect_only_with_something_new(self):
        self.raised(CLAIM, DEFECT)
        self.ruled()
        for line, said in (("F1: open", "tag it as one"),
                           ("F1: open — I still have no patch to read here", "tag it as one"),
                           ("F1 [unchecked]: open — Missing: its patch. Looked: /work", "tag it as one"),
                           ("F1 [correctness]: open", "tag it as one"),
                           ("F2: open", "what this head shows"),
                           ("F2: open — the last page is skipped", "what this head shows")):
            with self.subTest(line):
                answer = self.post(f"{line}\nNot verified: nothing", "REQUEST_CHANGES")
                self.assertFalse(answer["ok"], answer)
                self.assertIn(f"finding {line[:2]} was accepted by the adjudicator at head bbbbbbb",
                              answer["error"])
                self.assertIn(said, answer["error"])
        body = ("F1 [correctness]: open — the merge dropped the assertion on src/a.py:3\n"
                "F2: open — the merge now skips the first page as well\nNot verified: nothing")
        self.assertTrue(self.post(body, "REQUEST_CHANGES")["ok"])
        self.assertEqual((self.item()["state"], self.item()["category"]), ("open", "correctness"))
        self.assertEqual([r["head"] for r in self.item("F2")["rounds"]], [HEAD], "a new count")

    def test_an_approve_cannot_raise_a_closed_finding_again(self):
        """Neither one a ruling accepted nor one an earlier review closed."""
        reopened = "F1 [correctness]: open — the merge dropped the assertion\nNot verified: nothing"
        self.raised(CLAIM)
        self.ruled()
        self.assertIn("open finding(s) F1", self.post(reopened)["error"])
        fixed = findings.apply(self.st.findings_get(7), OLD, "F1: fixed", review=42)
        self.st.findings_put(7, fixed)
        self.assertIn("open finding(s) F1", self.post(reopened)["error"])

    def test_a_finding_raised_after_the_ruling_is_still_the_reviews(self):
        self.raised(CLAIM)
        self.ruled()
        self.assertTrue(self.post(f"F2 {DEFECT}\nNot verified: nothing", "REQUEST_CHANGES")["ok"])
        self.assertEqual((self.item("F1")["state"], self.item("F2")["state"]), ("accepted", "open"))
        self.assertIn("cannot APPROVE with open finding(s) F2", self.post(CLEAN)["error"])

    def test_a_review_the_sweep_settles_is_recorded_the_same_way(self):
        self.raised(CLAIM)
        self.ruled()
        self.assertTrue(findings.record_once(self.loop, 7, HEAD, CLEAN, 43))
        self.assertEqual(self.item()["state"], "accepted")

    def test_a_ruled_review_recorded_after_accept_settles_its_finding_3984(self):
        """A review whose first record write was lost is recorded by the sweep after ACCEPT."""
        self.ruled(launched=300, landed=200)
        submitted = time.time() - 600
        self.assertTrue(findings.record_once(
            self.loop, 7, OLD, f"F1 {CLAIM}\nNot verified: nothing", 41, at=submitted))
        self.assertEqual((self.item()["state"], self.item()["accepted_at"]), ("accepted", OLD))
        self.assertEqual(findings.open_ids(self.st.findings_get(7)), [])
        self.assertEqual(self.post(CLEAN), {"ok": True, "result": {"accepted": True}})

    def test_a_review_recorded_with_time_after_accept_stays_open_3984(self):
        self.ruled(launched=300, landed=200)
        submitted = time.time() - 30
        self.assertTrue(findings.record_once(
            self.loop, 7, HEAD, f"F1 {DEFECT}\nNot verified: nothing", 44, at=submitted))
        self.assertEqual(self.item()["state"], "open")
        self.assertEqual(findings.open_ids(self.st.findings_get(7)), ["F1"])
        answer = self.post(CLEAN)
        self.assertFalse(answer["ok"], answer)
        self.assertIn("cannot APPROVE with open finding(s) F1", answer["error"])

    def test_a_ruled_review_recorded_after_reject_stays_open_3984(self):
        self.ruled("REJECT", launched=300, landed=200)
        submitted = time.time() - 600
        self.assertTrue(findings.record_once(
            self.loop, 7, OLD, f"F1 {CLAIM}\nNot verified: nothing", 41, at=submitted))
        self.assertEqual(self.item()["state"], "open")
        self.assertEqual(findings.open_ids(self.st.findings_get(7)), ["F1"])


class NextStep(te.Base):
    """Who a review after the ruling goes to, whether or not the broker has recorded it yet: the
    gate can run first, and a record can fail (review of #3960, F1)."""
    CLAIM2 = CLAIM.replace("the CI fix", "the merge")

    def setUp(self):
        super().setUp()
        self.db = production_ledger()
        self.db.parent.mkdir(parents=True, exist_ok=True)
        Supervisor(self.db)

    def raised(self, *rounds):
        """F1, stated at each of these ``(head, body)`` before the ruling, then the ruling."""
        entry = {}
        for n, (head, body) in enumerate(rounds, 1):
            entry = findings.apply(entry, head, body, at=time.time() - 600 + n, review=n)
        self.st.findings_put(7, entry)
        ruled(self.db, fg.REPO)

    def review(self, body, recorded, ago=30):
        """A change request at the PR's head, this many seconds ago, recorded or not."""
        if recorded:
            findings.record(self.loop, 7, fg.HEAD, body, review=6)
        return {**te.verdict(6), "submitted_at": util.iso_at(time.time() - ago), "body": body}

    def test_only_unchecked_claims_left_go_to_a_ruling_in_either_order(self):
        for recorded in (True, False):
            with self.subTest(recorded=recorded):
                self.st.breach.unlink(missing_ok=True)
                self.raised((OLD, f"F1 {CLAIM}"))
                review = self.review(f"F2 {self.CLAIM2}\nNot verified: nothing", recorded)
                _, enqueue, breach, _ = self.fixer_gate({**review, "state": "changes_requested"},
                                                        [review], real_breach=True)
                enqueue.assert_not_called()
                breach.assert_called_once()
                self.assertIn("could not check F2, and nothing else", self.st.breach_get(7)["reason"])

    def test_a_defect_raised_again_starts_a_new_count_in_either_order(self):
        old = [(f"{n:040x}", f"F1 {DEFECT}" if n == 1 else "F1: open — still skipped") for n in (1, 2)]
        for recorded in (True, False):
            with self.subTest(recorded=recorded):
                self.raised(*old, (OLD, "F1: open — and still skipped"))
                review = self.review("F1: open — the first page is skipped as well now", recorded)
                loop = {**self.loop, "finding_fix_cap": 2}
                self.assertIsNone(ruling_rescue.owed(loop, self.st, 7, fg.HEAD, review))
                repeat_findings.mark(self.st, 7, fg.HEAD, {"F1": 2}, review)
                self.assertEqual([r["head"] for r in self.st.findings_get(7)["findings"]["F1"]["rounds"]],
                                 [fg.HEAD])

    def test_the_verdict_the_ruling_answered_is_read_as_it_was(self):
        """A base merge carries it to a new head. It is owed the ruling it had, so it stays quiet."""
        old = [(f"{n:040x}", f"F1 {DEFECT}" if n == 1 else "F1: open — still skipped") for n in (1, 2)]
        self.raised(*old, (OLD, "F1: open — and still skipped"))
        review = {**self.review("F1: open — and still skipped", False, ago=599), "id": 3,
                  "commit_id": OLD}
        loop = {**self.loop, "finding_fix_cap": 2}
        self.assertEqual(ruling_rescue.owed(loop, self.st, 7, fg.HEAD, review)[0], "repeat")
        self.assertIsNotNone(ruling_rescue.settled(loop, 7, review))

    def test_a_second_ruling_does_not_undo_the_accept_for_a_review_made_before_it_3983(self):
        """#3983: if the review's record write was lost, a later ruling must not make F1 open."""
        for second in ("REJECT", "ACCEPT"):
            with self.subTest(second=second):
                self.db.unlink(missing_ok=True)
                Supervisor(self.db)
                self.st.breach.unlink(missing_ok=True)
                self.raised((OLD, f"F1 {CLAIM}"))
                review = self.review(f"F2 {self.CLAIM2}\nNot verified: nothing", recorded=False,
                                     ago=100)
                ruled(self.db, fg.REPO, second, launched=60, landed=30)
                _, enqueue, breach, _ = self.fixer_gate({**review, "state": "changes_requested"},
                                                        [review], real_breach=True)
                enqueue.assert_not_called()
                breach.assert_not_called()
                self.assertEqual(ruling_rescue.owed(self.loop, self.st, 7, fg.HEAD, review)[0],
                                 "unchecked")
                self.assertIsNotNone(ruling_rescue.settled(self.loop, 7, review))

    def test_a_review_without_submitted_at_does_not_count_as_later_than_a_ruling_3983(self):
        self.raised((OLD, f"F1 {CLAIM}"))
        review = {**self.review(f"F2 {self.CLAIM2}\nNot verified: nothing", recorded=False),
                  "submitted_at": None}
        self.assertIsNone(ruling_rescue.owed(self.loop, self.st, 7, fg.HEAD, review))

    def test_a_rulings_brief_leaves_out_what_an_earlier_one_accepted(self):
        self.raised((OLD, f"F1 {CLAIM}"))
        review = self.review(f"F2 {self.CLAIM2}\nNot verified: nothing", recorded=False)
        row = {"pr": 7, "repo": fg.REPO, "head": fg.HEAD}
        text = turn_prompts._ruled_on_sections(self.loop, row, {}, None, [review])
        self.assertIn("> F2 [unchecked]", text)
        self.assertNotIn("F1", text)

    def test_it_does_not_send_the_next_head_back_to_the_fixer_3975(self):
        self.raised((OLD, f"F1 {CLAIM}\nF2 {DEFECT}"))
        with mock.patch.object(bounce.finding_status, "not_fixed", return_value=["F1"]):
            self.assertEqual(bounce.reason(self.loop, 7, self.db, 1), "")
            self.assertNotIn("**F1**", bounce.section(self.st, fg.REPO, 7, "why", self.db))
            ruled(self.db, fg.REPO, "REJECT", launched=100, landed=50)
            self.assertIn("F1", bounce.reason(self.loop, 7, self.db, 1))
            self.assertIn("**F1**", bounce.section(self.st, fg.REPO, 7, "why", self.db))


class Shown(Base):
    comments = ()

    def prompt(self):
        with mock.patch("diaktoros.gh.issue_comments_read", return_value=(self.comments, "")):
            return turn_prompts.answered_findings_section(self.loop, {"pr": 7, "repo": REPO})

    def test_the_prompt_lists_it_with_its_text(self):
        """The review that raised it was dismissed on the ruling: nothing else shows it."""
        self.raised(CLAIM)
        self.assertEqual(self.prompt(), "")
        self.ruled()
        text = self.prompt()
        self.assertIn("## Findings the adjudicator accepted", text)
        self.assertIn(f"> F1 (accepted at bbbbbbb): {CLAIM}", text)
        self.assertTrue(self.post(CLEAN)["ok"])
        self.assertEqual(self.prompt(), text, "in every later round too")

    def test_the_open_findings_section_leaves_out_what_a_ruling_accepted(self):
        """#3979: settled first, so F1 is in exactly one section: open before, accepted after."""
        self.raised(CLAIM)
        row = {"pr": 7, "repo": REPO}
        self.assertIn(CLAIM, turn_prompts.open_findings_section(self.loop, row, []))
        self.assertNotIn(CLAIM, self.prompt())
        self.ruled()
        self.assertEqual(turn_prompts.open_findings_section(self.loop, row, []), "")
        self.assertIn(CLAIM, self.prompt())

    def test_an_answered_finding_is_shown_with_its_text(self):
        self.raised(DEFECT)
        self.comments = [{"user": {"login": "boss"}, "body": "The page is empty by design.",
                          "created_at": util.iso_at(time.time())}]
        self.loop["triage"] = {"maintainers": ["boss"]}
        text = self.prompt()
        self.assertIn(f'### F1\nYour finding: "{DEFECT}"\n> maintainer boss on the PR', text)

    def test_the_report_and_history_count_it_as_overruled(self):
        self.raised(CLAIM)
        self.ruled()
        self.assertTrue(self.post(CLEAN)["ok"])
        tracked = {"7": self.st.findings_get(7)}
        counts = stats.finding_outcomes(self.db, REPO, 0, time.time() + 1, tracked)
        self.assertEqual((counts["raised"], counts["overruled"], counts["open"]), (1, 1, 0))
        ruling = {"pr": 7, "head": OLD, "verdict": "ACCEPT", "turn_key": "breach:1",
                  "created": time.time() - 200}
        life = history._findings(tracked["7"]["findings"], 7, [{"round": 1, "head": OLD}], [],
                                 [ruling], [])
        self.assertEqual((life[0]["outcome"], life[0]["ruling"]), ("overruled", "ACCEPT (breach:1)"))


if __name__ == "__main__":
    unittest.main()
