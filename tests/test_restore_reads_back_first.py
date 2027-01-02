"""#3534: a real restore makes the integrity checks ``restore --dry-run`` makes, before it writes.

``_restore`` asked ``backup.verify`` only for the dry run, so an archive the preview called not
restorable (a cut gzip trailer) still replaced the live files. Now both read it back first, and
both work on one private copy of the archive, so what was checked is what is put back.
Uses the ``test_backup`` fixture: a real temporary home, ledger, state files and route registry.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import contextlib
import shutil
import stat
import sys
import tarfile
import tempfile
from pathlib import Path
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_backup as tb  # noqa: E402
from diaktoros import cli  # noqa: E402
from diaktoros.state import backup, migrate, restore_checks  # noqa: E402


class ReadBackFirst(tb.Verify):
    """Reuses ``Verify``'s damaged archives; its own tests are not run again here."""

    def setUp(self):
        super().setUp()
        self.queue = self.state / "queue.json"

    def install(self) -> dict[str, bytes]:
        """Every file under the temporary home but the lock files, by path."""
        home = self.root / "home"
        return {str(p.relative_to(home)): p.read_bytes() for p in sorted(home.rglob("*"))
                if p.is_file() and p.suffix != ".lock"}

    def refused_alike(self, bad: Path, why: str) -> None:
        """The dry run and the real restore, with ``--force``, both refuse ``bad`` for ``why``,
        and neither changes, adds or removes a file of the live install, or leaves it paused."""
        self.queue.write_text('{"newer": true}')
        before = self.install()
        for dry in (True, False):
            with self.subTest(dry_run=dry):
                code, text = self.run_cmd(cli.cmd_restore, file=str(bad), dry_run=dry, force=True)
                self.assertEqual(code, 2, text)
                self.assertIn("restore: NOT RESTORABLE", text)
                self.assertIn(why, text)
                self.assertIn("nothing was written", text)
                self.assertEqual(self.install(), before)
                self.assertIsNone(migrate.migrating())

    def test_a_damaged_trailer_is_refused(self):
        for damage in ({"cut": 6}, {"cut": 1}, {"flip": 8}, {"flip": 1}):
            with self.subTest(**damage):
                self.refused_alike(self.damaged_trailer(**damage), "cannot be read to its end")

    def test_a_ledger_that_is_not_sound_is_refused(self):
        for data, why in ((b"this is not a database" * 50, "does not open as SQLite"),
                          (b"", "ledger snapshot is empty")):
            with self.subTest(why):
                self.refused_alike(self.rebuilt({self.ledger_member(): data}), why)

    def test_a_missing_member_is_refused(self):
        self.refused_alike(self.rebuilt(drop=(self.ledger_member(),)), "is missing")

    def test_a_good_archive_passes_both(self):
        good = self.root / "good.tar.gz"
        backup.create(good)
        saved = self.queue.read_bytes()
        self.queue.write_text('{"newer": true}')
        for dry in (True, False):
            code, text = self.run_cmd(cli.cmd_restore, file=str(good), dry_run=dry, force=True)
            self.assertEqual(code, 0, text)
            self.assertIn("passed SQLite's integrity check", text)
        self.assertEqual(self.queue.read_bytes(), saved)

    def test_what_was_checked_is_what_is_put_back(self):
        """The archive's path is given another archive after the checks: it is never read again."""
        good, other = self.root / "good.tar.gz", self.root / "other.tar.gz"
        backup.create(good)
        saved = self.queue.read_bytes()
        self.queue.write_text('{"swapped": "in"}')
        backup.create(other)
        real = {name: getattr(where, name) for where, name in
                ((restore_checks, "unsafe"), (backup, "verify"))}
        for where, name in ((restore_checks, "unsafe"), (backup, "verify")):
            path = self.root / f"{name}.tar.gz"
            shutil.copyfile(good, path)

            def then_replaced(*args, path=path, name=name, **kw):
                found = real[name](*args, **kw)
                shutil.copyfile(other, path)
                return found
            with self.subTest(after=name), mock.patch.object(where, name, then_replaced):
                code, text = self.run_cmd(cli.cmd_restore, file=str(path), dry_run=False, force=True)
                self.assertEqual(code, 0, text)
                self.assertEqual(self.queue.read_bytes(), saved)

    def test_the_private_copy_is_made_and_then_removed_whatever_the_restore_does(self):
        scratch = self.root / "scratch"
        scratch.mkdir()
        damaged, good = self.damaged_trailer(cut=6), self.root / "good.tar.gz"
        real, seen = backup.verify, []

        def verify(archive, **how):
            """The restore reads its own copy: in a private directory, with the given bytes."""
            seen.append(archive)
            self.assertEqual(archive.parent.parent, scratch)
            self.assertEqual(stat.S_IMODE(archive.parent.stat().st_mode), 0o700)
            self.assertEqual(archive.read_bytes(), given.read_bytes())
            return real(archive, **how)
        full = mock.patch.object(backup, "_stage", side_effect=OSError(28, "No space left on device"))
        for case, given, dry, failing, want in (
                ("previewed", good, True, contextlib.nullcontext(), 0),
                ("restored", good, False, contextlib.nullcontext(), 0),
                ("refused in the preview", damaged, True, contextlib.nullcontext(), 2),
                ("refused", damaged, False, contextlib.nullcontext(), 2),
                ("failed while writing", good, False, full, 2)):
            with self.subTest(case), mock.patch.object(tempfile, "tempdir", str(scratch)), \
                    mock.patch.object(backup, "verify", verify), failing:
                seen.clear()
                code, text = self.run_cmd(cli.cmd_restore, file=str(given), dry_run=dry, force=True)
                self.assertEqual(code, want, text)
                self.assertEqual(len(seen), 1)
                self.assertFalse(seen[0].exists())
                self.assertEqual(list(scratch.iterdir()), [])
                self.assertTrue(given.exists())

    def test_a_file_that_is_no_backup_is_refused_by_its_own_name_and_never_copied(self):
        bad = self.root / "bad.tar.gz"
        with tarfile.open(bad, "w:gz"):
            pass
        with mock.patch.object(shutil, "copyfile") as copied:
            code, text = self.run_cmd(cli.cmd_restore, file=str(bad), dry_run=False, force=True)
        self.assertEqual(code, 2, text)
        self.assertIn(f"{bad} is not a diaktoros backup", text)
        copied.assert_not_called()

    def test_the_read_back_keeps_one_member_on_disk_at_a_time(self):
        """A real restore needs this room now, so it must not be the whole archive expanded."""
        good, seen = self.root / "good.tar.gz", []
        backup.create(good)
        real = shutil.copyfileobj

        def copying(src, dst, *args):
            seen.append(len(list(Path(dst.name).parent.iterdir())))
            return real(src, dst, *args)
        with mock.patch.object(backup.shutil, "copyfileobj", copying):
            self.assertEqual(backup.verify(good)[1], [])
        self.assertGreater(len(seen), 1)
        self.assertEqual(set(seen), {1})

    def test_no_room_for_the_private_copy_refuses_and_writes_nothing(self):
        good = self.root / "good.tar.gz"
        backup.create(good)
        self.queue.write_text('{"newer": true}')
        before = self.install()
        with mock.patch.object(shutil, "copyfile", side_effect=OSError(28, "No space left on device")):
            code, text = self.run_cmd(cli.cmd_restore, file=str(good), dry_run=False, force=True)
        self.assertEqual(code, 2, text)
        self.assertIn("No space left on device", text)
        self.assertEqual(self.install(), before)


# ``Verify``'s own tests run in test_backup.py; here only its fixtures are wanted.
for _name in [n for n in dir(tb.Verify) if n.startswith("test_")]:
    setattr(ReadBackFirst, _name, None)


if __name__ == "__main__":
    unittest.main()
