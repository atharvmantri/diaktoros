"""An archive is refused for how much it holds, by every path that reads one (#3537).

``backup --verify``, the dry run and the real restore ask the same limits (``backup_limits``):
the manifest's size and the number of files it names, one member's expanded size and the total,
the decompressed stream, and an archived loop file. Each refusal names the limit and the size
found, and comes before the thing is expanded. The limits are lowered here instead of building
archives of many gigabytes.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import gzip
import io
import sys
import tarfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_backup as tb  # noqa: E402
from diaktoros import cli, config  # noqa: E402
from diaktoros.state import backup, backup_limits  # noqa: E402


class Fixture(tb.Base):
    def setUp(self):
        super().setUp()
        self.out = self.root / "b.tar.gz"
        backup.create(self.out)
        self.queue = self.state / "queue.json"
        self.queue.write_text('{"changed since": 1}')

    def low(self, **limits):
        for name, value in limits.items():
            patch = mock.patch.object(backup_limits, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def every_path(self, archive: Path, saying: str):
        """``backup --verify``, the dry run and the restore each refuse with ``saying``, and the
        live file is as it was."""
        for what, run in (("verify", lambda: self.run_cmd(cli.cmd_backup, out=None, verify=str(archive))),
                          ("dry run", lambda: self.run_cmd(cli.cmd_restore, file=str(archive),
                                                           dry_run=True, force=True)),
                          ("restore", lambda: self.run_cmd(cli.cmd_restore, file=str(archive),
                                                           dry_run=False, force=True))):
            with self.subTest(path=what):
                code, text = run()
                self.assertEqual(code, 2, text)
                self.assertIn(saying, text)
        self.assertEqual(self.queue.read_text(), '{"changed since": 1}')

    def member_of(self, path: Path) -> tarfile.TarInfo:
        manifest = backup.read_manifest(self.out)
        name = next(entry["member"] for entry in manifest["files"] if entry["path"] == str(path))
        with tarfile.open(self.out) as tar:
            return tar.getmember(name)

    def largest(self) -> tuple[str, tarfile.TarInfo]:
        """The path and member of the archive's largest file; no other is as large."""
        manifest = backup.read_manifest(self.out)
        with tarfile.open(self.out) as tar:
            held = sorted(((tar.getmember(entry["member"]), entry["path"])
                           for entry in manifest["files"]), key=lambda pair: pair[0].size)
        self.assertGreater(held[-1][0].size, held[-2][0].size)
        return held[-1][1], held[-1][0]

    def built(self, name: str, members: list, files: list | None = None) -> Path:
        """An archive of ``members`` (each a ``TarInfo`` and its bytes, or None for one with
        none), with the fixture's manifest naming ``files`` (its own when None). The manifest
        goes in unless a member of its name is given."""
        out = self.root / name
        manifest = backup.read_manifest(self.out)
        if files is not None:
            manifest["files"] = files
        if not any(info.name == backup.MANIFEST for info, _ in members):
            data = backup.json.dumps(manifest).encode()
            info = tarfile.TarInfo(backup.MANIFEST)
            info.size = len(data)
            members = [*members, (info, data)]
        with tarfile.open(out, "w:gz", format=tarfile.PAX_FORMAT) as tar:
            for info, data in members:
                tar.addfile(info, None if data is None else io.BytesIO(data))
        return out

    def member(self, name: str, data: bytes = b"", **how) -> tuple[tarfile.TarInfo, bytes | None]:
        info = tarfile.TarInfo(name)
        info.size = len(data)
        for key, value in how.items():
            setattr(info, key, value)
        return info, (data if info.isfile() or data else None)

    def entry(self, path, member: str = "files/0") -> dict:
        return {"path": str(path), "member": member, "kind": "file"}

    def nothing_expanded(self):
        """Fail the test if a member is read out of the archive."""
        def refuse(*args, **kwargs):
            raise AssertionError("a member was expanded")
        for target, name in ((backup.shutil, "copyfileobj"), (backup, "_stage")):
            patch = mock.patch.object(target, name, refuse)
            patch.start()
            self.addCleanup(patch.stop)


