"""A pull request that comes onto the loop's base before a sweep saw it elsewhere is reviewed (#3630).

``opened`` against another branch is declined, and rightly. When its base is then changed to the
loop's (the author picked the wrong one, or its parent branch merged), GitHub sends ``edited``
with ``changes.base``: the last event it will send. If the watchdog happened to sweep in between,
the gate started one fresh review; if not, nothing ever did. The event names the base the PR left,
so both now start the same retarget: old reviews set aside, one review, retried by the sweep.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import json
import os
import pathlib
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import run_tests as t  # noqa: E402
import test_fresh_review_after_retarget as retarget  # noqa: E402
from diaktoros import bounce, config, gh, merge_check, state as state_mod, transition  # noqa: E402
from diaktoros.gate import failures as gate_failures  # noqa: E402

C, PUSHED = retarget.C, "d" * 40
FROM_PARENT = {"base": {"ref": {"from": "parent"}, "sha": {"from": retarget.B}}}


class UnobservedBaseChange(unittest.TestCase):
    def setUp(self):
        self.fix = retarget.FreshReviewTest()       # its real gate, sweep and ledger; not its tests
        self.addCleanup(self.fix.doCleanups)
        self.fix.setUp()
        self.fix.child["base"].update(ref="main", sha=retarget.A)      # moved; no sweep ever ran

    def edited(self, changes=FROM_PARENT, head=C) -> str:
        child = {**self.fix.child, "head": {**self.fix.child["head"], "sha": head}}
        said, _ = self.fix.run_gate(retarget.reviewer, {
            "action": "edited", "number": 184, "repository": {"full_name": retarget.REPO},
            "pull_request": child, "changes": changes})
        return said

    def hold(self, head=C):
        return transition.hold(self.fix.st, 184, head)

    def test_a_base_corrected_before_any_sweep_starts_one_fresh_review(self):
        for name, args in (("a title", {"changes": {"title": {"from": "old"}}}),
                           ("a redelivery from before a push", {"head": PUSHED})):
            self.edited(**args)
            self.assertEqual((self.fix.enqueued, self.hold()), ([], None), name)
        self.assertIn("fresh review enqueued", self.edited())
        self.edited()                                                   # a redelivery
        self.fix.sweep([self.fix.child])
        key = transition.turn_key(self.hold())
        self.assertTrue(key.startswith("retarget:parent:"), key)
        self.assertEqual(self.fix.enqueued, [("reviewer", 184, C, key)])

    def test_no_review_from_before_the_move_counts_after_it(self):
        # 17-19 were given before the PR came (back) onto main. 19, an approval, has the host's own
        # receipt for a review on main: the PR was reviewed there, moved away and returned.
        self.fix.receipt(19, "APPROVED")
        self.edited()

        def counted():
            return [r["id"] for r in transition.effective_reviews(
                self.fix.loop, self.fix.st, 184, C, self.fix.reviews)]
        self.assertEqual((counted(), len(self.fix.enqueued)), ([], 1))
        self.fix.reviews.append(retarget.review(30, "APPROVED", minute=9))       # the fresh one
        self.fix.receipt(30, "APPROVED")
        self.edited()                                                   # a late redelivery
        self.assertEqual((counted(), len(self.fix.enqueued)), ([30], 1))

    def test_a_check_that_passed_before_the_move_is_taken_back(self):
        # Its success is on GitHub until something writes over it, and the sweep that would may be
        # long in coming. The gate does, whether or not it can then read the PR.
        self.fix.loop["merge_check"] = "on"
        st, posted = self.fix.st, []

        def api(_loop, path, method="GET", body=None, login=None):
            posted.append((path.rpartition("/")[2], body["state"]))
            return {"context": merge_check.NAME}

        def passed():
            st.kv_set(st.dir / merge_check.FILE, {"184": {
                "head": C, "state": "success", "run_id": 5}})
        with mock.patch.object(gh, "api", api):
            passed()
            self.edited({"title": {"from": "old"}})
            self.assertEqual(posted, [], "a title says nothing of the base")
            with mock.patch.object(self.fix, "live", return_value=None):
                self.edited()
            self.assertEqual((posted, self.hold()), ([(C, "pending")], None))
            self.assertIn("fresh review enqueued", self.edited())       # run again, before a sweep
            self.assertEqual(merge_check.posted_state(st, 184, C), "pending")
            passed()                                                    # reviewed since
            self.edited()                                               # a late redelivery
            self.assertEqual(posted, [(C, "pending")])

    def test_ledger_reads_that_fail_do_not_lose_the_event(self):
        with mock.patch.object(bounce, "open_at", return_value=None), \
                mock.patch.object(transition, "read_receipts", side_effect=OSError("ledger locked")):
            self.assertIn("fresh review enqueued", self.edited())

    def test_a_review_that_could_not_be_queued_is_queued_by_the_next_sweep(self):
        self.fix.enqueue_error = OSError("the run ledger is locked")
        self.assertIn("fresh review retry", self.edited())
        self.fix.enqueue_error = None
        self.fix.sweep([self.fix.child])
        self.assertEqual(self.hold()["fresh_review"]["state"], "enqueued")
        self.assertEqual(len(self.fix.ledger_rows()), 1)

    def test_a_draft_is_reviewed_once_it_is_ready(self):
        self.fix.child["draft"] = True
        self.edited()
        self.assertEqual(self.fix.enqueued, [])
        self.fix.child["draft"] = False
        self.fix.sweep([self.fix.child])
        self.assertEqual(len(self.fix.enqueued), 1)


class MovedDuringARefresh(unittest.TestCase):
    """#3822: a refresh that read the PR before it moved never leaves its success posted."""

    def setUp(self):
        self.fresh()
        for patch in (mock.patch.object(gh, "api", self.api),
                      mock.patch.object(merge_check, "_blocked_counts", return_value={}),
                      mock.patch.object(merge_check.ready, "collect_kinds", self.collect)):
            patch.start()
            self.addCleanup(patch.stop)

    def fresh(self):
        self.pr = UnobservedBaseChange()            # its gate and state; not its tests
        self.addCleanup(self.pr.doCleanups)
        self.pr.setUp()
        self.fix, self.edited = self.pr.fix, self.pr.edited
        self.fix.loop["merge_check"] = "on"
        self.posted, self.when_posting, self.when_reading = [], None, None
        self.reviewed_since = False

    def api(self, _loop, _path, method="GET", body=None, login=None):
        hook, self.when_posting = self.when_posting, None
        if hook:
            hook()
        self.posted.append(body["state"])
        return {"context": merge_check.NAME}

    def collect(self, *_args):
        """What the refresh reads: a PR that nothing holds, as it was when the read began. One
        read after the move waits for its fresh review."""
        held = self.pr.hold() and not self.reviewed_since
        hook, self.when_reading = self.when_reading, None
        if hook:
            hook()
        return [self.fix.child], {184: [(merge_check.PENDING, "a fresh review")] if held else []}, ""

    def refresh(self):
        merge_check.refresh(self.fix.loop, self.fix.st)

    def unread(self):
        with mock.patch.object(self.fix, "live", return_value=None):
            self.edited()

    def test_the_old_success_goes_with_no_later_sweep(self):
        for read in (True, False):
            for when in ("when_posting", "when_reading"):
                with self.subTest(read=read, when=when):
                    self.fresh()
                    setattr(self, when, self.edited if read else self.unread)
                    self.refresh()
                    self.assertEqual(self.posted[-1], "pending", self.posted)
                    self.assertEqual(merge_check.posted_state(self.fix.st, 184, C), "pending")

    def test_so_it_does_wherever_in_the_refresh_the_event_comes(self):
        # Before each step that reads or writes the loop's state, one refresh for each; not the
        # first, whose refresh reads the PR as the event left it.
        def at(step, event):
            """The refresh with ``event`` before its ``step``-th state access; how many it made."""
            self.fresh()
            st, seen = self.fix.st, []
            real = st.locked

            def locked():
                if not seen or seen[-1] is not None:
                    seen.append(len(seen))
                    if len(seen) == step:
                        seen.append(None)                   # the event's own do not count
                        getattr(self, event)()
                return real()
            with mock.patch.object(st, "locked", locked):
                self.refresh()
            return len(seen)
        for event in ("edited", "unread", "moved_and_closed"):
            steps = at(0, event)
            self.assertGreater(steps, 4)
            for step in range(2, steps + 1):
                at(step, event)
                self.assertNotEqual(merge_check.posted_state(self.fix.st, 184, C), "success",
                                    (event, step, self.posted))

    def test_so_does_one_the_refresh_had_nothing_to_write_over(self):
        # The refresh holds the PR and finds its success posted already: the event comes between.
        self.refresh()
        real, events = merge_check._digest, [self.edited]

        def digest(*args):
            if events:
                events.pop()()
            return real(*args)
        with mock.patch.object(merge_check, "_digest", digest):
            self.refresh()
        self.assertEqual(self.posted, ["success", "pending"])

    def test_so_does_one_while_a_refresh_that_posts_nothing_holds_the_pr(self):
        # Another refresh posted its success meanwhile, so this one leaves it (#4030); the move
        # comes while it still holds the PR, and the gate leaves the taking back to it.
        self.when_reading, real = self.refresh, merge_check._decides

        def decides(*args):
            answer = real(*args)
            if not answer:
                self.edited()
            return answer
        with mock.patch.object(merge_check, "_decides", decides):
            merge_check.refresh(self.fix.loop, self.fix.st, again=0)
        self.assertEqual(self.posted, ["success", "pending"])

    def test_so_does_one_while_another_prs_writer_holds_the_only_lock(self):
        # Off Linux, and on a filesystem without byte-range locks, every PR has the same one.
        other = {**self.fix.child, "number": 185, "head": {"ref": "x", "sha": PUSHED}}
        with mock.patch.object(merge_check, "_OFD", False):
            self.refresh()
            self.when_posting = self.edited
            with mock.patch.object(merge_check.ready, "collect_kinds", return_value=(
                    [self.fix.child, other], {184: [], 185: []}, "")):
                merge_check.refresh(self.fix.loop, self.fix.st, only={185})
        self.assertEqual(self.posted, ["success", "success", "pending"])
        self.assertEqual([merge_check.posted_state(self.fix.st, *pr) for pr in ((184, C), (185, PUSHED))],
                         ["pending", "success"])

    def test_no_other_prs_moves_push_one_out(self):
        def many():
            self.unread()
            for number in range(1000, 1300):
                merge_check.base_moved(self.fix.loop, self.fix.st, number, PUSHED, "parent")
        self.when_reading = many
        self.refresh()
        self.assertEqual(set(self.posted), {"pending"})

    def listed_as_closed(self):
        """A refresh whose complete listing no longer shows the PR."""
        other = {**self.fix.child, "number": 185, "head": {"ref": "x", "sha": PUSHED}}
        with mock.patch.object(merge_check.ready, "collect_kinds",
                               return_value=([other], {185: []}, "")):
            self.refresh()

    def moved_and_closed(self):
        self.edited()
        self.listed_as_closed()

    def test_nor_does_the_pr_closing_and_reopening_meanwhile(self):
        # The refresh read the PR before it moved, and writes after it was closed and reopened.
        for posted in (False, True):
            with self.subTest(posted=posted):
                self.fresh()
                if posted:
                    self.refresh()
                self.when_reading = self.moved_and_closed
                self.refresh()
                self.assertEqual(merge_check.posted_state(self.fix.st, 184, C), "pending")

    def test_a_success_no_longer_on_record_is_taken_back_too(self):
        # Listed as closed just before it was reopened and moved: its success is still on GitHub.
        self.refresh()
        self.listed_as_closed()
        self.assertIsNone(merge_check.posted_state(self.fix.st, 184, C))
        self.edited()
        self.assertEqual(self.posted, ["success", "success", "pending"])

    def test_another_edit_does_not_settle_a_move_whose_own_read_failed(self):
        self.refresh()
        self.unread()
        self.edited({"title": {"from": "old"}})
        self.refresh()
        self.assertEqual((self.posted, self.pr.hold()), (["success", "pending"], None))
        self.assertIn("fresh review enqueued", self.edited())           # its own event, run again

    def test_a_pr_moved_while_closed_is_held_for_its_review_when_reopened(self):
        self.fix.child["state"] = "closed"
        self.edited()
        self.assertEqual(self.fix.enqueued, [])
        self.fix.child["state"] = "open"
        self.fix.sweep([self.fix.child])
        self.assertEqual(len(self.fix.enqueued), 1)

    def test_no_success_until_the_event_is_settled_and_then_again(self):
        self.unread()
        self.refresh()                              # reads that began after the event
        self.assertEqual(self.posted, ["pending"])
        self.edited()                               # run again, and read this time
        self.reviewed_since = True
        self.refresh()                              # the fresh review approved since
        self.assertEqual(self.posted, ["pending", "success"])


