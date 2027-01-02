"""CI's event-dependent legs (#364), read from ci.yml as text and evaluated offline.

The weekly and hand-started runs add Ubuntu 26.04 legs of ``installed-mode`` and ``verticals``
under their own, optional names; PRs and pushes run the 24.04 legs only, named as before. The
``plugin-guard`` leg against Hermes main scans from a full Hermes checkout and a venv of
Hermes's locked dependencies, because Hermes main's ``tools/plugin_guard.py`` is a shim into
``hermes_agent`` (failed weekly 2026-11-23 to 2026-12-15); the pinned leg is unchanged.

The tests are stdlib-only (no YAML parser), so the reader below handles the subset ci.yml uses:
``workflow_jobs`` splits the jobs, and the ``${{ }}`` expressions are the ``==``/``!=``/``&&``/
``||`` forms with ``fromJSON`` and ``format``, whose short-circuit values match Python's.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import json
import os
import pathlib
import re
import shlex
import subprocess
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"
sys.path.insert(0, str(ROOT / "tools"))
import workflow_jobs  # noqa: E402

SCHEDULED = ("schedule", "workflow_dispatch")
EVERY_PR = ("pull_request", "push")
PINNED = "0123abcd"


def job(name: str) -> list[str]:
    return workflow_jobs.jobs(WORKFLOW.read_text())[name]


def evaluate(expr: str, context: dict):
    """One GitHub expression of the subset ci.yml uses, with ``context`` for its names."""
    def fmt(template, *args):
        return re.sub(r"\{(\d+)\}", lambda m: str(args[int(m.group(1))]), template)
    expr = re.sub(r"^\$\{\{(.*)\}\}$", r"\1", expr.strip())      # an ``if:`` may be written either way
    code = re.sub(r"\b((?:matrix|github|env)\.[A-Za-z_]+)", r"_c['\1']", expr)
    code = re.sub(r"!(?!=)", " not ", code.replace("&&", " and ").replace("||", " or "))
    return eval(code, {"__builtins__": {}, "_c": context,  # noqa: S307  our own workflow only
                       "fromJSON": json.loads, "format": fmt,
                       "cancelled": lambda: False})


def render(value: str, context: dict):
    """A value: a whole ``${{ }}`` yields the expression's value, anything else a string."""
    whole = re.fullmatch(r"\$\{\{(.*)\}\}", value.strip(), re.S)
    if whole:
        return evaluate(whole.group(1), context)
    return re.sub(r"\$\{\{(.*?)\}\}", lambda m: str(evaluate(m.group(1), context)), value)


def key(lines: list[str], name: str, indent: int = 4) -> str:
    """A key's value at ``indent``, a ``>-`` block folded onto one line."""
    pad = " " * indent
    for i, line in enumerate(lines):
        if line.startswith(f"{pad}{name}:"):
            value = line.split(":", 1)[1].strip()
            if value != ">-":
                return value
            block = []
            for ln in lines[i + 1:]:
                if not ln.startswith(pad + "  "):
                    break
                block.append(ln.strip())
            return " ".join(block)
    raise KeyError(name)


def legs(name: str, event: str) -> list[dict]:
    """The job's matrix legs for ``event``: each its matrix values, name, runner and leniency."""
    lines = job(name)
    start = lines.index("      matrix:") + 1
    axes, includes, entry = {}, [], None
    for line in lines[start:]:
        if not line.startswith("        "):
            break
        if line.startswith("        include:"):
            entry = "include"
            continue
        if entry is not None:
            if line.startswith("          - "):
                includes.append({})
                line = "            " + line[12:]
            if line.startswith("            ") and not line.startswith("             "):
                field, value = (part.strip() for part in line.split(":", 1))
                includes[-1][field] = value
            elif includes and line.startswith("              "):
                last = list(includes[-1])[-1]
                includes[-1][last] = (includes[-1][last].replace(">-", "") + " " + line.strip()).strip()
            continue
        field, value = (part.strip() for part in line.split(":", 1))
        axes[field] = (render(value, {"github.event_name": event}) if value.startswith("${{")
                       else [v.strip() for v in value.strip("[]").split(",")])
    combos = [{}] if axes else []          # GitHub: an include-only matrix is one leg per entry
    for field, values in axes.items():
        combos = [{**c, field: v} for c in combos for v in values]
    added = []
    for extra in includes:                 # an entry extends the axes' legs, never another entry's
        matched = [c for c in combos if all(c.get(k) == v for k, v in extra.items() if k in axes)]
        for c in matched:
            c.update({k: v for k, v in extra.items() if k not in axes})
        if not matched:                    # GitHub: an entry that fits no leg is a leg of its own
            added.append(dict(extra))
    combos += added
    out = []
    for combo in combos:
        context = {"github.event_name": event, **{f"matrix.{k}": v for k, v in combo.items()}}
        out.append({**combo, "name": render(key(lines, "name"), context),
                    "runs-on": render(key(lines, "runs-on"), context),
                    "lenient": render(key(lines, "continue-on-error"), context) in (True, "true")
                    if any(ln.startswith("    continue-on-error:") for ln in lines) else False})
    return out


