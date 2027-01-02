"""The host's own count of its GitHub calls: which reads spend the rate limit.

Every REST call ``gh`` makes is counted here by login, method, path shape (numbers, SHAs and
branch names replaced, query values dropped) and outcome: ``spent`` (an answer GitHub counted),
``free`` (a 304 from a conditional GET, and ``/rate_limit`` itself, which GitHub does not count),
``limited`` (a 403 or 429 because the limit was already spent), ``unsent`` (no credential, so
nothing left the host) or ``error`` (no HTTP answer: it may or may not have counted). The newest rate-limit headers seen for each login are kept beside the counts,
so GitHub's own figure can be set against the host's: a gap is calls made somewhere else.

``hermes dk calls`` reads it. Counts are kept in hour buckets, in one small file per process
under ``$HERMES_HOME/state/diaktoros-gh-calls/``, rewritten whole every ``FLUSH_EVERY`` calls and
at exit, so no two processes write one file and no lock is taken. Only a writer process keeps a
count, as for the cache (``gh_cache.writes_enabled``): the watchdog, the gates and the workers,
which make nearly every call, and any process that runs a gate in-process (``hermes dk review``,
or a review from the Desktop) from the moment its gate starts. A process that never ran a gate
(the other ``hermes dk`` commands, such as ``doctor``, ``explain``, ``status``, ``stats`` and
``update``; the Desktop until it runs a review) is not counted, and ``calls`` says so. A worker
writes only into a directory that already exists: the host makes it as it starts one
(``prepare``). Files older than ``KEEP_S`` are pruned by a later flush, and a process drops its own hours older than that
as it flushes, since a long-lived writer's file never ages. Nothing here holds a token, a body or
an error text: logins and path shapes only. Calls made as a GitHub App itself (its JWT, not an
installation token) are counted under ``app_login``: GitHub keeps them in a bucket of their own.
"""
from __future__ import annotations

import atexit
import json
import os
import pathlib
import random
import re
import sys
import time
from collections import Counter

KEEP_S = 2 * 86400             # a count file older than this is pruned (by a later flush)
FLUSH_EVERY = 25               # a process rewrites its file after this many calls, and at exit
PRUNE_ONE_IN = 20              # a flush prunes the directory one time in this many
FREE_PATHS = ("/rate_limit",)  # GitHub does not count these against the limit
LIMIT_HEADERS = ("limit", "remaining", "used", "reset", "resource")
# Search answers (#487) carry their own small limit (30 a minute): counted as calls, never kept as
# the login's limit, or a spent search would read as a spent token and hold the gates' reads.
APART = ("search",)
OUTCOMES = ("spent", "free", "limited", "unsent", "error")

_counts: Counter = Counter()   # (hour, login, method, shape, outcome) -> calls
_limits: dict = {}             # login -> the newest rate-limit headers seen, with when
_limited: list = []            # (when, login, reset) of each limited answer (#2608), this process
_seen: dict = {}               # login -> its newest remaining and reset, this process (#2608)
LIMITED_KEPT = 200             # the limited answers kept: a claim needs only its own few
_pending = 0
_name = ""
_caller = ""                   # which program this process is (#2609); see ``caller``
_registered = False


def directory(home: pathlib.Path | None = None) -> pathlib.Path:
    from . import config
    return (config.home() if home is None else pathlib.Path(home)) / "state" / "diaktoros-gh-calls"


def prepare(home: pathlib.Path | None = None) -> None:
    """Make the count directory, host-side, before a worker is started (``_spawn``): a worker
    counts only into a directory that exists and never makes one (review of #1758, F1). Does
    nothing in a worker; best effort."""
    from . import hostdirs
    if hostdirs.in_worker():
        return
    try:
        directory(home).mkdir(parents=True, exist_ok=True, mode=0o700)
    except OSError:
        pass