class TheManifest(Fixture):
    def test_a_manifest_over_its_limit_is_refused_before_it_is_parsed(self):
        with tarfile.open(self.out) as tar:
            held = tar.getmember(backup.MANIFEST).size
        self.low(MANIFEST_MAX=held - 1)
        with mock.patch.object(backup_limits.json, "loads", side_effect=AssertionError("parsed")):
            self.every_path(self.out, f"{self.out}: its manifest is {backup_limits.size(held)}, over "
                                      f"the limit of {backup_limits.size(held - 1)}")

    def test_a_manifest_at_its_limit_is_read(self):
        with tarfile.open(self.out) as tar:
            self.low(MANIFEST_MAX=tar.getmember(backup.MANIFEST).size)
        self.assertEqual(self.run_cmd(cli.cmd_backup, out=None, verify=str(self.out))[0], 0)

    def test_a_manifest_with_more_values_than_its_files_need_is_refused_before_it_is_parsed(self):
        """#4104: small JSON values cost far more as objects than as text. 80 million empty
        lists in 229 MiB of manifest took 6 GiB to parse."""
        manifest = backup.read_manifest(self.out)
        self.low(FILES_MAX=len(manifest["files"]))
        limit = backup_limits.values_max()
        self.assertEqual(limit, 8 * len(manifest["files"]) + 65536)

        def padded(numbers: int) -> Path:
            """The fixture's manifest with a list of ``numbers`` zeros beside it: a ``,`` for
            the new key, a ``[``, and a ``,`` between each two."""
            data = backup.json.dumps({**manifest, "x": [0] * numbers}).encode()
            return self.built("padded.tar.gz", [self.member(backup.MANIFEST, data)])
        own = backup.json.dumps(manifest).encode()
        held = sum(own.count(mark) for mark in (b"{", b"[", b","))
        most = limit - held - 1                     # exactly the limit
        self.low(MIB=4096)                          # read in many pieces, as a large one is
        self.assertEqual(len(backup.read_manifest(padded(most))["x"]), most, "at the limit, read")
        over = padded(most + 1)
        with mock.patch.object(backup_limits.json, "loads", side_effect=AssertionError("parsed")):
            self.every_path(over, f"{over}: its manifest holds more than {limit} values: over the "
                                  f"limit of {len(manifest['files'])} files")

    def test_a_manifest_that_names_too_many_files_is_refused(self):
        count = len(backup.read_manifest(self.out)["files"])
        self.low(FILES_MAX=count - 1)
        self.every_path(self.out, f"{self.out}: its manifest names {count} files, over the limit "
                                  f"of {count - 1}")
        self.low(FILES_MAX=count)
        self.assertEqual(self.run_cmd(cli.cmd_backup, out=None, verify=str(self.out))[0], 0)