class Legs(unittest.TestCase):
    PARTS = {"installed-mode": {"harness": "installed-mode", "resolver": "installed-mode (resolver)"},
             "verticals": {"core": "verticals", "seats": "verticals (seats)"}}

    def test_prs_and_pushes_run_the_24_04_legs_under_their_old_names(self):
        for name, parts in self.PARTS.items():
            for event in EVERY_PR:
                with self.subTest(job=name, event=event):
                    got = sorted((leg["name"], leg["runs-on"], leg["lenient"]) for leg in legs(name, event))
                    self.assertEqual(got, sorted((check, "ubuntu-24.04", False) for check in parts.values()))

    def test_scheduled_runs_add_optional_26_04_legs_under_their_own_names(self):
        for name, parts in self.PARTS.items():
            for event in SCHEDULED:
                with self.subTest(job=name, event=event):
                    got = sorted((leg["name"], leg["runs-on"], leg["lenient"]) for leg in legs(name, event))
                    want = [(check, "ubuntu-24.04", False) for check in parts.values()]
                    want += [(f"{check} · ubuntu-26.04", "ubuntu-26.04", True) for check in parts.values()]
                    self.assertEqual(got, sorted(want))

    def test_each_vertical_part_keeps_its_modules_on_every_runner(self):
        for event in EVERY_PR + SCHEDULED:
            runners = ["ubuntu-24.04", "ubuntu-26.04"] if event in SCHEDULED else ["ubuntu-24.04"]
            with self.subTest(event=event):
                got: dict[str, dict] = {}
                for leg in legs("verticals", event):
                    got.setdefault(leg["part"], {})[leg["runs-on"]] = leg.get("modules", "").split()
                self.assertEqual(sorted(got), ["core", "seats"])
                for part, by_runner in got.items():
                    self.assertEqual(sorted(by_runner), runners, part)
                    self.assertEqual(by_runner["ubuntu-24.04"], by_runner[runners[-1]], part)
                self.assertIn("tests.test_route_vertical", got["core"]["ubuntu-24.04"])
                self.assertIn("tests.test_inference_proxy", got["seats"]["ubuntu-24.04"])

def steps(name: str) -> list[list[str]]:
    lines, out = job(name), []
    for line in lines[lines.index("    steps:") + 1:]:
        if line.startswith("      - "):
            out.append(["        " + line[8:]])
        elif out:
            out[-1].append(line)
    return out


SCANNER = '''PLUGIN_SCANNER_VERSION = "fixture"
class Result:
    verdict, findings = "safe", []
class Finding:
    severity = "high"
    def __init__(self, item, line): self.pattern_id, self.file, self.line = item["pattern_id"], item["file"], line
def scan_plugin(path, source=None, reviewed=()):   # finds what the plugin's own reviewed list names
    import json, sys
    if reviewed:                                 # the catalog's reviewed findings leave the verdict
        Result.findings = []
        return Result()
    sys.path.insert(0, str(path / ".github/scripts"))
    from plugin_guard import context
    Result.findings = []
    for item in json.loads((path / "catalog/scan-reviewed.json").read_text()):
        text = (path / item["file"]).read_text()
        line = next(n for n in range(1, len(text.splitlines()) + 1)
                    if context(text, item["file"], n)[::2] == (item["context_sha256"], item["offset"]))
        Result.findings.append(Finding(item, line))
    return Result()
def format_scan_report(result):
    return "fixture report"
def should_allow_plugin_install(result, force=False):
    return True, "fixture"
'''
SHIM_HERMES = {      # tools/plugin_guard.py forwards into hermes_agent, which needs a locked dep
    "tools/__init__.py": "",
    "tools/plugin_guard.py": "from hermes_agent.scan import *  # noqa\n",
    "hermes_agent/__init__.py": "",
    "hermes_agent/scan.py": "import locked_dep_fixture  # noqa: F401  a uv.lock dependency\n" + SCANNER,
    "hermes_cli/__init__.py": "",                # Hermes's catalog loader, which the block is tried with
    "hermes_cli/plugin_catalog.py": "def _reviewed_scan_findings(raw, label):\n    return tuple(raw)\n",
}


