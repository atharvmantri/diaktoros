"""The CI check that Hermes still has every name the plugin uses (#3990), run on stand-in trees.

``.github/scripts/hermes_names.py`` reads the plugin's source and looks each Hermes name up in a
Hermes checkout. Here the checkout and, but for one test, the plugin are small fakes.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPT = ROOT / ".github" / "scripts" / "hermes_names.py"
sys.path.insert(0, str(SCRIPT.parent))
import hermes_names  # noqa: E402

HERMES = {
    "agent/__init__.py": "",
    "agent/anthropic_adapter.py": "def build(): pass\n",
    "hermes_cli/__init__.py": "",
    "hermes_cli/auth.py": "REGISTRY = {}\ndef resolve(): pass\n",
    "hermes_cli/runtime_provider.py": "def resolve(): pass\n",
}
PLUGIN = '''
from hermes_cli import auth as hermes_auth, runtime_provider
from hermes_cli.auth import REGISTRY
import agent.anthropic_adapter as adapter

TABLE = (("hermes_cli.auth", "resolve"),)
PATHS = (("gateway", "webhook"),)          # keys of a settings file
PROSE = "import nothing\\nfrom this, it is not a program"
hermes_auth.resolve()
REGISTRY.get("x")
adapter.build()
PROGRAM = """
from hermes_cli import runtime_provider as rp
rp.resolve()
"""
'''


class Names(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = pathlib.Path(temp.name)
        for name, body in HERMES.items():
            self.write("hermes", name, body)
        self.write("plugin", "diaktoros/x.py", PLUGIN)

    def write(self, tree: str, name: str, body: str) -> None:
        path = self.root / tree / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body)

    def check(self) -> tuple[int, str]:
        env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
        done = subprocess.run([sys.executable, str(SCRIPT), str(self.root / "hermes"),
                               str(self.root / "plugin")], capture_output=True, text=True,
                              env=env, timeout=60)
        return done.returncode, done.stdout + done.stderr

    def test_a_hermes_with_every_name_passes(self):
        code, said = self.check()
        self.assertEqual(code, 0, said)
        self.assertIn(" 0 missing", said)
        self.assertNotIn("webhook", said)

    def test_each_way_of_using_a_name_is_reported_when_hermes_loses_it(self):
        for file, body, lost, line in (
                ("hermes_cli/auth.py", "def resolve(): pass\n", "hermes_cli.auth.REGISTRY", 3),
                ("hermes_cli/auth.py", "REGISTRY = {}\n", "hermes_cli.auth.resolve", 6),
                ("hermes_cli/runtime_provider.py", "", "hermes_cli.runtime_provider.resolve", 14),
                ("agent/anthropic_adapter.py", "", "agent.anthropic_adapter.build", 11),
                ("agent/anthropic_adapter.py", "import gone_dependency\n", "agent.anthropic_adapter", 4)):
            with self.subTest(lost=lost, body=body):
                self.write("hermes", file, body)
                code, said = self.check()
                self.write("hermes", file, HERMES[file])
                self.assertEqual(code, 1, said)
                self.assertIn(f"MISSING {lost}: used at diaktoros/x.py:{line} (", said)
        self.assertEqual(self.check()[0], 0)

    def test_a_module_that_is_gone_is_reported(self):
        (self.root / "hermes/hermes_cli/runtime_provider.py").unlink()
        code, said = self.check()
        self.assertEqual(code, 1, said)
        self.assertIn("MISSING hermes_cli.runtime_provider: used at diaktoros/x.py:2", said)

    def test_a_check_that_cannot_go_red_fails(self):
        # A Hermes that answers every name: a green result from it would mean nothing.
        self.write("hermes", "hermes_cli/auth.py", "def __getattr__(name):\n"
                   "    if name.startswith('__'): raise AttributeError(name)\n"
                   "    return {}\n")
        code, said = self.check()
        self.assertEqual(code, 1, said)
        self.assertIn("CANARY FAILED", said)
        self.assertIn("no_such_attribute", said)

    def test_a_plugin_folder_with_nothing_to_read_fails(self):
        (self.root / "plugin/diaktoros/x.py").unlink()
        code, said = self.check()
        self.assertEqual(code, 1, said)
        self.assertIn("NOTHING READ", said)


class ThisPlugin(unittest.TestCase):
    def test_the_names_a_claude_turn_and_doctor_need_are_read(self):
        used = hermes_names.used(ROOT)
        for key in (("agent.anthropic_message_convert", "normalize_model_name"),   # #3989's two
                    ("agent.anthropic_endpoints", "_is_nous_portal_endpoint"),
                    ("hermes_cli.runtime_provider_custom", "_get_named_custom_provider"),
                    ("hermes_cli.runtime_provider", "resolve_runtime_provider"),
                    ("hermes_cli.env_loader", "load_hermes_dotenv")):
            with self.subTest(key):
                self.assertIn(key, used)
        self.assertGreater(len(used), 50)

    def test_the_resolver_variable_looked_up_names_are_read(self):
        used = hermes_names.used(ROOT)
        for key in (("hermes_cli.runtime_provider", "_anthropic_cfg_base_url"),    # #4012
                    ("hermes_cli.runtime_provider", "_codex_config_base_url"),
                    ("hermes_cli.runtime_provider", "resolve_codex_runtime_credentials"),
                    ("hermes_cli.runtime_provider", "resolve_xai_oauth_runtime_credentials"),
                    ("hermes_cli.runtime_provider", "resolve_qwen_runtime_credentials")):
            with self.subTest(key):
                self.assertIn(key, used)

    def test_the_hermes_main_leg_runs_it(self):
        job = (ROOT / ".github/workflows/ci.yml").read_text().split("\n  plugin-guard:\n", 1)[1]
        job = job.split("\n  plugin-validate:\n", 1)[0]
        self.assertIn("        if: ${{ !cancelled() && matrix.hermes == 'main' }}\n"
                      "        run: hermes/.venv/bin/python plugin/.github/scripts/hermes_names.py "
                      "hermes plugin\n", job)


if __name__ == "__main__":
    unittest.main()