class WhatItExpandsTo(Fixture):
    def test_one_member_over_its_limit_is_refused_before_anything_is_expanded(self):
        path, member = self.largest()
        self.low(MEMBER_MAX=member.size - 1)
        self.nothing_expanded()
        self.every_path(self.out, f"{path}: member {member.name} is {backup_limits.size(member.size)}"
                                  f", over the limit of {backup_limits.size(member.size - 1)}")

    def test_all_members_over_the_total_are_refused_before_anything_is_expanded(self):
        manifest = backup.read_manifest(self.out)
        with tarfile.open(self.out) as tar:
            total = sum(tar.getmember(entry["member"]).size for entry in manifest["files"])
        self.low(TOTAL_MAX=total - 1)
        self.nothing_expanded()
        self.every_path(self.out, f"what the archive expands to is {backup_limits.size(total)}, "
                                  f"over the limit of {backup_limits.size(total - 1)}")

    def test_at_the_limits_the_archive_restores(self):
        manifest = backup.read_manifest(self.out)
        with tarfile.open(self.out) as tar:
            sizes = [tar.getmember(entry["member"]).size for entry in manifest["files"]]
        self.low(MEMBER_MAX=max(sizes), TOTAL_MAX=sum(sizes))
        code, text = self.run_cmd(cli.cmd_restore, file=str(self.out), dry_run=False, force=True)
        self.assertEqual(code, 0, text)
        self.assertNotEqual(self.queue.read_text(), '{"changed since": 1}')

    def test_a_member_counts_once_for_every_path_that_names_it(self):
        """Review of #4089, F1: a restore stages one copy for each path, all on disk at once."""
        paths = [self.state / f"copy{number}.json" for number in range(20)]
        many = self.built("many.tar.gz", [self.member("files/0", bytes(8 * 1024))],
                          [self.entry(path) for path in paths])
        self.low(TOTAL_MAX=19 * 8 * 1024)
        self.nothing_expanded()
        self.every_path(many, "what the archive expands to is 160.0 KiB (163840 bytes), over the "
                              "limit of 152.0 KiB (155648 bytes)")
        self.assertFalse([path for path in paths if path.exists()])

    def test_twenty_paths_within_the_total_are_all_written(self):
        paths = [self.state / f"copy{number}.json" for number in range(20)]
        many = self.built("many.tar.gz", [self.member("files/0", bytes(8 * 1024))],
                          [self.entry(path) for path in paths])
        self.low(TOTAL_MAX=20 * 8 * 1024)
        code, text = self.run_cmd(cli.cmd_restore, file=str(many), dry_run=False, force=True)
        self.assertEqual(code, 0, text)
        self.assertEqual({path.stat().st_size for path in paths}, {8 * 1024})

    def test_a_size_below_zero_is_refused_and_takes_nothing_off_the_total(self):
        """F1: a pax header can state one; four members then passed a total one would fill."""
        held = [self.member(f"files/{number}", bytes(8 * 1024)) for number in range(3)]
        held.append(self.member("files/3", bytes(8 * 1024), pax_headers={"GNU.sparse.realsize": "-9999"}))
        paths = [self.state / f"copy{number}.json" for number in range(4)]
        less = self.built("less.tar.gz", held, [self.entry(path, f"files/{number}")
                                                for number, path in enumerate(paths)])
        self.nothing_expanded()
        self.every_path(less, f"{paths[3]}: member files/3 states a size below zero (-9999 bytes)")

    def expanded(self) -> list[int]:
        """The sizes of the members read out of an archive, as they are read."""
        sizes: list[int] = []
        real = backup.shutil.copyfileobj

        def recording(source, out, *more):
            data = source.read()
            sizes.append(len(data))
            return real(io.BytesIO(data), out, *more)
        patch = mock.patch.object(backup.shutil, "copyfileobj", recording)
        patch.start()
        self.addCleanup(patch.stop)
        return sizes

    def test_an_entry_a_restore_drops_is_not_expanded(self):
        """Review of #4089, F11: the limits and the room check ask only about the entries a
        restore puts back, so only those may be expanded. A path listed twice, the first time
        with a member over the limit; one path listed 50 times; a large member at the pause's
        own marker."""
        from diaktoros.state import migrate
        self.low(MEMBER_MAX=16 * 1024, TOTAL_MAX=256 * 1024)
        big, small = self.member("files/big", bytes(64 * 1024)), self.member("files/small", b"{}")
        cases = {
            "the first of a path": ([self.entry(self.queue, "files/big"),
                                     self.entry(self.queue, "files/small")], [2]),
            "one path fifty times": ([self.entry(self.queue, "files/small")] * 50, [2]),
            "the pause's marker": ([self.entry(migrate.marker_path(), "files/big"),
                                    self.entry(self.queue, "files/small")], [2]),
        }
        sizes = self.expanded()
        for case, (files, read) in cases.items():
            with self.subTest(case=case):
                odd = self.built("odd.tar.gz", [big, small], files)
                sizes.clear()
                code, text = self.run_cmd(cli.cmd_backup, out=None, verify=str(odd))
                self.assertEqual(code, 0, text)
                self.assertEqual(sizes, read, "only what a restore puts back is expanded")
                for dry_run in (True, False):
                    sizes.clear()
                    code, text = self.run_cmd(cli.cmd_restore, file=str(odd), dry_run=dry_run,
                                              force=True)
                    self.assertEqual(code, 0, text)
                    self.assertNotIn(64 * 1024, sizes)
                self.assertEqual(self.queue.read_text(), "{}")
                self.queue.write_text('{"changed since": 1}')

    def test_the_restores_own_staging_asks_too(self):
        """The restore reads the archive back first (``verify``); its staging does not rely on
        that having been the same file."""
        path, member = self.largest()
        read = backup.verify(self.out)
        self.low(MEMBER_MAX=member.size - 1)
        with mock.patch.object(backup, "verify", return_value=read):
            code, text = self.run_cmd(cli.cmd_restore, file=str(self.out), dry_run=False, force=True)
        self.assertEqual(code, 2, text)
        self.assertIn(f"cannot restore: {path}: member {member.name} is "
                      f"{backup_limits.size(member.size)}, over the limit of", text)
        self.assertIn("nothing was written", text)
        self.assertEqual(self.queue.read_text(), '{"changed since": 1}')

    def test_what_follows_the_last_member_is_counted_as_it_is_read(self):
        """A tar ends at its end-of-archive blocks; the gzip stream need not."""
        padded = self.root / "padded.tar.gz"
        plain = gzip.decompress(self.out.read_bytes())
        padded.write_bytes(gzip.compress(plain + bytes(4 * backup_limits.MIB)))
        self.assertLess(padded.stat().st_size, self.out.stat().st_size + 64 * 1024)
        self.assertEqual(backup.verify(padded)[1], [], "read to its end, within the limit")
        manifest = backup.read_manifest(self.out)
        with tarfile.open(self.out) as tar:
            total = sum(tar.getmember(entry["member"]).size for entry in manifest["files"])
            described = tar.getmember(backup.MANIFEST).size
        self.low(TOTAL_MAX=total, MANIFEST_MAX=described, FILES_MAX=len(manifest["files"]))
        limit = backup_limits.stream_max()
        self.assertEqual(limit, total + described + 2048 * len(manifest["files"]) + backup_limits.MIB)
        self.assertLess(len(plain), limit)
        self.assertEqual(backup.verify(self.out)[1], [])
        read, problems = backup.verify(padded)
        self.assertEqual(len(problems), 1, problems)
        self.assertRegex(problems[0], rf"^the archive's decompressed stream is .* bytes\), over the "
                                      rf"limit of .*\({limit} bytes\)$")
        self.every_path(padded, "the archive's decompressed stream is ")

    def test_the_audits_archive_a_small_file_that_expands_a_thousandfold(self):
        """#3537 as reproduced: some 32 KiB holding a 32 MiB member."""
        bomb = self.root / "bomb.tar.gz"
        manifest = backup.read_manifest(self.out)
        manifest["files"] = [{"path": str(self.queue), "member": "files/0", "kind": "file"}]
        with tarfile.open(bomb, "w:gz") as tar:
            data = backup.json.dumps(manifest).encode()
            info = tarfile.TarInfo(backup.MANIFEST)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
            info = tarfile.TarInfo("files/0")
            info.size = 32 * backup_limits.MIB
            tar.addfile(info, io.BytesIO(bytes(info.size)))
        self.assertLess(bomb.stat().st_size, 64 * 1024)
        self.low(MEMBER_MAX=16 * backup_limits.MIB)
        self.nothing_expanded()
        self.every_path(bomb, f"{self.queue}: member files/0 is 32.0 MiB (33554432 bytes), over "
                              "the limit of 16.0 MiB (16777216 bytes)")