class PluginGuard(unittest.TestCase):
    """The plugin-guard job's steps run against a fixture Hermes: its checkout (sparse or whole),
    its dependency step (``uv sync`` modelled as a venv holding the locked dependency) and the
    scan command, exactly as each leg's ``if:`` and expressions select them."""

    def run_leg(self, hermes_leg: str, event: str, tree: dict) -> tuple[int, str, list[str]]:
        context = {"matrix.hermes": hermes_leg, "github.event_name": event, "env.HERMES_PINNED": PINNED}
        with tempfile.TemporaryDirectory() as tmp:
            work = pathlib.Path(tmp)
            (work / "plugin").symlink_to(ROOT)
            deps = work / "site-deps"
            deps.mkdir()
            (deps / "locked_dep_fixture.py").write_text("")
            ran, code, output = [], None, ""
            for step in steps("plugin-guard"):
                cond = next((ln.split(":", 1)[1].strip() for ln in step if ln.startswith("        if:")), None)
                if cond is not None and not evaluate(cond, context):
                    continue
                text = "\n".join(step)
                if "repository: NousResearch/hermes-agent" in text:
                    ran.append(f"hermes@{render(key(step, 'ref', 10), context)}")
                    sparse = re.search(r"^          sparse-checkout:\s*(\S+)", text, re.M)
                    for rel, body in tree.items():
                        if sparse is None or rel.startswith(sparse.group(1) + "/"):
                            path = work / "hermes" / rel
                            path.parent.mkdir(parents=True, exist_ok=True)
                            path.write_text(body)
                run = key(step, "run", 8) if any(ln.startswith("        run:") for ln in step) else ""
                if "uv sync" in run:
                    self.assertRegex(run, r"^cd hermes && uv sync --frozen\b")
                    ran.append("uv sync")
                    venv = work / "hermes" / ".venv" / "bin"
                    venv.mkdir(parents=True)
                    (venv / "python").write_text(f'#!/bin/sh\nPYTHONPATH="{deps}" exec "{sys.executable}" "$@"\n')
                    (venv / "python").chmod(0o755)
                elif "plugin_guard.py" in run:
                    argv = shlex.split(render(run, context))
                    ran.append(f"scan with {' '.join([argv[0], *argv[4:]])}".rstrip())
                    argv[0] = sys.executable if argv[0] == "python" else str(work / argv[0])
                    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "GITHUB_STEP_SUMMARY")}
                    done = subprocess.run(argv, cwd=work, env=env, capture_output=True, text=True, timeout=60)
                    code, output = done.returncode, done.stdout + done.stderr
            return code, output, ran

    def test_the_main_leg_scans_hermes_mains_shim_from_its_locked_dependencies_on_every_event(self):
        # On a PR too (#3375): a line the pinned scanner passed blocked every install (#3374), and
        # the weekly run was the first to see it.
        for event in EVERY_PR + SCHEDULED:
            with self.subTest(event=event):
                code, output, ran = self.run_leg("main", event, SHIM_HERMES)
                self.assertEqual(ran, ["hermes@main", "uv sync", "scan with hermes/.venv/bin/python "
                                       "--reviewed plugin/catalog/scan-reviewed.json"])
                self.assertEqual(code, 0, output)
                self.assertIn("fixture report", output)
                self.assertIn("Every high finding is on the reviewed list", output)
                self.assertIn("with them this tree scans **safe**", output)

    def test_the_pinned_leg_scans_the_pin_from_its_locked_dependencies(self):
        for event in EVERY_PR + SCHEDULED:
            with self.subTest(event=event):
                code, output, ran = self.run_leg("pinned", event, SHIM_HERMES)
                self.assertEqual(ran, [f"hermes@{PINNED}", "uv sync",
                                       "scan with hermes/.venv/bin/python"])
                self.assertEqual(code, 0, output)

    def test_a_dangerous_verdict_from_hermes_main_fails_a_pr(self):
        blocked = SCANNER.replace('return True, "fixture"', 'return False, "fixture block"')
        tree = {**SHIM_HERMES, "hermes_agent/scan.py": SHIM_HERMES["hermes_agent/scan.py"].replace(SCANNER, blocked)}
        for event in EVERY_PR:
            with self.subTest(event=event):
                code, output, _ = self.run_leg("main", event, tree)
                self.assertEqual(code, 1, output)
                self.assertIn("BLOCKED (fixture block)", output)