# What follows a branch in a protection route (GitHub's REST paths), so a branch name holding
# "/protection/" is never cut short at it.
_PROTECTION = (r"/protection(?:/(?:required_status_checks(?:/contexts)?|enforce_admins"
               r"|required_pull_request_reviews|required_signatures"
               r"|restrictions(?:/(?:apps|teams|users))?))?")


def app_login(login: str) -> str:
    """The login a call made as the App itself is counted under: apart from its installation
    token's, whose rate-limit figure its own headers would otherwise overwrite (#1765)."""
    return f"{login} (App JWT)"


def shape(path: str) -> str:
    """A path with what varies call to call taken out: ``/repos/R/pulls/N/reviews?page``."""
    base, _, query = path.partition("?")
    base = re.sub(r"^/repos/[^/]+/[^/]+", "/repos/R", base)
    base = re.sub(r"/git/(refs|ref)/heads/.+$", r"/git/\1/heads/REF", base)
    base = re.sub(r"/compare/.+$", "/compare/X", base)
    # A branch name may hold "/", even "/protection/": it runs up to one of the route's own
    # suffixes ending the path, never to the first that appears in it (#1759).
    base = re.sub(r"/rules/branches/.+$", "/rules/branches/REF", base)
    base = re.sub(r"/branches/(?!REF$).+?(" + _PROTECTION + r")?$", r"/branches/REF\1", base)
    # A ref is a SHA only when it is exactly one, never a branch that starts with 40 hex (F3).
    base = re.sub(r"/commits/(.+?)(/(?:check-runs|check-suites|status|statuses|pulls|comments))?$",
                  lambda m: "/commits/" + ("SHA" if re.fullmatch(r"[0-9a-f]{40}", m[1]) else "REF")
                  + (m[2] or ""), base)
    base = re.sub(r"/users/[^/]+", "/users/X", base)
    base = re.sub(r"/[0-9a-f]{40}(?=/|$)", "/SHA", base)
    base = re.sub(r"/\d+(?=/|$)", "/N", base)
    keys = sorted({part.split("=", 1)[0] for part in query.split("&") if part})
    return base + ("?" + "&".join(keys) if keys else "")


def outcome(path: str, status: int | None, not_modified: bool = False,
            headers: dict | None = None) -> str:
    """How a call counts: ``free``, ``limited``, ``spent`` or ``error`` (no HTTP answer)."""
    if not_modified or path.split("?", 1)[0] in FREE_PATHS:
        return "free"
    if status in (403, 429) and str((headers or {}).get("x-ratelimit-remaining")) == "0":
        return "limited"
    return "error" if status is None else "spent"