class WhatIsReadIntoMemory(Fixture):
    """Review of #4089, F2 and F3: a link states no size of its own, and reading it reads what
    it points to. Only a regular file within its limit is read."""

    def linked(self, name: str, kind: bytes, big: int = 64 * 1024) -> list:
        return [self.member("files/big", bytes(big)),
                self.member(name, type=kind, linkname="files/big")]

    def test_a_manifest_that_is_a_link_is_refused_before_it_is_read(self):
        self.low(MANIFEST_MAX=32 * 1024)
        for kind in (tarfile.LNKTYPE, tarfile.SYMTYPE):
            with self.subTest(kind=kind):
                odd = self.built("odd.tar.gz", self.linked(backup.MANIFEST, kind))
                with mock.patch.object(backup_limits.json, "loads", side_effect=AssertionError("read")):
                    self.every_path(odd, f"{odd}: its manifest is not a regular file in the archive")

    def test_a_loop_file_that_is_a_link_is_refused_before_it_is_read(self):
        loop_file = config.config_dir() / "one.json"
        real = config.load_file

        def only_small(path, data=None, **how):     # the live loop files are loaded too
            self.assertLess(len(data or b""), 1024, "what the link points to was read")
            return real(path, data, **how)
        for kind in (tarfile.LNKTYPE, tarfile.SYMTYPE):
            with self.subTest(kind=kind):
                odd = self.built("odd.tar.gz", self.linked("files/0", kind), [self.entry(loop_file)])
                with mock.patch.object(config, "load_file", only_small):
                    for dry_run in (True, False):
                        code, text = self.run_cmd(cli.cmd_restore, file=str(odd), dry_run=dry_run,
                                                  force=True)
                        self.assertEqual(code, 2, text)
                        self.assertIn(f"{loop_file}: the archive's loop file does not load (it is "
                                      "not a regular file in the archive)", text)

    def test_a_header_that_carries_a_name_is_bounded_before_it_is_read(self):
        """#4092: ``tarfile`` reads a long-name or pax header whole while it scans, which is
        before the manifest can be looked up."""
        long_name = "files/" + "n" * 2000
        for form in (tarfile.GNU_FORMAT, tarfile.PAX_FORMAT):
            with self.subTest(form=form):
                odd = self.root / "long.tar.gz"
                with tarfile.open(self.out) as source, tarfile.open(odd, "w:gz", format=form) as tar:
                    tar.addfile(tarfile.TarInfo(long_name))
                    for info in source.getmembers():
                        tar.addfile(info, source.extractfile(info))
                self.assertEqual(backup.verify(odd)[1], [], "within the limit, it reads")
                self.low(EXTENSION_MAX=1024)
                self.every_path(odd, f"{odd}: a header that carries a name is ")
                self.low(EXTENSION_MAX=backup_limits.MIB)

    def test_every_reader_opens_the_archive_bounded_not_only_the_first(self):
        """The manifest is read first and would stop such an archive; the readers after it do
        not lean on that having been the same file."""
        from diaktoros.state import restore_checks
        odd = self.root / "long.tar.gz"
        with tarfile.open(self.out) as source, tarfile.open(odd, "w:gz", format=tarfile.GNU_FORMAT) as tar:
            tar.addfile(tarfile.TarInfo("files/" + "n" * 2000))
            for info in source.getmembers():
                tar.addfile(info, source.extractfile(info))
        manifest = backup.read_manifest(odd)
        self.low(EXTENSION_MAX=1024)
        saying = f"{odd}: a header that carries a name is "
        with mock.patch.object(backup, "read_manifest", return_value=manifest):
            self.assertIn(saying, backup.verify(odd)[1][0])
        with self.assertRaises(backup.BackupError) as staged:
            backup.put_files(odd, manifest)
        self.assertIn(saying, str(staged.exception))
        with self.assertRaises(backup.BackupError) as loops:
            restore_checks.archived_loops(odd, manifest, [])
        self.assertIn(saying, str(loops.exception))
        self.assertEqual(self.queue.read_text(), '{"changed since": 1}')

    def with_first(self, name: str, first: list, form=tarfile.GNU_FORMAT) -> Path:
        """The fixture's archive with ``first`` (``TarInfo`` and bytes) before its members."""
        out = self.root / name
        with tarfile.open(self.out) as source, tarfile.open(out, "w:gz", format=form) as tar:
            for info, data in first:
                tar.addfile(info, None if data is None else io.BytesIO(data))
            for info in source.getmembers():
                tar.addfile(info, source.extractfile(info))
        return out

    def test_the_headers_that_carry_names_are_bounded_together(self):
        """Review of #4089, F7: each was within its limit and a thousand of them were not."""
        many = self.with_first("many.tar.gz", [self.member("files/" + f"{number:04}" * 250)
                                               for number in range(8)])
        self.assertEqual(backup.verify(many)[1], [])
        self.low(MANIFEST_MAX=8 * 1007 - 1)       # eight names of 1,006 characters and a NUL
        self.every_path(many, f"{many}: its headers that carry names, together is 7.9 KiB "
                              "(8056 bytes), over the limit of 7.9 KiB (8055 bytes)")

    def test_a_long_run_of_name_headers_is_refused_in_words(self):
        """#4100: ``tarfile`` recurses through a run; 3,000 ended in a ``RecursionError``."""
        def run(count: int) -> list:
            return [self.member("././@LongLink", b"x" * 10, type=tarfile.GNUTYPE_LONGLINK)
                    for _ in range(count)]
        self.every_path(self.with_first("run.tar.gz", run(3000)),
                        "has more than 4 headers that carry a name in a row")
        self.every_path(self.with_first("five.tar.gz", run(5)),
                        "has more than 4 headers that carry a name in a row")
        four = self.with_first("four.tar.gz", [*run(4), self.member("files/after")])
        self.assertEqual(backup.verify(four)[1], [])

    def test_a_sparse_member_is_refused_before_its_map_is_read(self):
        """#4099: the map is member data, read into lists during the scan, named or not."""
        kinds = {
            "old GNU": self.member("unnamed", type=tarfile.GNUTYPE_SPARSE),
            "pax 1.0": self.member("unnamed", (b"1\n0\n0\n").ljust(512, b"\0"), pax_headers={
                "GNU.sparse.major": "1", "GNU.sparse.minor": "0", "GNU.sparse.name": "unnamed",
                "GNU.sparse.realsize": "0"}),
            "pax 0.1": self.member("unnamed", pax_headers={"GNU.sparse.map": "0,0",
                                                           "GNU.sparse.size": "0"}),
            "pax 0.0": self.member("unnamed", pax_headers={"GNU.sparse.size": "0",
                                                           "GNU.sparse.numblocks": "0"}),
        }
        for kind, member in kinds.items():
            with self.subTest(kind=kind):
                info, data = member
                odd = self.with_first("sparse.tar.gz", [(info, data or None)], tarfile.PAX_FORMAT)
                self.every_path(odd, f"{odd} holds a sparse member, which no backup writes")

    def test_a_global_pax_header_is_refused(self):
        """Review of #4089, F8: its fields are copied into every member after it, so one header
        within its limit cost gigabytes over a thousand members. ``backup`` writes none."""
        odd = self.root / "global.tar.gz"
        with tarfile.open(self.out) as source, \
                tarfile.open(odd, "w:gz", format=tarfile.PAX_FORMAT, pax_headers={"key": "value"}) as tar:
            for info in source.getmembers():
                tar.addfile(info, source.extractfile(info))
        with tarfile.open(odd) as tar:
            self.assertEqual(tar.getmembers()[0].pax_headers.get("key"), "value", "it is there")
        self.every_path(odd, f"{odd} holds a global pax header, which no backup writes")

    def test_a_manifest_nested_too_deeply_is_refused_in_words(self):
        """#4103: ``json`` recurses, and the ``RecursionError`` was nobody's to catch."""
        deep = self.built("deep.tar.gz", [self.member(backup.MANIFEST, b"[" * 200_000)])
        self.every_path(deep, f"{deep}: its manifest is nested too deeply to read")

    def test_more_headers_than_the_files_allowed_can_have_are_refused(self):
        """#4092: members the manifest does not name were kept, one ``TarInfo`` each."""
        count = len(backup.read_manifest(self.out)["files"])
        padded = self.root / "padded.tar.gz"
        with tarfile.open(self.out) as source, tarfile.open(padded, "w:gz") as tar:
            for number in range(3 * count + 40):
                tar.addfile(tarfile.TarInfo(f"unnamed/{number}"))
            for info in source.getmembers():
                tar.addfile(info, source.extractfile(info))
        self.assertEqual(backup.verify(padded)[1], [])
        self.low(FILES_MAX=count)
        self.every_path(padded, f"{padded} has more than {2 * count + 16} headers: over the limit "
                                f"of {count} files")
        self.assertEqual(backup.verify(self.out)[1], [], "the archive as written is within it")