class InstalledMode(unittest.TestCase):
    """The installed-mode job's own shell steps, run with a stand-in ``uv`` and ``pip``. Hermes here
    imports a package of its lock no list names, so only an environment made from the lock runs it."""

    def run_part(self, part: str) -> tuple[list[str], str]:
        with tempfile.TemporaryDirectory() as tmp:
            work = pathlib.Path(tmp).resolve()
            deps, env = work / "deps", {"PATH": f"{work}/bin:/usr/bin:/bin", "GITHUB_WORKSPACE": str(work),
                                        "GITHUB_ENV": str(work / "env"), "GITHUB_PATH": str(work / "path")}
            venv = "mkdir -p .venv/bin && cp '{0}/locked-python' .venv/bin/python".format(work)
            for name, body in {
                    "deps/locked_dep_fixture.py": "", "env": "", "path": "",
                    "bin/python": f'#!/bin/sh\nexec "{sys.executable}" "$@"\n', "bin/pip": "#!/bin/sh\n",
                    "locked-python": f'#!/bin/sh\nPYTHONPATH="$PYTHONPATH:{deps}" exec "{sys.executable}" "$@"\n',
                    "bin/uv": f'#!/bin/sh\n[ "$1 $2" = "sync --frozen" ] && [ -f uv.lock ] && {venv}\n',
                    "hermes/uv.lock": "", "hermes/hermes_cli/__init__.py": "import locked_dep_fixture\n",
                    **{f"tests/{name}": "import os, sys, hermes_cli\nprint('ran', *sys.argv, "
                       "os.environ['DIAKTOROS_REQUIRE_HERMES_SOURCE'], os.environ['HERMES_AGENT_SOURCE'])\n"
                       for name in ("run_tests.py", "leakguard.py")}}.items():
                (work / name).parent.mkdir(parents=True, exist_ok=True)
                (work / name).write_text(body)
                (work / name).chmod(0o755)
            ran = []
            for step in steps("installed-mode"):
                cond = next((ln.split(":", 1)[1].strip() for ln in step if ln.startswith("        if:")), "True")
                at = next((i for i, ln in enumerate(step) if ln.startswith("        run:")), None)
                if at is None or "apt_install" in "\n".join(step) or not evaluate(cond, {"matrix.part": part}):
                    continue
                script = step[at].split(":", 1)[1].strip()
                if script == "|":
                    script = "\n".join(ln[10:] for ln in step[at + 1:] if ln.startswith(" " * 10))
                done = subprocess.run(["bash", "-e", "-c", script], cwd=work, env=env, text=True,
                                      stdin=subprocess.DEVNULL, capture_output=True, timeout=60, check=False)
                if done.returncode:
                    return ran, done.stderr
                ran += [ln.replace(str(work), "") for ln in done.stdout.splitlines()]
                env.update(ln.split("=", 1) for ln in (work / "env").read_text().splitlines())
                env["PATH"] = ":".join([*reversed((work / "path").read_text().split()),
                                        f"{work}/bin:/usr/bin:/bin"])
            return ran, ""

    def test_every_command_after_the_setup_runs_on_hermes_locked_dependencies(self):
        for part, command in (("harness", "tests/run_tests.py"), ("resolver", (
                "tests/leakguard.py discover -v -s tests -p test_gate_shims.py"))):
            with self.subTest(part):
                self.assertEqual(self.run_part(part), ([
                    "installed mode: /hermes/hermes_cli/__init__.py", f"ran {command} 1 /hermes"], ""))


if __name__ == "__main__":
    unittest.main()
