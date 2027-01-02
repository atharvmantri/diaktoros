"""#3536: a restore writes only to files it made itself.

It staged each member at ``.<name>.restore-<pid>`` and moved each live file aside to
``.<name>.pre-restore-<pid>``. A symlink planted at the first was written through, a file left
there lent its permissions to the restored one, and a file at the second was replaced. Both names
are now unpredictable, and neither ever replaces a file.
Uses the ``test_backup`` fixture: a real temporary home, ledger, state files and route registry.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import errno
import io
import os
import stat
import sys
import tempfile
from pathlib import Path
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_backup as tb  # noqa: E402
from diaktoros import cli, util  # noqa: E402
from diaktoros.state import backup, restore_checks, restore_undo  # noqa: E402

SAVED, LIVE = '{"owner/one#7": {"head": "abc"}}', '{"newer": true}'


class Staging(tb.Base):
    def setUp(self):
        super().setUp()
        self.archive = self.root / "b.tar.gz"
        backup.create(self.archive)
        self.queue = self.state / "queue.json"
        self.queue.write_text(LIVE)
        self.staged = self.state / f".queue.json.restore-{os.getpid()}"
        self.aside = self.state / f".queue.json.pre-restore-{os.getpid()}"
        self.victim = self.root / "victim.txt"
        self.victim.write_text("not the restore's to write")

    def restore(self) -> tuple[int, str]:
        return self.run_cmd(cli.cmd_restore, file=str(self.archive), dry_run=False, force=True)

    def swap_fails_on_the_queue(self):
        return tb.swap_fails_once(self.queue, [])

    def assert_restored(self, code: int, text: str) -> None:
        self.assertEqual(code, 0, text)
        self.assertFalse(self.queue.is_symlink())
        self.assertEqual(self.queue.read_text(), SAVED)
        self.assertEqual(stat.S_IMODE(self.queue.stat().st_mode), 0o600)

    def litter(self) -> list[str]:
        return sorted(p.name for p in (self.root / "home").rglob("*") if "restore-" in p.name
                      and p.suffix != ".gz" and p not in (self.staged, self.aside))

    def test_a_symlink_planted_at_the_old_staging_name_is_not_followed(self):
        self.staged.symlink_to(self.victim)
        self.assert_restored(*self.restore())
        self.assertEqual(self.victim.read_text(), "not the restore's to write")
        self.assertTrue(self.staged.is_symlink())            # not the restore's to remove, either
        self.assertEqual(self.litter(), [])

    def test_a_file_left_at_the_old_staging_name_is_not_reused(self):
        self.staged.write_text("left by a crash")
        self.staged.chmod(0o666)
        self.assert_restored(*self.restore())
        self.assertEqual(self.staged.read_text(), "left by a crash")

    def test_staging_never_opens_a_file_that_is_already_there(self):
        """Whatever the name: the first one it picks is taken by a symlink, so it picks another."""
        planted, names = self.state / ".queue.json.restore-first", iter(("first", "second"))
        planted.symlink_to(self.victim)
        with mock.patch.object(tempfile, "_get_candidate_names", return_value=names):
            tmp = backup._stage(io.BytesIO(b"restored"), self.queue)
        self.assertEqual(tmp, self.state / ".queue.json.restore-second")
        self.assertEqual((tmp.read_text(), stat.S_IMODE(tmp.stat().st_mode)), ("restored", 0o600))
        self.assertEqual(self.victim.read_text(), "not the restore's to write")
        self.assertEqual(self.queue.read_text(), LIVE)

    def test_a_file_at_the_old_aside_name_survives_a_restore_and_a_rollback(self):
        """For example an original that an earlier restore could not put back, and named."""
        self.aside.write_text("an earlier original")
        with self.swap_fails_on_the_queue():
            code, text = self.restore()
        self.assertEqual(code, 2, text)
        self.assertEqual(self.queue.read_text(), LIVE)
        self.assertEqual(self.aside.read_text(), "an earlier original")
        self.assertEqual(self.litter(), [])
        self.assert_restored(*self.restore())
        self.assertEqual(self.aside.read_text(), "an earlier original")
        self.assertEqual(self.litter(), [])

    def test_a_file_that_takes_the_aside_name_is_never_replaced(self):
        """Review of #3807, F1: one there before, and one that appears as the move begins. The move
        is one step that refuses a taken name, so there is no moment in between."""
        first, second = (self.state / f".queue.json.pre-restore-{end}" for end in ("aa", "bb"))
        real = util.rename_new

        def planted_first(src, dst):
            if Path(dst) == first:
                first.write_text("precious")          # after every look at the name
            return real(src, dst)
        undo: list = []
        staged = [(backup._stage(io.BytesIO(b"restored"), self.queue), self.queue)]
        made = {tmp: restore_checks.as_found(tmp) for tmp, _ in staged}
        with mock.patch.object(util, "rename_new", planted_first), \
                mock.patch.object(util.secrets, "token_hex", side_effect=["aa", "bb"]):
            restore_undo.swap_in(staged, undo)
        self.assertEqual(undo, [(self.queue, second)])
        self.assertEqual((self.queue.read_text(), first.read_text()), ("restored", "precious"))
        self.assertEqual(restore_undo.roll_back(undo, staged, made), [])
        self.assertEqual((self.queue.read_text(), first.read_text()), (LIVE, "precious"))
        self.assertFalse(second.exists())

    def test_where_there_is_no_such_rename_a_restore_overwrites_nothing_and_says_what_to_do(self):
        """Review of #3807, F6: a link and an unlink instead can delete a file written between."""
        live = [path for path in (self.root / "home").rglob("*") if path.is_file()
                and str(path) in {f["path"] for f in backup.read_manifest(self.archive)["files"]}]
        before = {path: path.read_bytes() for path in live}
        self.assertIn(self.queue, before)
        for code in (errno.EINVAL, errno.ENOSYS, errno.ENOTSUP):
            with self.subTest(errno.errorcode[code]), mock.patch.object(
                    util, "rename_new", side_effect=OSError(code, os.strerror(code))):
                result, text = self.restore()
                self.assertEqual(result, 2, text)
                self.assertIn("move it aside yourself and try again", text)
                self.assertEqual({path: path.read_bytes() for path in live}, before)
                self.assertEqual(self.litter(), [])

    def test_a_staged_file_whose_mode_cannot_be_set_is_closed_and_removed(self):
        given = []

        def fchmod(fd, _mode):
            given.append(fd)
            raise OSError(errno.EIO, "Input/output error")
        with mock.patch.object(os, "fchmod", fchmod), self.assertRaises(OSError):
            backup._stage(io.BytesIO(b"restored"), self.queue)
        with self.assertRaises(OSError):
            os.fstat(given[0])
        self.assertEqual(self.litter(), [])

    def test_a_name_as_long_as_the_filesystem_takes_is_restored_and_rolled_back(self):
        """The names made beside a file must not be longer than it can be itself."""
        longest = [self.state / ("a" * 255), self.state / ("\u00e9" * 127)]    # 254 bytes
        for path in longest:
            path.write_text("saved")
        self.archive.unlink()
        backup.create(self.archive)
        for path in longest:
            path.write_text("live")
        with self.swap_fails_on_the_queue():
            self.assertEqual(self.restore()[0], 2)
        self.assertEqual([path.read_text() for path in longest], ["live", "live"])
        code, text = self.restore()
        self.assertEqual(code, 0, text)
        self.assertEqual([path.read_text() for path in longest], ["saved", "saved"])
        self.assertEqual(self.litter(), [])

    def test_the_restored_mode_does_not_follow_the_umask(self):
        for mask in (0o777, 0o277, 0o000):
            with self.subTest(oct(mask)):
                before = os.umask(mask)
                try:
                    staged = backup._stage(io.BytesIO(b"restored"), self.queue)
                    restore_undo.swap_in([(staged, self.queue)], [])
                finally:
                    os.umask(before)
                self.assertEqual(stat.S_IMODE(self.queue.stat().st_mode), 0o600)

    def test_a_path_set_aside_twice_rolls_back_to_the_original(self):
        """An archive can name one path twice (#3537). The second aside replaced the first, the
        only copy of the live file, and the rollback then put the archive's own copy back."""
        undo: list = []
        staged = [(backup._stage(io.BytesIO(data), self.queue), self.queue)
                  for data in (b"first", b"second")]
        made = {tmp: restore_checks.as_found(tmp) for tmp, _ in staged}
        restore_undo.swap_in(staged, undo)
        self.assertEqual(self.queue.read_text(), "second")
        self.assertEqual(restore_undo.roll_back(undo, staged, made), [])
        self.assertEqual(self.queue.read_text(), LIVE)

    def test_a_write_that_fails_leaves_the_live_file_and_no_staged_one(self):
        staged = []

        class Broken(io.BytesIO):
            def read(_, *__):
                staged.extend(self.litter())
                raise OSError(5, "Input/output error")
        with self.assertRaises(OSError):
            backup._stage(Broken(), self.queue)
        self.assertEqual(len(staged), 1)                     # there was one to clean up
        self.assertEqual(self.queue.read_text(), LIVE)
        self.assertEqual(self.litter(), [])


if __name__ == "__main__":
    unittest.main()