class LookingMembersUp(Fixture):
    def test_no_path_searches_the_member_list_once_for_each_file(self):
        """#4093: ``getmember`` walks the list each time; one map serves a whole pass."""
        with mock.patch.object(tarfile.TarFile, "getmember", side_effect=AssertionError("searched")):
            self.assertEqual(self.run_cmd(cli.cmd_backup, out=None, verify=str(self.out))[0], 0)
            for dry_run in (True, False):
                code, text = self.run_cmd(cli.cmd_restore, file=str(self.out), dry_run=dry_run,
                                          force=True)
                self.assertEqual(code, 0, text)

    def test_the_last_member_of_a_name_is_the_one_read_as_before(self):
        twice = self.built("twice.tar.gz", [self.member("files/0", b"first"),
                                            self.member("files/0", b"the last one")],
                           [self.entry(self.queue)])
        code, text = self.run_cmd(cli.cmd_restore, file=str(twice), dry_run=False, force=True)
        self.assertEqual(code, 0, text)
        self.assertEqual(self.queue.read_text(), "the last one")


class WhatBackupWrites(Fixture):
    """#4094: an archive over a limit is said to be so when it is written."""

    def test_backup_warns_and_names_the_file_when_a_restore_would_refuse_its_archive(self):
        code, text = self.run_cmd(cli.cmd_backup, out=str(self.root / "ok.tar.gz"))
        self.assertEqual(code, 0, text)
        self.assertNotIn("would refuse", text)
        path, member = self.largest()
        self.low(MEMBER_MAX=member.size - 1)
        code, text = self.run_cmd(cli.cmd_backup, out=str(self.root / "over.tar.gz"))
        self.assertEqual(code, 0, text)
        self.assertIn(f"\nwarning: `restore` would refuse this archive as it is: {path}: member ", text)
        self.assertIn(f"is {backup_limits.size(member.size)}, over the limit of", text)

    def test_an_archive_whose_manifest_is_over_a_limit_is_warned_about_not_raised(self):
        """Review of #4089, F6: the manifest's two limits stopped ``backup`` and ``migrate`` with
        an error after the archive was written, and left ``migrate``'s pause held."""
        from diaktoros.cli import lifecycle
        from diaktoros.state import migrate
        count = len(backup.read_manifest(self.out)["files"])
        for limit, value, saying in (("FILES_MAX", count - 1, f"its manifest names {count} files, "
                                      f"over the limit of {count - 1}"),
                                     ("MANIFEST_MAX", 100, ", over the limit of 100 bytes")):
            with self.subTest(limit=limit):
                patch = mock.patch.object(backup_limits, limit, value)
                patch.start()
                self.addCleanup(patch.stop)
                written = self.root / f"{limit}.tar.gz"
                code, text = self.run_cmd(cli.cmd_backup, out=str(written))
                self.assertEqual(code, 0, text)
                self.assertTrue(written.is_file())
                self.assertIn("\nwarning: `restore` would refuse this archive as it is: ", text)
                self.assertIn(saying, text)
                patch.stop()
        steps = [mock.patch.object(migrate, name, return_value=[])
                 for name in ("settings_step", "shim_step", "files_step", "repo_step")]
        steps.append(mock.patch.object(lifecycle, "_move_watchdog_job", return_value=[]))
        for step in steps:
            step.start()
            self.addCleanup(step.stop)
        self.low(FILES_MAX=count - 1)
        code, text = self.run_cmd(cli.cmd_migrate, dry_run=False)
        self.assertEqual(code, 0, text)
        self.assertIn("backup: warning: `restore` would refuse this archive as it is: ", text)
        self.assertIsNone(migrate.migrating(), "the pause is cleared")

    def test_the_backup_a_restore_takes_first_is_warned_about_too(self):
        path, member = self.largest()
        with mock.patch.object(backup, "verify", return_value=backup.verify(self.out)), \
                mock.patch.object(backup, "_put_files", return_value=0):
            self.low(MEMBER_MAX=member.size - 1)
            code, text = self.run_cmd(cli.cmd_restore, file=str(self.out), dry_run=False, force=True)
        self.assertIn("restore: warning: `restore` would refuse the backup of the live install as "
                      f"it is: {path}: member ", text)