def record(login: str, method: str, path: str, result: str, headers: dict | None = None) -> None:
    """Count one call; never raises, and does nothing in a process that keeps no count."""
    global _pending
    try:
        seen = {k: (headers or {}).get(f"x-ratelimit-{k}") for k in LIMIT_HEADERS}
        if str(seen["resource"] or "").casefold() in APART:
            seen = dict.fromkeys(LIMIT_HEADERS)
        _note_spent(login, seen, result)
        if not _writable():
            return
        if seen["used"] is not None:
            _limits[login] = {**seen, "at": time.time()}
        hour = int(time.time() // 3600 * 3600)
        _counts[(hour, login, method, shape(path), result)] += 1
        _register()
        _pending += 1
        if _pending >= FLUSH_EVERY:
            flush()
    except Exception:  # noqa: BLE001 - a count must never fail a call
        return


def _note_spent(login: str, seen: dict, result: str) -> None:
    """Keep what ``limited_until`` reads, even where nothing is counted (a worker): each limited
    answer, never erased by a later one, and the newest rate-limit headers, per login."""
    now = time.time()
    reset = _epoch(seen.get("reset"))
    if result == "limited" and reset is not None:
        _limited.append((now, login, reset))
        del _limited[:-LIMITED_KEPT]
    if seen.get("remaining") is not None:
        _seen[login] = {"remaining": str(seen["remaining"]), "reset": reset, "at": now}


def limited_until(login: str, since: float, now: float | None = None) -> float | None:
    """When ``login``'s spent rate limit resets (epoch seconds), or None when it isn't spent
    (#2608). It is spent when either holds:

    * this process counted a limited answer for ``login`` at or after ``since`` (a claim's start),
      whatever later answers said: one read of a claim may be refused and the next answered;
    * the newest rate-limit headers recorded for ``login`` say no calls are left and the reset is
      still ahead: this process's own, or another process's count file written within the hour
      (a new worker whose failed read carried no headers still sees the limit a sibling hit).

    Another login's limit never counts: its quota is not the one this read spends."""
    now = time.time() if now is None else now
    resets = [reset for at, who, reset in _limited if who == login and at >= since and reset > now]
    newest = _newest_seen(login, now)
    if newest and newest["remaining"] == "0" and (newest["reset"] or 0) > now:
        resets.append(newest["reset"])
    return max(resets) if resets else None


RESET_HORIZON_S = 86400         # GitHub's reset is within the hour: one past a day isn't real


def _epoch(value) -> float | None:
    """A recorded time (a reset, or when an answer was seen) as epoch seconds, or None when it is
    not one: missing, neither a finite number (``finite_time``) nor a header's decimal string,
    before the epoch, or more than ``RESET_HORIZON_S`` ahead (one in the past is never waited
    for). Headers are recorded raw, and a malformed one is no evidence of a limit, nor a time to
    format (#2613 review, F12)."""
    from .util import finite_time
    if isinstance(value, str) and re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", value):
        value = float(value)          # too many digits read as infinite: finite_time refuses it
    when = finite_time(value)
    return when if when is not None and 0 <= when <= time.time() + RESET_HORIZON_S else None


def _observation(seen) -> dict | None:
    """One login's record from a count file's ``limits``, its ``at`` and ``reset`` as epoch
    seconds: the one reading of it, for ``limited_until`` and ``summary`` alike (#3221). None when
    it is no record or its ``at`` is not a time, as it can't be ordered against the others. A
    missing or malformed ``reset`` is None: the record's other figures still stand."""
    at = _epoch(seen.get("at")) if isinstance(seen, dict) else None
    return None if at is None else {**seen, "at": at, "reset": _epoch(seen.get("reset"))}


def _files() -> list[pathlib.Path]:
    """The count files there are now, by name; any may be gone by the time it is read."""
    try:
        return sorted(directory().glob("*.json"))
    except OSError:
        return []


def _newest_seen(login: str, now: float) -> dict | None:
    """The newest headers recorded for ``login``: this process's, or any count file's that was
    written within the hour. Each unreadable file or invalid record is skipped by itself, and so
    is one with no calls left and no usable reset: it can't say until when, so it never hides one
    that can (#3221)."""
    found = [dict(_seen[login])] if login in _seen else []
    for file in _files():
        try:
            if file.stat().st_mtime < now - 3600:
                continue
            seen = _observation((json.loads(file.read_text()).get("limits") or {}).get(login))
        except (OSError, ValueError, TypeError, AttributeError):
            continue
        if seen and seen.get("remaining") is not None:
            found.append({**seen, "remaining": str(seen["remaining"])})
    found = [seen for seen in found if seen["remaining"] != "0" or seen["reset"] is not None]
    return max(found, key=lambda seen: seen["at"]) if found else None


def set_caller(name: str) -> None:
    """Name the program this process is (``worker``, ``gate_reviewer``, ``watchdog``), written into
    its count file so ``hermes dk calls`` can say which program made the calls (#2609)."""
    global _caller
    _caller = str(name)[:60]


def caller() -> str:
    """This process's program: the name ``set_caller`` gave, else its entry script's."""
    return _caller or os.path.basename(sys.argv[0] or "") or "unknown"


def _writable() -> bool:
    from . import gh_cache, hostdirs
    if hostdirs.in_worker():
        return directory().is_dir()
    return gh_cache.writes_enabled()


def _register() -> None:
    global _registered
    if not _registered:
        atexit.register(flush)
        _registered = True


def flush() -> None:
    """Rewrite this process's file with everything it has counted; best effort."""
    global _pending, _name
    if not _counts or not _writable():
        return
    from .util import atomic_write
    try:
        _name = _name or f"{int(time.time())}-{os.getpid()}-{random.getrandbits(32):08x}.json"
        # This file stays fresh, so prune never takes its old hours: an hour goes once its last
        # second is past the retention, never while a call in it is still inside it.
        cutoff = time.time() - KEEP_S
        for key in [key for key in _counts if key[0] + 3600 <= cutoff]:
            del _counts[key]
        rows = [[*key, n] for key, n in _counts.items()]
        directory().mkdir(parents=True, exist_ok=True, mode=0o700)
        atomic_write(directory() / _name, json.dumps({"counts": rows, "limits": _limits,
                                                      "caller": caller()}))
        _pending = 0
    except (OSError, TypeError, ValueError):
        return
    if random.randrange(PRUNE_ONE_IN) == 0:
        prune()


def prune(now: float | None = None) -> int:
    """Drop count files older than ``KEEP_S``; how many went."""
    cutoff = (time.time() if now is None else now) - KEEP_S
    gone = 0
    try:
        files = list(directory().iterdir())
    except OSError:
        return 0
    for file in files:
        try:
            if file.stat().st_mtime < cutoff:
                file.unlink()
                gone += 1
        except OSError:
            pass
    return gone


def _empty() -> dict:
    return {**{result: 0 for result in OUTCOMES}, "limit": None, "callers": {}}


def summary(since: float) -> dict:
    """Every process's counts from the hour holding ``since`` on, by login: ``{login: {"spent",
    "free", "limited", "unsent", "error", "paths": [[method, shape, outcome, calls], ...] (most first),
    "limit": the newest valid rate-limit record (``_observation``), or None,
    "callers": {program: {"processes", "calls", "spent"}} (#2609; a file from before
    callers were recorded is ``unknown``)}}``.
    Read-only; unreadable files, and invalid rows and records, are skipped one by one."""
    start = int(since // 3600 * 3600)
    logins: dict = {}
    paths: dict = {}
    for file in _files():
        try:
            data = json.loads(file.read_text())
            rows, limits = data["counts"], data.get("limits") or {}
            program = str(data.get("caller") or "unknown")
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            continue
        counted: set = set()
        for row in rows if isinstance(rows, list) else []:
            try:
                hour, login, method, path, result, calls = row
                if int(hour) < start:
                    continue
                n_calls = int(calls)
                login_s, method_s, path_s, result_s = (
                    str(login), str(method), str(path), str(result),
                )
                if result_s not in OUTCOMES:
                    continue  # an outcome the program never writes: not the entry's own keys (#4060)
                entry = logins.setdefault(login_s, _empty())
                entry[result_s] = entry.get(result_s, 0) + n_calls
                key = (login_s, method_s, path_s, result_s)
                paths[key] = paths.get(key, 0) + n_calls
                by = entry.setdefault("callers", {}).setdefault(
                    program, {"processes": 0, "calls": 0, "spent": 0})
                by["calls"] += n_calls
                by["spent"] += n_calls if result_s == "spent" else 0
                if login_s not in counted:
                    counted.add(login_s)
                    by["processes"] += 1
            except (TypeError, ValueError, OverflowError):
                continue
        for login, raw in limits.items() if isinstance(limits, dict) else []:
            seen = _observation(raw)
            if seen is None:
                continue
            entry = logins.setdefault(str(login), _empty())
            if entry["limit"] is None or seen["at"] > entry["limit"]["at"]:
                entry["limit"] = seen
    for login, entry in logins.items():
        entry["paths"] = sorted(([m, p, r, n] for (who, m, p, r), n in paths.items()
                                 if who == login), key=lambda x: (-x[3], x[1]))
    return logins
