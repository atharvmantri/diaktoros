"""#3569: every ``run_supervisor`` command printed for the operator runs as printed.

They said ``python -m diaktoros.run_supervisor reconcile DB <run>``: the module is not importable
outside the plugin's folder, and ``DB`` is no ledger. Each test here takes the text from the entry
point that prints it (``notify``, ``status``, ``explain``, ``retry``, ``unstick``, ``selftest``) and
pastes its commands into a shell in another directory, with none of ``SETTINGS`` set.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import ast
import contextlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_desktop_retry as tdr  # noqa: E402
import test_fix_rescue as tfr  # noqa: E402
import test_fixer_gating as fg  # noqa: E402
from diaktoros import config, desktop_api, explain_ruling, gh, operator_commands  # noqa: E402
from diaktoros import pr_hold, retry_action, ruled_wording, seat_holds, selftest  # noqa: E402
from diaktoros import state, unstick  # noqa: E402
from diaktoros.cli import operations  # noqa: E402
from diaktoros.run_supervisor import claims  # noqa: E402
from diaktoros.state import ledger, restore_settle  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
QUOTED = re.compile(r"`([^`]*diaktoros\.run_supervisor[^`]*)`")
SETTINGS = ("PYTHONPATH", "HERMES_HOME", "DIAKTOROS_CONFIG_DIR", "REVIEW_LOOP_CONFIG_DIR")


class Paste:
    """Finds the printed commands and runs them as an operator would."""

    def commands(self, text: str, operation: str) -> list[str]:
        """The printed ``operation`` commands in ``text``, each once."""
        found = [c for c in dict.fromkeys(QUOTED.findall(text))
                 if f"diaktoros.run_supervisor {operation} " in c]
        self.assertTrue(found, text)
        return found

    def paste(self, command: str, **shell) -> str:
        """Run ``command`` in a shell outside the plugin that sets only ``shell`` of
        ``SETTINGS``, its REASON filled in; its stdout."""
        env = {**{k: v for k, v in os.environ.items() if k not in SETTINGS}, **shell}
        done = subprocess.run(["sh", "-c", command.replace("REASON", "checked")], cwd="/", env=env,
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, f"{command}\n{done.stderr[-800:]}")
        return done.stdout.strip()

    def settles(self, text: str, run: str, **shell) -> None:
        """The one ``reconcile`` command in ``text`` names ``run`` and settles it."""
        (command,) = self.commands(text, "reconcile")
        self.assertEqual(self.paste(command, **shell), "reconciled")
        self.assertEqual(tfr.rfh.read_row(self.db, run)["state"], "failed")

    def printed(self, call, *args) -> str:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            call(*args)
        return out.getvalue()


class Printed(Paste, tdr.Fixture):
    def uncertain(self) -> str:
        return self.row("uncertain", error="worker lost", pid=None, launch_intent=1.0)["id"]


class Notices(Printed):
    def test_the_uncertain_notice_commands_run(self):
        run, sent = self.uncertain(), []
        self.assertEqual(self.sup.notify(sent.append), 1)
        (status,) = self.commands(sent[0], "status")
        self.assertEqual([row["id"] for row in json.loads(self.paste(status))], [run])
        self.settles(sent[0], run)

    def test_the_failed_notice_retry_command_runs(self):
        run, sent = self.row("failed", error="x")["id"], []
        self.assertEqual(self.sup.notify(sent.append), 1)
        (retry,) = self.commands(sent[0], "retry")
        self.assertIn("rearmed", self.paste(retry))
        self.assertEqual(self.state_of(run)["state"], "pending")

    def test_the_stall_notice_command_runs(self):
        run, sent = self.uncertain(), []
        self.sup.notify(sent.append)
        with ledger.connect(self.db) as con:
            ago = time.time() - 4 * 86400
            con.execute("UPDATE runs SET updated=?", (ago,))
            con.execute("UPDATE operator_notices SET delivered=?", (ago,))
        self.assertEqual(self.sup.notify(sent.append), 1)
        self.assertIn("still uncertain after 4d", sent[1])
        self.settles(sent[1], run)

    def test_the_truncated_ruling_notice_command_prints_that_ruling(self):
        run = self.row("done", seat="adjudicator")["id"]
        self.ruling(run)
        with ledger.connect(self.db) as con:
            con.execute("UPDATE rulings SET body=?", ("long " * 400,))
        text = self.sup._ruling_message(self.sup.rulings(run_id=run)[0])
        (command,) = self.commands(text, "rulings")
        (ruling,) = json.loads(self.paste(command))
        self.assertEqual(ruling["body"], "long " * 400)


class Reports(Printed):
    def test_status_and_explain_commands_run(self):
        run = self.uncertain()
        listed = self.printed(operations._print_ledger_runs, self.loop, None, "  ", 10)
        report = {"blockers": [], "head": tdr.HEAD, "next": {"action": "wait"}}
        held = self.printed(operations._print_held, self.loop, 356, report)
        self.assertEqual(self.commands(held, "reconcile"), self.commands(listed, "reconcile"))
        self.settles(held, run)

    def test_the_retry_refusal_command_is_whole_and_runs(self):
        run = self.uncertain()
        args = types.SimpleNamespace(loop="widgets", pr=356, seat="reviewer")
        self.settles(self.printed(operations.cmd_retry, args), run)

    def test_explains_unposted_ruling_command_runs(self):
        self.ruling(self.row("done", seat="adjudicator")["id"])
        case = types.SimpleNamespace(loop=self.loop, number=356, head=tdr.HEAD, marker=None)
        with mock.patch.object(explain_ruling, "record", return_value={"comment": "none"}):
            text = explain_ruling.comment_words(case)
        (command,) = self.commands(text, "rulings")
        self.assertEqual(len(json.loads(self.paste(command))), 1)

    def test_selftests_status_command_runs(self):
        self.uncertain()
        out = io.StringIO()
        selftest._ledger_attention(selftest.Report(out=out), "supervisor", self.loop, self.db,
                                   self.sup.attention(tdr.REPO), 1)
        (command,) = self.commands(out.getvalue(), "status")
        self.assertEqual(len(json.loads(self.paste(command))), 1)

    def test_the_desktop_page_names_no_host_path(self):
        self.uncertain()
        pages = [json.dumps(desktop_api.pr_view("widgets", 356))]
        with self.assertRaises(desktop_api.Conflict) as refused:
            self.retry()
        pages.append(str(refused.exception))
        for page in pages:
            self.assertIn("the reconcile command `hermes dk status` prints", page)
            for path in (str(self.home), str(ROOT), sys.executable):
                self.assertNotIn(path, page)


class OtherLoopDirectory(Printed):
    """The loop files are where ``DIAKTOROS_CONFIG_DIR`` says, not under the Hermes home (review
    of #3941, F1): a run's seat claim is found only through them."""

    def setUp(self):
        super().setUp()
        self.loops = self.home / "my loops"
        (self.home / "review-loops.d").rename(self.loops)
        env = mock.patch.dict(os.environ, {"DIAKTOROS_CONFIG_DIR": str(self.loops)})
        env.start()
        self.addCleanup(env.stop)

    def claimed(self, st) -> list[str]:
        """The runs that hold a reviewer seat."""
        seats = json.loads(st.locks.read_text()).get("reviewer") or {}
        return [entry["run"] for entry in seats.values()]

    def assert_reconcile_frees_the_claim(self, **shell):
        """Settle an uncertain run by its notice, in a shell that sets ``shell``: the seat claim
        and in-flight mark its worker left go with it."""
        run, sent = self.uncertain(), []
        loop, row = config.load_id("widgets"), self.state_of(run)
        self.assertIsNotNone(claims.claim_seat(loop, row, 60))
        st, mark = state.state_for(loop), claims.inflight_mark(row)
        self.assertEqual((self.claimed(st), st.inflight(mark)), ([run], True))
        self.sup.notify(sent.append)
        self.settles(sent[0], run, **shell)
        self.assertEqual((self.claimed(st), st.inflight(mark)), ([], False))

    def test_reconcile_frees_the_claim_in_a_shell_without_the_override(self):
        self.assert_reconcile_frees_the_claim()

    def test_reconcile_frees_the_claim_in_a_shell_with_another_override(self):
        self.assert_reconcile_frees_the_claim(DIAKTOROS_CONFIG_DIR=str(self.home / "other"))

    def test_reconcile_frees_the_claim_in_a_shell_with_the_old_name_set(self):
        self.assert_reconcile_frees_the_claim(REVIEW_LOOP_CONFIG_DIR=str(self.home / "other"))


def long_temp(case) -> None:
    """Make ``case``'s temp directories sit under a folder with a 200-character name."""
    temp = tempfile.TemporaryDirectory()
    case.addCleanup(temp.cleanup)
    deep = Path(temp.name) / ("d" * 200)
    deep.mkdir()
    for patch in (mock.patch.dict(os.environ, {"TMPDIR": str(deep)}),
                  mock.patch.object(tempfile, "tempdir", str(deep))):
        patch.start()
        case.addCleanup(patch.stop)


class LongRetry(Printed):
    """A refusal past ``retry_action.REASON_MAX`` is printed whole (review of #3941, F2)."""

    def setUp(self):
        long_temp(self)
        super().setUp()

    def test_retry_prints_a_long_command_whole(self):
        run = self.uncertain()
        args = types.SimpleNamespace(loop="widgets", pr=356, seat="reviewer")
        text = self.printed(operations.cmd_retry, args)
        self.assertGreater(len(text), retry_action.REASON_MAX + 200)
        self.settles(text, run)


class LongUnstick(Paste, tfr.Ledger):
    """The same for ``unstick``, which prints the refusal itself."""

    def setUp(self):
        long_temp(self)
        super().setUp()

    def test_unstick_prints_a_long_command_whole(self):
        # The only way it gets there: the run turns uncertain between its check and the re-arm.
        run = self.turn("failed", tfr.TIMEOUT, head=fg.HEAD)
        check = unstick._not_rearmable

        def then_uncertain(*args):
            why = check(*args)
            with ledger.connect(self.db) as con:
                con.execute("UPDATE runs SET state='uncertain', launch_intent=1.0 WHERE id=?",
                            (run,))
            return why
        with mock.patch.object(unstick, "_not_rearmable", side_effect=then_uncertain), \
                mock.patch.object(gh, "pr", return_value=fg.LIVE), \
                mock.patch.object(gh, "reviews", return_value=[fg.verdict()]), \
                mock.patch.object(pr_hold, "read", return_value=(None, "")):
            text = self.printed(operations.cmd_unstick,
                                types.SimpleNamespace(loop="one", pr=7, dry_run=False))
        self.assertGreater(len(text), retry_action.REASON_MAX + 200)
        self.settles(text, run)


class Command(Printed):
    def test_macos_commands_carry_the_native_acknowledgement(self):
        run = self.uncertain()
        mac = mock.Mock(platform="darwin", executable=sys.executable)
        sent = []
        with mock.patch.object(operator_commands, "sys", mac):
            self.sup.notify(sent.append)
        (command,) = self.commands(sent[0], "reconcile")
        self.assertTrue(command.endswith(" --acknowledge-native-descendants-stopped"), command)
        self.assertIn("also stop its native processes", sent[0])
        self.assertIn(run, command)


BUILDER = ROOT / "diaktoros" / "operator_commands.py"
BUILDERS = ("command", "reconcile", "public")
SOURCES = {path: path.read_text(encoding="utf-8")
           for path in sorted([*(ROOT / "diaktoros").rglob("*.py"), *(ROOT / "scripts").glob("*.py")])
           if path != BUILDER}


def constants(tree) -> dict[str, str]:
    """The names ``tree`` gives to a string that says ``run_supervisor``."""
    return {target.id: node.value.value for node in ast.walk(tree)
            if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant)
            and "run_supervisor" in str(node.value.value)
            for target in node.targets if isinstance(target, ast.Name)}