class RoomOnTheDisk(Fixture):
    """#4101: the limits are ceilings; an archive within them is refused when the disk has no
    room for what is about to be expanded, with both figures."""

    def free(self, scratch: int, elsewhere: int):
        """Report ``scratch`` bytes free where an archive is read back and ``elsewhere`` bytes
        on every other filesystem."""
        real = backup_limits._free

        def stated(folder, known):
            device, _ = real(folder, {})
            temp = str(folder).startswith(backup.tempfile.gettempdir()) and "/home/" not in str(
                folder) and "/cfg" not in str(folder)
            return device, scratch if temp else elsewhere
        patch = mock.patch.object(backup_limits, "_free", stated)
        patch.start()
        self.addCleanup(patch.stop)

    def sizes(self) -> list[int]:
        manifest = backup.read_manifest(self.out)
        with tarfile.open(self.out) as tar:
            return [tar.getmember(entry["member"]).size for entry in manifest["files"]]

    def staged(self) -> list[int]:
        """What each needs in a restore: the run ledger twice (#4111)."""
        return [size * (1 + (entry["kind"] == "ledger")) for size, entry in
                zip(self.sizes(), backup.read_manifest(self.out)["files"], strict=True)]

    def test_reading_back_needs_room_for_the_largest_member(self):
        largest = max(self.sizes())
        self.free(largest - 1, 1 << 40)
        self.nothing_expanded()
        self.every_path(self.out, f"reading the archive back needs {backup_limits.size(largest)} in ")
        read, problems = backup.verify(self.out)
        self.assertTrue(problems[0].endswith(f", which has {backup_limits.size(largest - 1)} free"),
                        problems)

    def test_the_largest_member_need_not_be_the_last(self):
        first = self.built("first.tar.gz", [self.member("files/0", bytes(4096)),
                                            self.member("files/1", b"{}")],
                           [self.entry(self.queue), self.entry(self.state / "b.json", "files/1")])
        self.free(4095, 1 << 40)
        self.assertIn("reading the archive back needs 4.0 KiB (4096 bytes) in ",
                      backup.verify(first)[1][0])

    def test_with_room_for_the_largest_it_reads_back(self):
        self.free(max(self.sizes()), 1 << 40)
        self.assertEqual(backup.verify(self.out)[1], [])

    def test_a_restore_needs_room_for_all_it_stages_and_verify_alone_does_not(self):
        total = sum(self.staged())
        self.free(1 << 40, total - 1)
        code, text = self.run_cmd(cli.cmd_backup, out=None, verify=str(self.out))
        self.assertEqual(code, 0, "an archive may be read back on a host it is not restored on")
        for dry_run in (True, False):
            code, text = self.run_cmd(cli.cmd_restore, file=str(self.out), dry_run=dry_run, force=True)
            self.assertEqual(code, 2, text)
            self.assertIn(f"the restore stages {backup_limits.size(total)} on the filesystem of ", text)
            self.assertIn(f", which has {backup_limits.size(total - 1)} free", text)
        self.assertEqual(self.queue.read_text(), '{"changed since": 1}')

    def test_a_restore_needs_room_for_the_ledger_twice(self):
        """#4111: its rows go into the live one's ``-wal`` while the staged copy is still there."""
        data = bytes(5000)
        for kind, needed in (("file", 5000), ("ledger", 10000)):
            with self.subTest(kind):
                index = {"m": mock.Mock(size=len(data), isfile=lambda: True)}
                entry = {**self.entry(self.queue, "m"), "kind": kind}
                self.free(0, needed - 1)
                with self.assertRaisesRegex(backup.BackupError, rf"\({needed} bytes\) on the filesystem"):
                    backup_limits.room(index, [entry], None, True)
                self.free(0, needed)
                backup_limits.room(index, [entry], None, True)

    def test_with_room_for_all_of_it_the_restore_goes_through(self):
        self.free(1 << 40, sum(self.staged()))
        code, text = self.run_cmd(cli.cmd_restore, file=str(self.out), dry_run=False, force=True)
        self.assertEqual(code, 0, text)

    def test_the_restores_own_staging_asks_for_room_too(self):
        read = backup.verify(self.out)
        self.free(1 << 40, 1)
        with mock.patch.object(backup, "verify", return_value=read):
            code, text = self.run_cmd(cli.cmd_restore, file=str(self.out), dry_run=False, force=True)
        self.assertEqual(code, 2, text)
        self.assertIn("cannot restore: the restore stages ", text)
        self.assertEqual(self.queue.read_text(), '{"changed since": 1}')

    def test_each_filesystem_is_asked_for_what_goes_to_it(self):
        """Review of #4089, F10: two filesystems, and only one is short; either one, so that
        whichever is met first, the other is asked too."""
        from diaktoros.state import restore_checks
        manifest = backup.read_manifest(self.out)
        with tarfile.open(self.out) as tar:
            sizes = {entry["path"]: tar.getmember(entry["member"]).size * (
                         1 + (entry["kind"] == "ledger"))
                     for entry in restore_checks.one_each(manifest)}
        loops = sum(size for path, size in sizes.items() if Path(path).parent == config.config_dir())
        rest = sum(sizes.values()) - loops
        self.assertTrue(loops and rest)
        free = {}

        def stated(folder, known):
            """The loop files' directory is a disk of its own."""
            return (2, free["loops"]) if Path(folder) == config.config_dir() else (1, free["rest"])
        patch = mock.patch.object(backup_limits, "_free", stated)
        patch.start()
        self.addCleanup(patch.stop)
        for short, needed in (("loops", loops), ("rest", rest)):
            with self.subTest(short=short):
                free.update(loops=loops, rest=rest)
                code, text = self.run_cmd(cli.cmd_restore, file=str(self.out), dry_run=True, force=True)
                self.assertEqual(code, 0, text)
                free[short] -= 1
                for dry_run in (True, False):
                    code, text = self.run_cmd(cli.cmd_restore, file=str(self.out), dry_run=dry_run,
                                              force=True)
                    self.assertEqual(code, 2, text)
                    self.assertIn(f"the restore stages {backup_limits.size(needed)} on the filesystem "
                                  "of ", text)
                    self.assertIn(f", which has {backup_limits.size(needed - 1)} free", text)
        self.assertEqual(self.queue.read_text(), '{"changed since": 1}')

    def test_a_file_two_loops_share_counts_once_as_the_restore_writes_it_once(self):
        """Review of #4089, F9: a backup lists a file again for every loop whose state directory
        holds it, and the restore stages one copy. Counted twice, a backup that restores was
        refused for room it does not need, and for the total."""
        from diaktoros.state import restore_checks
        one = backup.json.loads((config.config_dir() / "one.json").read_text())
        (config.config_dir() / "two.json").write_text(backup.json.dumps(
            {**one, "id": "two", "repo": "owner/two"}))
        (self.state / "big.bin").write_bytes(bytes(256 * 1024))
        shared = self.root / "shared.tar.gz"
        backup.create(shared)
        manifest = backup.read_manifest(shared)
        with tarfile.open(shared) as tar:
            listed = sum(tar.getmember(entry["member"]).size for entry in manifest["files"])
            staged = sum(tar.getmember(entry["member"]).size
                         for entry in restore_checks.one_each(manifest))
        self.assertGreater(listed, staged + 256 * 1024 - 1, "the shared file is listed twice")
        self.low(TOTAL_MAX=staged)
        self.assertEqual(backup.verify(shared)[1], [])
        with tarfile.open(shared) as tar:             # the ledger's rows go into the live one too
            staged += next(tar.getmember(entry["member"]).size for entry in manifest["files"]
                           if entry["kind"] == "ledger")
        self.free(1 << 40, staged)
        for dry_run in (True, False):
            code, text = self.run_cmd(cli.cmd_restore, file=str(shared), dry_run=dry_run, force=True)
            self.assertEqual(code, 0, text)
        self.free(1 << 40, staged - 1)
        code, text = self.run_cmd(cli.cmd_restore, file=str(shared), dry_run=True, force=True)
        self.assertEqual(code, 2, text)
        self.assertIn(f"the restore stages {backup_limits.size(staged)} on the filesystem of ", text)

    def test_the_free_space_is_that_of_the_directory_that_exists(self):
        device, free = backup_limits._free(str(self.root / "not" / "made" / "yet"), {})
        seen = backup_limits.os.statvfs(self.root)
        self.assertEqual(device, backup_limits.os.stat(self.root).st_dev)
        self.assertAlmostEqual(free, seen.f_bavail * seen.f_frsize, delta=64 * backup_limits.MIB)