class GitHubDownAtTheEvent(unittest.TestCase):
    """The gate as the gateway runs it, a process of its own, whose reads of GitHub all fail."""

    @classmethod
    def setUpClass(cls):
        cls._env = dict(os.environ)
        t.HOST = t.start_sink()
        os.environ.update(t.env())

    @classmethod
    def tearDownClass(cls):
        os.environ.clear()
        os.environ.update(cls._env)

    def test_the_event_is_kept_holds_the_pr_and_is_run_again_by_the_sweep(self):
        t.reset(prs={"7": {**t.pr(7), "reviews": [t.review(t.REVIEWER, state="APPROVED")]}})
        down = t.TMP / "github_down.py"
        down.write_text(f"#!{sys.executable}\nimport sys\nsys.stderr.write('HTTP 502')\nsys.exit(1)\n")
        down.chmod(0o755)
        event = {**t.pr_payload(7, action="edited"), "changes": FROM_PARENT}
        t.run("gate_reviewer.py", event, extra_env={"DIAKTOROS_GH_STUB": str(down)})
        loop = config.load_id("widgets")
        st = state_mod.state_for(loop)
        self.assertIsNone(transition.hold(st, 7, t.HEAD_A))
        self.assertEqual([e["gate"] for e in gate_failures.open_for(loop, 7)], ["gate_reviewer"],
                         "no merge check passes on the old approval meanwhile")
        kept = gate_failures.Ledger(t.STATE_DIR)
        self.assertEqual([json.loads(kept.payload(key)) for key in kept.entries()], [event])

        gate_failures.sweep(kept, "[widgets]", t.ROOT / "scripts", cooldown_s=3600)
        entry = transition.hold(st, 7, t.HEAD_A)
        self.assertEqual((entry or {}).get("from_base"), "parent")
        self.assertEqual(transition.effective_reviews(loop, st, 7, t.HEAD_A, [t.review(t.REVIEWER)]), [])
        self.assertEqual(gate_failures.open_for(loop, 7), [])


if __name__ == "__main__":
    unittest.main()