def assembled(node, names: dict[str, str]) -> str:
    """The text ``node`` builds, by ``+``, ``%``, an f-string, ``format`` or ``join``, with ``?``
    for each part known only when it runs."""
    def text(part):
        return assembled(part, names)

    if isinstance(node, ast.Constant):
        return str(node.value)
    if isinstance(node, ast.FormattedValue):
        return text(node.value)
    if isinstance(node, ast.Name):
        return names.get(node.id, "?")
    if isinstance(node, ast.Attribute):
        return names.get(node.attr, "?")
    if isinstance(node, ast.JoinedStr):
        return "".join(map(text, node.values))
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return text(node.left) + text(node.right)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mod):
        given = node.right.elts if isinstance(node.right, ast.Tuple) else [node.right]
        parts = iter([text(part) for part in given])
        return re.sub(r"%[sr]", lambda _: next(parts, "?"), text(node.left))
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
        if (node.func.attr == "join" and node.args
                and isinstance(node.args[0], (ast.List, ast.Tuple))):
            return " ".join(map(text, node.args[0].elts))
        if node.func.attr == "format":
            parts = iter([text(part) for part in node.args])
            named = {word.arg: text(word.value) for word in node.keywords}
            return re.sub(r"\{(\w*)[^}]*\}", lambda m: named.get(m[1]) or next(parts, "?"),
                          text(node.func.value))
    return "?"


