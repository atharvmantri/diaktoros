"""A refused request the fixer can correct does not lose its finished work (#3939).

The sandbox client's ``main`` refuses what the broker would, before anything is sent; the live
``RunBroker`` takes a corrected ``open_pr`` after a refused one in the same turn; and every fixer
prompt tells the two kinds of refusal apart.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import contextlib
import io
import json
from pathlib import Path
import sys
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from diaktoros import (  # noqa: E402
    broker_client, fixer_answers, fix_hold, prompts, repro_proof, run_supervisor, trusted_turn,
)
from diaktoros.broker import ipc as broker_ipc, issue_prs  # noqa: E402
from diaktoros.state import fix_asks  # noqa: E402
import test_issue_fix as tif  # noqa: E402

IDS = [f"tests.test_x.Case.test_{n}" for n in range(repro_proof.IDS_MAX + 1)]
UNSPENT = "nothing was written, resubmit"


class OpenPr(tif.BrokerWrite):
    """``broker_client.main`` in front of a live broker, over its socket."""

    # The inherited cases run in test_issue_fix; only the fixture is wanted here.
    def setUp(self):
        super().setUp()
        self.work = self.root / "work"
        self.work.mkdir()
        (self.work / "README.md").write_text("fixed\n")
        self.turn = self.root / "turn.json"
        self.turn.write_text(json.dumps({"head": tif.BASE}))
        self.body = self.root / "pr.md"

    def client(self, *extra, ids=(), title="Fix the README typo", body="Fixed; checked it."):
        """``open_pr`` through ``main``: ``(exit code, stdout, stderr)``."""
        self.body.write_text(body)
        argv = ["broker_client", "open_pr", "--files", "README.md", "--message", "Fix the typo",
                "--title", title, "--body-file", str(self.body), *extra]
        if ids:
            argv += ["--repro", *ids]
        out, err, code = io.StringIO(), io.StringIO(), 0
        with mock.patch.object(sys, "argv", argv), \
                mock.patch.object(broker_client, "WORK", str(self.work)), \
                mock.patch.object(broker_client, "TURN_FILE", str(self.turn)), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                broker_client.main()
            except SystemExit as exc:
                code = exc.code
        return code, out.getvalue(), err.getvalue()

    @contextlib.contextmanager
    def serving(self):
        with self.server as server:
            thread = broker_ipc.serve_in_thread(server)
            try:
                with mock.patch.object(broker_client, "SOCKET", str(server.socket_path)):
                    yield server
            finally:
                server.close()
                thread.join(2)

    def test_the_client_refuses_what_the_broker_would_before_sending(self):
        cases = {"nine ids": ({"ids": IDS}, "at most 8 distinct"),
                 "duplicate ids": ({"ids": [IDS[0], IDS[0]]}, "distinct"),
                 "malformed id": ({"ids": ["tests/test_x.py"]}, "unittest ids"),
                 "long title": ({"title": "x" * (issue_prs.ISSUE_PR_TITLE_MAX + 1)}, "PR title"),
                 "two-line title": ({"title": "two\nlines"}, "PR title"),
                 "large description": ({"body": "x" * (fixer_answers.ANSWERS_MAX + 1)},
                                       "description"),
                 # Bytes, not characters: this one is within the limit by characters only.
                 "wide description": ({"body": "é" * (fixer_answers.ANSWERS_MAX // 2 + 1)},
                                      "description"),
                 "blank description": ({"body": " \n"}, "description")}
        for name, (request, said) in cases.items():
            for extra in ((), ("--dry-run",)):
                with self.subTest(name, extra=extra), \
                        mock.patch.object(broker_client, "call",
                                          return_value={"ok": True}) as call:
                    code, _, err = self.client(*extra, **request)
                    self.assertEqual(code, 2)
                    call.assert_not_called()
                    self.assertIn("refused before sending (your write is unspent)", err)
                    self.assertIn(said, err)

    def test_a_request_at_every_limit_passes_the_dry_run_and_is_sent(self):
        request = {"ids": IDS[:-1], "title": "x" * issue_prs.ISSUE_PR_TITLE_MAX,
                   "body": "x" * fixer_answers.ANSWERS_MAX}
        with mock.patch.object(broker_client, "call", return_value={"ok": True}) as call:
            code, out, err = self.client("--dry-run", **request)
            self.assertEqual((code, json.loads(out)["repro"]), (0, IDS[:-1]), err)
            call.assert_not_called()
            self.assertEqual(self.client(**request)[0], 0)
            call.assert_called_once()

    def test_the_live_broker_takes_a_corrected_request_after_a_refused_one(self):
        with self.serving() as server:
            # Past the client's own check, as a client without it sent it.
            refused = broker_client.call("open_pr", manifest=self.manifest(), verdict="Fix",
                                         body="Fixed.", repro=IDS,
                                         socket_path=str(server.socket_path))
            self.assertFalse(refused["ok"])
            self.assertTrue(refused["error"].endswith(UNSPENT), refused)
            self.assertEqual((self.pushed, self.posts()), ([], []))
            code, out, err = self.client(ids=IDS[:-1])
            self.assertEqual((code, json.loads(out)["ok"]), (0, True), err)
        self.assertEqual(len(self.pushed), 1)
        self.assertEqual(self.sup.issue_fix_result(self.run_id)["state"], "requested")

    def test_the_broker_still_refuses_a_bad_title_or_description_unspent(self):
        for change in ({"title": "x" * (issue_prs.ISSUE_PR_TITLE_MAX + 1)},
                       {"title": "two\nlines"}, {"title": 7},
                       {"body": "x" * (fixer_answers.ANSWERS_MAX + 1)}, {"body": None}):
            with self.subTest(change=str(change)[:40]), \
                    self.assertRaises(broker_ipc.ProtocolError) as refused:
                self.server._dispatch(self.open_pr(**change))
            self.assertTrue(str(refused.exception).endswith(UNSPENT))
            self.assertFalse(self.server._used)

    def test_closing_keyword_refusal_tells_the_agent_to_resubmit(self):
        with self.assertRaises(broker_ipc.ProtocolError) as refused:
            self.server._dispatch(self.open_pr(body="Fixed. Closes #99."))
        said = str(refused.exception)
        self.assertIn("closes #99", said)
        self.assertTrue(said.endswith(UNSPENT), said)
        self.assertFalse(self.server._used)
        self.assertEqual((self.pushed, self.posts()), ([], []))
        self.assertEqual(self.server._dispatch(self.open_pr(body="Fixed.")), {"accepted": True})

    def test_plan_first_refusal_points_to_ask_plan_not_resubmit(self):
        with mock.patch.object(fix_hold, "plan_required", return_value=True), \
                self.assertRaises(broker_ipc.ProtocolError) as refused:
            self.server._dispatch(self.open_pr())
        said = str(refused.exception)
        self.assertIn("this issue needs a plan first", said)
        self.assertIn("issue_comment --ask plan", said)
        self.assertFalse(said.endswith(UNSPENT), said)
        self.assertTrue(said.endswith("nothing was written, your one write is unspent"), said)
        self.assertFalse(self.server._used)

    def ask(self, kind="plan"):
        return json.dumps({"operation": "issue_comment", "body": "Plan.", "kind": kind}).encode()

    def refusal_of(self, request):
        with self.assertRaises(broker_ipc.ProtocolError) as refused:
            self.server._dispatch(request)
        self.assertFalse(self.server._used)
        return str(refused.exception)

    def test_asks_used_up_tells_the_agent_to_resubmit_a_plain_comment(self):
        with mock.patch.object(fix_hold, "ASK_MAX", 0):
            said = self.refusal_of(self.ask())
        self.assertIn("used its 0 questions/plans: fix it if it needs no plan first, or say "
                      "with a plain issue_comment that it cannot be fixed", said)
        self.assertTrue(said.endswith(UNSPENT), said)

    def test_a_batch_member_that_needs_a_plan_stays_final(self):
        with mock.patch.object(fix_hold, "plan_required", side_effect=[False, True]), \
                mock.patch("diaktoros.run_supervisor.issue_inputs.issue_fix_issue", return_value={}), \
                mock.patch.object(self.server, "_batch", return_value=(13,)):
            said = self.refusal_of(self.open_pr())
        self.assertIn("batch member #13 needs a plan first", said)
        self.assertFalse(said.endswith(UNSPENT), said)

    def test_an_ask_already_open_stays_final(self):
        with mock.patch.object(fix_asks.FixAsks, "fix_ask_open", return_value={12}):
            said = self.refusal_of(self.ask())
        self.assertIn("already has an open question or plan", said)
        self.assertTrue(said.endswith("nothing was written, your one write is unspent"), said)

    def test_failed_read_is_not_marked_for_resubmit_or_plan(self):
        with mock.patch("diaktoros.run_supervisor.issue_inputs.issue_fix_issue",
                        side_effect=run_supervisor.RetryableError("HTTP 403: API rate limit")), \
                self.assertRaises(broker_ipc.ProtocolError) as refused:
            self.server._dispatch(self.open_pr())
        said = str(refused.exception)
        self.assertFalse(said.endswith(UNSPENT), said)
        self.assertNotIn("this issue needs a plan first", said)
        self.assertTrue(said.endswith("nothing was written, your one write is unspent"), said)
        self.assertFalse(self.server._used)
        self.assertIn("rate limit", self.server.retry_reason)


# Drop the inherited cases: they are test_issue_fix's.
for _name in [n for n in dir(tif.BrokerWrite) if n.startswith("test_")]:
    setattr(OpenPr, _name, None)


class Instructions(unittest.TestCase):
    def test_every_fixer_prompt_tells_a_fixable_refusal_from_a_final_one(self):
        for role in ("fixer", "issue_fixer", "ci_fix", "bounce", "conflict"):
            text = " ".join(prompts.ISOLATED[role].split())
            with self.subTest(role):
                self.assertIn(f'When it ends "{UNSPENT}", or the client says it refused before '
                              "sending, the write is unspent: correct what the reply names and "
                              "send the request again", text)
                self.assertIn('When it says "this issue needs a plan first", do not send the '
                              "same request again: follow the reply and post the plan with "
                              "`issue_comment --ask plan`.", text)
                self.assertNotIn('"your one write is unspent"', text)
                self.assertIn("Every other refusal is final: do not retry it", text)
                self.assertIn("**uncertain** or **unknown** means the write may have been "
                              "published: do not retry it", text)
                self.assertEqual(text.count("refusal is final"), 1)      # no older rule beside it

    def test_the_repro_limit_is_stated_wherever_repro_is_explained(self):
        limit = f"at most {repro_proof.IDS_MAX}, each named once"
        for name, text in (("prompt", prompts.ISOLATED["issue_fixer"]),
                           ("instructions", trusted_turn.tool_instructions("issue_fixer")),
                           ("help", broker_client._parser().format_help())):
            with self.subTest(name):
                self.assertIn(limit, " ".join(text.split()))


if __name__ == "__main__":
    unittest.main()
