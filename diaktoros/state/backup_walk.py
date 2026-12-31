"""How a backup looks at the files it is about to archive: nothing it cannot see is taken for
absent, and every name it takes is stored with its bytes.

``Path.rglob`` and ``Path.is_file`` answer "nothing there" for a directory that cannot be listed
and a file that cannot be examined, so a state subtree without permission was left out of the
archive without a word, and the archive verified (#3538). Here the same questions raise
``error`` (the caller's ``BackupError``), and only an entry that is really gone is passed over.
"""
from __future__ import annotations

import errno
import os
import pathlib
import stat
import tarfile

# The host's own files and directories (keys of ``config.HOST_FILES``) an archive holds, beside
# the loop files, each loop's state directory and the ledger. The host notice destination and its
# state were left out, so a restore came back with "not set" (#3540).
HOST_FILES = ("runtime", "pacing", "host_notice")
HOST_DIRS = ("gate_failures", "host_notice_state")


def kind(path: pathlib.Path, error, follow: bool = False) -> int | None:
    """``path``'s own mode (a symlink's, not its target's, unless ``follow``); None when it is
    not there. Anything else that keeps it from being examined raises ``error``."""
    try:
        return (path.stat() if follow else path.lstat()).st_mode
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise error(f"cannot read {path}: {exc.strerror or exc}") from exc


def named(folder: pathlib.Path, suffix: str, error) -> list[pathlib.Path]:
    """The entries of ``folder`` whose name ends with ``suffix``, sorted; none when ``folder`` is
    not there or is no directory. A symlink to a directory is followed, as it always was.
    ``Path.glob`` answers "nothing" for a directory that may not be listed: with the loop files'
    directory that was a backup with no loops in it, which verified and pruned (#3538)."""
    try:
        with os.scandir(folder) as listing:
            return sorted(folder / entry.name for entry in listing if entry.name.endswith(suffix))
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise error(f"cannot read {folder}: {exc.strerror or exc}") from exc


_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
# Every directory ``entries`` has walked, as it was spelled. A file under one is opened by ``add``
# through it, a component at a time: what was listed below a root is read below that root.
_roots: set[pathlib.Path] = set()


def entries(root: pathlib.Path, error) -> list[pathlib.Path]:
    """Every regular file under directory ``root``, sorted. A directory that cannot be listed,
    or an entry that cannot be examined, raises ``error``; one gone by its turn was cleaned up,
    and is passed over. A symlink is neither entered nor taken.

    What a caller gets was a regular file when the walk held its directory open. Nothing here is
    for asking again by name: a name is resolved through directories that may have changed, and
    "not there" by name once dropped a file the walk had found.

    The walk holds each directory open and examines, lists and enters its entries through that
    handle, never following a symlink: a directory replaced by a symlink after it was examined is
    an error, not a way into another tree. Each entry is told from a directory by its own
    ``lstat``; ``os.walk`` asks ``DirEntry.is_dir()`` and takes an error there for "a file"."""
    found: list[pathlib.Path] = []

    def enter(name, folder: pathlib.Path, parent: int | None) -> None:
        try:
            handle = os.open(name, _DIR, dir_fd=parent)
        except FileNotFoundError:
            return
        except OSError as exc:
            raise error(f"cannot read {folder}: {exc.strerror or exc}") from exc
        try:
            try:
                with os.scandir(handle) as listing:
                    names = [entry.name for entry in listing]
            except OSError as exc:
                raise error(f"cannot read {folder}: {exc.strerror or exc}") from exc
            for name in names:
                try:
                    mode = os.lstat(name, dir_fd=handle).st_mode
                except FileNotFoundError:
                    continue
                except OSError as exc:
                    raise error(f"cannot read {folder / name}: {exc.strerror or exc}") from exc
                if stat.S_ISDIR(mode):
                    enter(name, folder / name, handle)
                elif stat.S_ISREG(mode):
                    found.append(folder / name)
        finally:
            os.close(handle)
    _roots.add(root)
    enter(root, root, None)
    return sorted(found)


def _open(source: pathlib.Path) -> int:
    """A read-only descriptor on file ``source``, no symlink followed below the walked root it
    is under (``_roots``; the deepest one), nor at the file itself."""
    under = [root for root in _roots if root in source.parents]
    if not under:
        return os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    root = max(under, key=lambda found: len(found.parts))
    *folders, name = source.relative_to(root).parts
    handle = os.open(root, _DIR)
    try:
        for folder in folders:
            deeper = os.open(folder, _DIR, dir_fd=handle)
            os.close(handle)
            handle = deeper
        return os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=handle)
    finally:
        os.close(handle)


def add(tar: tarfile.TarFile, source, member: str) -> None:
    """Add regular file ``source`` to ``tar`` as ``member``, with its bytes.

    The file is opened once (``_open``), and the member's size and bytes are that open file's: a
    name or a directory above it replaced between the listing and the read is never followed to
    another file (a symlink there is an ``OSError``). ``tarfile`` stores a second name of a file
    it has already taken as a link to the first; verify and restore take regular members only,
    so each name is stored whole (#3539)."""
    with os.fdopen(_open(pathlib.Path(source)), "rb") as handle:
        info = tar.gettarinfo(arcname=member, fileobj=handle)
        if info.islnk():
            info.type, info.linkname = tarfile.REGTYPE, ""
            info.size = os.fstat(handle.fileno()).st_size
        if not info.isreg():
            raise OSError(errno.EINVAL, "not a regular file", str(source))
        tar.addfile(info, handle)