class ALoopFile(Fixture):
    def test_an_archived_loop_file_over_its_limit_is_refused_and_not_read(self):
        loop_file = config.config_dir() / "one.json"
        held = self.member_of(loop_file).size
        self.low(LOOP_FILE_MAX=held - 1)
        for dry_run in (True, False):
            code, text = self.run_cmd(cli.cmd_restore, file=str(self.out), dry_run=dry_run, force=True)
            self.assertEqual(code, 2, text)
            self.assertIn(f"{loop_file}: the archive's loop file does not load (it is {held} bytes, "
                          f"over the limit of {held - 1} bytes)", text)
        # Review of #4089, F4: ``--verify`` asks it too, as the docs say.
        code, text = self.run_cmd(cli.cmd_backup, out=None, verify=str(self.out))
        self.assertEqual(code, 2, text)
        self.assertIn(f"{loop_file}: member {self.member_of(loop_file).name} is {held} bytes, over "
                      f"the limit of {held - 1} bytes", text)
        self.assertEqual(self.queue.read_text(), '{"changed since": 1}')
        self.low(LOOP_FILE_MAX=held)
        for run in (lambda: self.run_cmd(cli.cmd_backup, out=None, verify=str(self.out)),
                    lambda: self.run_cmd(cli.cmd_restore, file=str(self.out), dry_run=True, force=True)):
            code, text = run()
            self.assertEqual(code, 0, text)

    def test_a_loop_file_named_with_a_trailing_slash_is_still_a_loop_file(self):
        """Review of #4089, F5: the path is written as ``one.json`` whatever follows it, so it
        is judged as that. A broken one is refused before anything is written (#3884)."""
        loop_file = config.config_dir() / "one.json"
        before = loop_file.read_text()
        for tail in ("/", "/.", "//"):
            with self.subTest(tail=tail):
                broken = self.built("broken.tar.gz", [self.member("files/0", b"{ not json")],
                                    [self.entry(f"{loop_file}{tail}")])
                for dry_run in (True, False):
                    code, text = self.run_cmd(cli.cmd_restore, file=str(broken), dry_run=dry_run,
                                              force=True)
                    self.assertEqual(code, 2, text)
                    self.assertIn("the archive's loop file does not load", text)
                self.assertEqual(loop_file.read_text(), before)
                large = self.built("large.tar.gz", [self.member("files/0", b" " * 64)],
                                   [self.entry(f"{loop_file}{tail}")])
                self.low(LOOP_FILE_MAX=63)
                self.assertIn("member files/0 is 64 bytes, over the limit of 63 bytes",
                              backup.verify(large)[1][0])
                self.low(LOOP_FILE_MAX=backup_limits.MIB)

    def test_a_file_of_the_same_name_elsewhere_keeps_the_ordinary_limit(self):
        """Only ``*.json`` directly in the loop files' directory is a loop file."""
        self.low(LOOP_FILE_MAX=8)
        elsewhere = self.built("elsewhere.tar.gz", [self.member("files/0", b"{}" * 64)],
                               [self.entry(self.state / "one.json")])
        self.assertEqual(backup.verify(elsewhere)[1], [])


