"""#3543: a branch, tag or ref name never goes raw into a GitHub request path.

Git allows ``#``, ``%`` and ``?`` in a name. Raw in a URL, ``release#2`` is a request for
``release``. Each reader is run with such a base and the path it sent is checked; a scan of the
source then holds every path to the same rule, so a new reader cannot bring the fault back.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import ast
import contextlib
import sys
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from diaktoros import ci_event, config, doctor, fix_hold, fix_restart, gh  # noqa: E402
from diaktoros import issue_deps, main_check, merge_only, protection  # noqa: E402
from diaktoros.cli import update  # noqa: E402
from diaktoros.run_supervisor import pr_facts  # noqa: E402

SHA = "a" * 40
NAMES = ("release#2", "a%2Fb", "what?", "feature/x")
SENT = {"release#2": "release%232", "a%2Fb": "a%252Fb", "what?": "what%3F", "feature/x": "feature/x"}

# A value named like a ref that is not one, by file and expression, with what it is.
NOT_A_NAME = {
    ("diaktoros/release_notes.py", "base"): "a commit sha, compared with other shas",
    ("diaktoros/continue_run.py", "fix['branch']"):
        "quoted in message prose; the compare URL uses gh.ref_path",
    ("diaktoros/doctor/__init__.py", "base"): "the /repos/{UPSTREAM_REPO} path prefix, not a ref name",
}
REF_NAMES = {"base", "branch", "base_ref", "ref", "tag", "target"}
QUOTERS = {"quote", "ref_path"}


def loop(base: str) -> dict:
    return {"id": "l", "repo": "owner/one", "base": base, "read_token": "reader"}


class Sent(unittest.TestCase):
    def paths(self, call) -> list[str]:
        """Every path ``call`` asked GitHub for; each answer is a failure, which a reader may raise on."""
        seen: list[str] = []

        def note(_loop, path, *args, **kwargs):
            seen.append(path)

        def api(*args, **kwargs):
            note(*args, **kwargs)

        def request(*args, **kwargs):
            note(*args, **kwargs)
            return gh.Response(None, "HTTP 500", 500, {})

        def fetch(*args, **kwargs):
            note(*args, **kwargs)
            return None, "HTTP 500"
        with mock.patch.object(gh, "api", side_effect=api), \
             mock.patch.object(gh, "request", side_effect=request), \
             mock.patch.object(gh, "fetch", side_effect=fetch), \
             mock.patch.object(gh, "_read_pages", side_effect=fetch):
            with contextlib.suppress(Exception):    # the read failed, as told: only the path matters
                call()
        return seen

    def test_every_reader_sends_the_name_encoded(self):
        readers = {
            "fix_hold._base_tip": lambda cfg: fix_hold._base_tip(cfg),
            "issue_deps._in_base": lambda cfg: issue_deps._in_base(cfg, SHA),
            "merge_only._on_base": lambda cfg: merge_only._on_base(cfg, SHA),
            "merge_only._files": lambda cfg: merge_only._files(cfg, cfg["base"], SHA),
            "gh.branch_rules_read": lambda cfg: gh.branch_rules_read(cfg, cfg["base"]),
            "protection.read": lambda cfg: protection.read(cfg),
            "doctor.base_requires_up_to_date": lambda cfg: doctor.base_requires_up_to_date(cfg),
            "pr_facts.unlisted_changes":
                lambda cfg: pr_facts.unlisted_changes(cfg, cfg["repo"], cfg["base"], SHA, set()),
            "doctor.compare_plugin": lambda cfg: doctor.compare_plugin(cfg, SHA, cfg["base"]),
            "update._target_sha": lambda cfg: update._target_sha(cfg, cfg["base"]),
            "ci_event.act": lambda cfg: ci_event.act(cfg, mock.MagicMock(), SHA, []),
            "main_check.sweep": lambda cfg: main_check.sweep(cfg, mock.MagicMock()),
        }
        for name, reader in readers.items():
            for base in NAMES:
                with self.subTest(reader=name, base=base):
                    paths = self.paths(lambda reader=reader, base=base: reader(loop(base)))
                    self.assertTrue(paths, "the reader asked GitHub something")
                    self.assertTrue([path for path in paths if SENT[base] in path], paths)
                    for path in paths:
                        self.assertNotIn("#", path)
                        if base != "feature/x":
                            self.assertNotIn(base, path)

    def test_a_restarted_issue_fix_asks_for_its_branch_encoded(self):
        """The branch is made from ``config.ISSUE_FIX_BRANCH``; a pattern with a ``#`` in it is
        the case that would go wrong."""
        from diaktoros.run_supervisor import issue_inputs
        cfg = loop("main")
        with mock.patch.object(config, "ISSUE_FIX_BRANCH", "fix#{number}"), \
             mock.patch.object(issue_inputs, "issue_fix_issue"), \
             mock.patch.object(fix_restart, "_closed_head", return_value=SHA), \
             mock.patch.object(fix_restart, "_ledger", return_value=([1], [])), \
             mock.patch.object(fix_restart, "round_failed"):
            paths = self.paths(lambda: fix_restart.check(cfg, 7, 9))
        self.assertEqual(paths[-1], "/repos/owner/one/git/ref/heads/fix%237")

    def test_check_plugin_version_encodes_the_latest_release_tag(self):
        seen: list[str] = []

        def request(_loop, path, *args, **kwargs):
            seen.append(path)
            if path.endswith("/releases/latest"):
                return gh.Response({"tag_name": "v1#rc"}, "", 200, {})
            return gh.Response({"status": "ahead"}, "", 200, {})

        with mock.patch.object(doctor, "installed_commit", return_value=SHA), \
             mock.patch.object(doctor, "compare_plugin",
                               return_value=mock.Mock(ahead_by=0, error="")), \
             mock.patch.object(gh, "request", side_effect=request):
            doctor.check_plugin_version(loop("main"))
        compare = [p for p in seen if "/compare/" in p]
        self.assertEqual(len(compare), 1, seen)
        self.assertIn("v1%23rc", compare[0])
        self.assertNotIn("#", compare[0])

    def test_a_link_to_a_compare_names_the_base_encoded(self):
        from diaktoros import continue_run
        source = (ROOT / "diaktoros" / "continue_run.py").read_text(encoding="utf-8")
        self.assertIn("{gh.ref_path(loop['base'])}...{gh.ref_path(fix['branch'])}", source)
        self.assertTrue(callable(continue_run.gh.ref_path))

    def test_an_ordinary_name_is_sent_as_written(self):
        for name in ("main", "release-1.2", "feature/x_y", "v0.8.0"):
            self.assertEqual(gh.ref_path(name), name)


class Selected(unittest.TestCase):
    """Review of #3928, F3: the readers run against a repository that has the named branch and
    the one a raw path would reach (``release`` for ``release#2``, ``a/b`` for ``a%2Fb``), each
    with its own tip and its own required checks. The stand-in finds the branch in the path as a
    server does: the URL's fragment is not sent, and the path is percent-decoded."""
    PAIRS = (("release#2", "release"), ("a%2Fb", "a/b"))

    def setUp(self):
        self.asked: list[str] = []
        self.tips = {name: f"{index + 1:x}" * 40
                     for index, name in enumerate(n for pair in self.PAIRS for n in pair)}
        for patch in (mock.patch.dict("os.environ", {"DIAKTOROS_GH_STUB": ""}),
                      mock.patch.object(gh, "_request", side_effect=self.github)):
            patch.start()
            self.addCleanup(patch.stop)

    def github(self, _loop, path, *_rest):
        self.asked.append(path)
        sent = urllib.parse.unquote(urllib.parse.urlsplit("https://api.github.invalid" + path).path)
        for before, after, answer in (
                ("/git/ref/heads/", "", lambda b: {"ref": f"refs/heads/{b}",
                                                    "object": {"type": "commit", "sha": self.tips[b]}}),
                ("/rules/branches/", "", lambda b: [
                    {"type": "required_status_checks", "parameters": {
                        "required_status_checks": [{"context": f"ruleset of {b}"}]}}]),
                ("/branches/", "/protection/required_status_checks",
                 lambda b: {"contexts": [f"classic of {b}"]})):
            if before in sent and sent.endswith(after):
                branch = sent.split(before, 1)[1].removesuffix(after)
                if branch in self.tips:
                    return gh.Response(answer(branch), "", 200, {})
        return gh.Response(None, "HTTP 404", 404, {})

    def test_each_base_tip_reader_gets_the_named_branchs_tip(self):
        from diaktoros import observer, watch_conflicts
        readers = {"observer.base_tip": observer.base_tip,
                   "watch_conflicts.base_tip": watch_conflicts.base_tip,
                   "fix_hold._base_tip": fix_hold._base_tip}
        for name, other in self.PAIRS:
            for reader, read in readers.items():
                with self.subTest(reader=reader, base=name):
                    self.asked.clear()
                    self.assertEqual(read(loop(name)), self.tips[name],
                                     f"not {other}'s tip, and not unknown")
                    self.assertEqual(self.asked, [f"/repos/owner/one/git/ref/heads/{SENT[name]}"])

    def test_doctor_reads_both_kinds_of_protection_for_the_named_branch(self):
        """The ruleset read and the classic read are separate requests: each is checked, so one
        right path cannot stand in for the other."""
        for name, other in self.PAIRS:
            with self.subTest(base=name):
                self.asked.clear()
                cfg = {**loop(name), "required_checks": [f"ruleset of {name}", f"classic of {name}"]}
                self.assertIsNone(doctor.check_branch_protection(cfg, False),
                                  "the loop's checks are the named branch's, from both reads")
                rules = [path for path in self.asked if "/rules/branches/" in path]
                classic = [path for path in self.asked if "/protection/" in path]
                self.assertEqual(rules, [f"/repos/owner/one/rules/branches/{SENT[name]}"
                                         "?per_page=100"])
                self.assertEqual(classic, [f"/repos/owner/one/branches/{SENT[name]}"
                                           "/protection/required_status_checks"])
                wrong = {**cfg, "required_checks": [f"ruleset of {name}", f"classic of {other}"]}
                found = doctor.check_branch_protection(wrong, False)
                self.assertIn(f"classic of {name}", found.detail)


class Source(unittest.TestCase):
    PATH_PARTS = ("/repos/", "/compare/", "/commits/", "/branches/", "/git/ref/")

    def raw(self, source: str, where: str = "x.py") -> list[str]:
        found = []
        for joined in (n for n in ast.walk(ast.parse(source)) if isinstance(n, ast.JoinedStr)):
            text = "".join(v.value for v in joined.values
                           if isinstance(v, ast.Constant) and isinstance(v.value, str))
            if not any(part in text for part in self.PATH_PARTS):
                continue
            for value in joined.values:
                if not isinstance(value, ast.FormattedValue):
                    continue
                inner = value.value
                call = getattr(inner, "func", None)
                if isinstance(inner, ast.Call) and getattr(call, "attr", getattr(call, "id", "")) in QUOTERS:
                    continue
                named = any((isinstance(n, ast.Name) and n.id in REF_NAMES)
                            or (isinstance(n, ast.Constant) and n.value in ("base", "branch"))
                            for n in ast.walk(inner))
                if named and (where, ast.unparse(inner)) not in NOT_A_NAME:
                    found.append(f"{where}:{joined.lineno} {{{ast.unparse(inner)}}}")
        return found

    def test_no_request_path_is_built_from_a_raw_name(self):
        found = []
        for path in sorted((ROOT / "diaktoros").rglob("*.py")):
            found += self.raw(path.read_text(encoding="utf-8"), path.relative_to(ROOT).as_posix())
        self.assertEqual(found, [], "a ref name in a GitHub path goes through gh.ref_path (or quote)")

    def test_the_scan_sees_a_raw_name_and_passes_an_encoded_one(self):
        raw = 'p = f"/repos/{repo}/git/ref/heads/{loop[\'base\']}"\n'
        self.assertEqual(self.raw(raw), ["x.py:1 {loop['base']}"])
        self.assertEqual(self.raw('p = f"/repos/{repo}/compare/{sha}...{branch}?per_page=1"\n'),
                         ["x.py:1 {branch}"])
        self.assertEqual(self.raw('p = f"{prefix}/compare/{tag}...{sha}"\n'),
                         ["x.py:1 {tag}"])
        self.assertEqual(self.raw('p = f"/repos/{repo}/branches/{gh.ref_path(base)}/protection"\n'), [])
        self.assertEqual(self.raw('p = f"/repos/{repo}/commits/{quote(tag)}"\n'), [])
        self.assertEqual(self.raw('p = f"the branch {branch} is gone"\n'), [])

    def test_every_exception_still_names_code_that_is_there(self):
        for (where, expression), _why in NOT_A_NAME.items():
            self.assertIn("{" + expression + "}", (ROOT / where).read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