def spelled_out(source: str, names: dict[str, str]) -> list[int]:
    """The lines of ``source`` that build a ``run_supervisor`` command's text, whole or from
    parts; ``names`` are the constants it may import. Docstrings are not printed."""
    tree = ast.parse(source)
    names = {**names, **constants(tree)}
    docs = {id(node.value) for node in ast.walk(tree)
            if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)}
    return sorted({node.lineno for node in ast.walk(tree)
                   if isinstance(node, ast.expr) and id(node) not in docs
                   and re.search(r"diaktoros\.run_supervisor\s+[\w?<{%]", assembled(node, names))})


def call_sites() -> set[tuple[str, str, str]]:
    """Each place in the source that asks for a command: file, function and operation."""
    found = set()

    def visit(node, path, function):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            function = node.name
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr in BUILDERS and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "operator_commands"):
            found.add((path, function, "reconcile" if node.func.attr == "reconcile"
                       else node.args[0].value))
        for child in ast.iter_child_nodes(node):
            visit(child, path, function)

    for path, source in SOURCES.items():
        visit(ast.parse(source), str(path.relative_to(ROOT)), "")
    return found


class EveryCommand(Printed):
    """What every place that prints a ``run_supervisor`` command really prints, collected and
    read (review of #3941, F3). A new place fails here until ``texts`` prints it too."""

    def noting(self, name: str):
        """A patch of builder ``name`` that also notes in ``self.used`` which place asked."""
        real = getattr(operator_commands, name)

        def build(*args):
            frame = sys._getframe(1)
            while frame.f_code.co_name.startswith("<"):           # a comprehension's own frame
                frame = frame.f_back
            path = Path(frame.f_code.co_filename).resolve()
            if path != BUILDER:
                self.used.add((str(path.relative_to(ROOT)), frame.f_code.co_name,
                               "reconcile" if name == "reconcile" else args[0]))
            return real(*args)
        return mock.patch.object(operator_commands, name, build)

    def notices(self, run: str, ruled: str) -> list[str]:
        """The uncertain, failed, still-uncertain and cut ruling notices."""
        out: list[str] = []
        self.sup.notify(out.append)
        with ledger.connect(self.db) as con:
            ago = time.time() - 4 * 86400
            con.execute("UPDATE runs SET updated=? WHERE id=?", (ago, run))
            con.execute("UPDATE operator_notices SET delivered=?", (ago,))
            con.execute("UPDATE rulings SET body=?", ("long " * 400,))
        self.sup.notify(out.append)
        return [*out, self.sup._ruling_message(self.sup.rulings(run_id=ruled)[0])]

    def texts(self) -> list[str]:
        """What each place prints, from real ledger rows."""
        run = self.uncertain()
        self.row("failed", error="x", pr=357)
        ruled = self.row("done", seat="adjudicator")["id"]
        self.ruling(ruled)
        out = self.notices(run, ruled)
        out.append(self.printed(operations._print_ledger_runs, self.loop, None, "", 1))
        out.append(self.printed(operations._print_ledger_runs, self.loop, None, "", 10))
        out.append(self.printed(operations.cmd_retry,
                                types.SimpleNamespace(loop="widgets", pr=356, seat="reviewer")))
        out.append(seat_holds.full_seat(self.loop, self.db, "reviewer"))
        case = types.SimpleNamespace(loop=self.loop, number=356, head=tdr.HEAD, marker=None)
        with mock.patch.object(explain_ruling, "record", return_value={"comment": "none"}):
            out.append(explain_ruling.comment_words(case))
        said = io.StringIO()
        selftest._ledger_attention(selftest.Report(out=said), "supervisor", self.loop, self.db,
                                   self.sup.attention(tdr.REPO), 1)
        out.append(said.getvalue())
        restore_settle.settled_lines([{"id": run, "repo": tdr.REPO, "pr": 356,
                                       "seat": "reviewer", "readback": False}], out)
        out.append(ruled_wording.cite(self.loop, 356, {"comment": "none", "run_id": ruled}))
        out.append(restore_settle.to_reconcile())
        return out

    def test_every_printed_command_names_the_real_ledger(self):
        self.used: set = set()
        with contextlib.ExitStack() as stack:
            for name in BUILDERS:
                stack.enter_context(self.noting(name))
            text = "\n".join(self.texts())
        self.assertEqual(self.used, call_sites(), "a place prints a command `texts` does not")
        found = re.findall(r"run_supervisor\s+([a-z]+)\s+([^\s`]+)", text)
        self.assertEqual(len(found), len(re.findall(r"-m\s+\S*run_supervisor\b", text)))
        self.assertEqual({operation for operation, _ in found},
                         {"status", "retry", "reconcile", "rulings"})
        # Only the text for GitHub (``ruled_wording.cite``) has a stand-in for the path.
        self.assertEqual([one for one in found if one[1] != str(self.db)], [("rulings", "<ledger>")])
        self.assertNotRegex(text, r"\b(DB|RUN_ID)\b")

    def test_no_other_code_spells_the_command_out(self):
        """No other file builds the text, whole or from parts, and each asks for it as
        ``operator_commands.<builder>``, which is what ``call_sites`` finds."""
        names = constants(ast.parse(BUILDER.read_text(encoding="utf-8")))
        self.assertEqual(names, {"MODULE": "diaktoros.run_supervisor"})
        self.assertEqual({str(path.relative_to(ROOT)): lines for path, source in SOURCES.items()
                          if (lines := spelled_out(source, names))}, {})
        renamed = re.compile(r"operator_commands import|import operator_commands as")
        self.assertEqual([str(path.relative_to(ROOT)) for path, source in SOURCES.items()
                          if renamed.search(source)], [])

    def test_the_scan_sees_a_command_assembled_from_parts(self):
        names = {"MODULE": "diaktoros.run_supervisor"}
        for source in ("print('python -m diaktoros.run_supervisor reconcile DB run')",
                       "print(f'python -m {MODULE} reconcile DB run')",
                       "print('python -m ' + MODULE + ' reconcile DB run')",
                       "print('python -m {} reconcile DB run'.format(MODULE))",
                       "print('python -m {m} reconcile DB run'.format(m=MODULE))",
                       "print('python -m %s reconcile DB run' % MODULE)",
                       "print(' '.join(['python', '-m', MODULE, 'reconcile', 'DB', 'run']))"):
            with self.subTest(source=source):
                self.assertEqual(spelled_out(source, names), [1])
        self.assertEqual(spelled_out("run([python, '-m', MODULE, operation])", names), [])


if __name__ == "__main__":
    unittest.main()