class TheLimits(unittest.TestCase):
    def test_a_size_is_said_as_a_person_reads_it_with_the_exact_figure(self):
        for count, said in ((0, "0 bytes"), (1023, "1023 bytes"), (1024, "1.0 KiB (1024 bytes)"),
                            (3 * backup_limits.MIB // 2, "1.5 MiB (1572864 bytes)"),
                            (64 * backup_limits.GIB, "64.0 GiB (68719476736 bytes)")):
            self.assertEqual(backup_limits.size(count), said)

    def test_the_limits_admit_an_older_archive_with_a_workspace_builds_caches(self):
        """How they were chosen (see the module): 8 GiB of cache a loop, in files of 240 MiB per
        7,206, several loops over."""
        cache, loops = 8 * backup_limits.GIB, 4
        files = loops * cache // (240 * backup_limits.MIB) * 7206
        self.assertGreaterEqual(backup_limits.TOTAL_MAX, loops * cache * 2)
        self.assertGreaterEqual(backup_limits.MEMBER_MAX, cache * 2)
        self.assertGreaterEqual(backup_limits.FILES_MAX, files)
        self.assertGreaterEqual(backup_limits.MANIFEST_MAX, backup_limits.FILES_MAX * 250)


if __name__ == "__main__":
    unittest.main()
