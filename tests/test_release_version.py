"""The release version, in every place it is written (review of #2372).

A release PR bumps ``plugin.yaml``, ``diaktoros.__version__`` and the catalog copy together, and
``RELEASE`` here with them: a bump lost from any one of the three, or never made, fails here.
The oldest Hermes it runs on is written in more places still, and is held the same way.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import pathlib
import re
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import diaktoros  # noqa: E402

RELEASE = "0.8.3"
MIN_HERMES = "1.1.0"      # what ci.yml's HERMES_PINNED is: the oldest Hermes the plugin is tested on


def _field(path: pathlib.Path) -> str:
    found = re.search(r'^version:\s*"?([^"\s]+)"?\s*$', path.read_text(encoding="utf-8"), re.M)
    return found.group(1) if found else ""


class ReleaseVersion(unittest.TestCase):
    def test_every_place_names_the_release(self):
        self.assertEqual(diaktoros.__version__, RELEASE)
        self.assertEqual(_field(ROOT / "plugin.yaml"), RELEASE)
        self.assertEqual(_field(ROOT / "catalog" / "diaktoros.yaml"), RELEASE)

    def test_every_place_names_the_oldest_hermes_it_runs_on(self):
        for name, said in (("plugin.yaml", f'requires_hermes: ">={MIN_HERMES}"'),
                           ("catalog/diaktoros.yaml", f"requires_hermes: '>={MIN_HERMES}'"),
                           ("README.md", f"needs Hermes **>={MIN_HERMES}**"),
                           ("docs/getting-started.md", f"Manifest requires >={MIN_HERMES},"),
                           (".github/workflows/ci.yml", f"It is v{MIN_HERMES}, the\n")):
            with self.subTest(name):
                self.assertIn(said, (ROOT / name).read_text(encoding="utf-8"))

    def test_the_docs_name_the_uv_that_builds_that_hermes(self):
        # An older uv does not offer the Python that Hermes pins, and the lane fails at once.
        ci = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
        uv = re.search(r'setup-uv@\S+\n        with:\n          version: "([\d.]+)"', ci).group(1)
        self.assertIn(f"CI uses uv {uv} ", (ROOT / "docs/development.md").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
