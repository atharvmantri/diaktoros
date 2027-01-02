"""The ``diaktoros/review`` merge check's state (#1163 M2b): what the loop says about a PR head,
as GitHub's merge button understands it.

``ready`` already decides whether a head may merge; this turns its reasons (``ready.assess_kinds``)
into one check state. Posting it is separate (a check run from the reviewer App, or a commit status
from the reviewer's PAT): this module reads and decides, it writes nothing.

* **success**: nothing the loop knows holds the head.
* **failure**: something needs a change or a person — changes requested at the head, red required
  CI, a conflict, a stale approval, an open gate failure, a human-paths hold, the shadow's hold or a
  ruling the operator decides.
* **pending**: everything left can still clear on its own — a review, the shadow, CI or a ruling
  still out, a draft, or a read that failed and will be retried.

GitHub's ``blocked`` is left out only while the PR's own base (the branch it targets: a stacked
PR's parent branch, not the loop's base) may require this check (#1227): with the
check required, GitHub reports ``blocked`` *because* the check is not green yet, and counting that
would keep the check from ever turning green. When the base is known not to require it,
``blocked`` is some other rule (required reviews, another required check), so it counts as a wait
(pending), as ``ready`` excludes the PR for it, instead of reading success while the merge button
refuses. A base whose protection could not be fully read (the classic protection read needs admin
access), or a PR whose base ref is missing from the listing, is taken as requiring the check:
guessing wrong that way only reads green early, the other way deadlocks. (GitHub's other verdicts
always count: a conflict or ``behind`` needs a change, an
uncomputed state is pending.) The per-PR reasons come from ``ready.build_kinds``, stacking
included. A PR outside the loop gets no check at all.
"""
from __future__ import annotations

import contextlib
import errno
import fcntl
import os
import struct
import sys

from . import ci, ready, util

NAME = ci.MERGE_CHECK
SUCCESS, PENDING, FAILURE = "success", "pending", "failure"
SUMMARY_MAX = 60_000          # GitHub's check-run summary allows 65535 characters


def decide(kinds: list[tuple[str, str]], required: bool = True) -> tuple[str | None, str]:
    """``(state, summary)`` from ``ready.assess_kinds``' reasons; state ``None`` when the PR is not
    the loop's (no check is posted). ``required`` (``base_requires_check``): whether the base may
    require this check; only then is GitHub's ``blocked`` left out, else it is a wait."""
    if any(kind == ready.OUTSIDE for kind, _ in kinds):
        return None, "not a loop PR"
    counted = [(ready.PENDING if kind == ready.GITHUB else kind, text) for kind, text in kinds
               if kind != ready.GITHUB or not required]
    failing = [text for kind, text in counted if kind == ready.FAILURE]
    failing.sort(key=lambda text: not text.startswith(ready.RULED))    # #2868: the ruling first
    waiting = [text for kind, text in counted if kind != ready.FAILURE]
    if failing:
        state = FAILURE
    elif waiting:
        state = PENDING
    else:
        return SUCCESS, "Approved at this head; nothing the loop knows holds it."
    lines = ([f"- {text}" for text in failing]
             + ([""] if failing and waiting else [])
             + ([f"- (waiting) {text}" for text in waiting] if failing else
                [f"- {text}" for text in waiting]))
    head = ("Blocked: what has to change, then what is still in progress."
            if state == FAILURE else "In progress: nothing needs a change yet.")
    return state, (head + "\n\n" + "\n".join(lines))[:SUMMARY_MAX]


def base_requires_check(loop: dict, base: str | None = None) -> bool:
    """Whether GitHub's ``blocked`` may be ``base`` (the loop's base when ``None``) waiting on this
    check (#1227): True when that branch requires ``diaktoros/review`` or a read of its protection
    did not answer; False only when both reads answered and neither requires it."""
    from . import protection
    found = protection.read({**loop, "base": base} if base else loop)
    return found.required or bool(found.unread)


def _blocked_counts(loop: dict, prs: list[dict], kinds: dict,
                    only: set[int] | None = None) -> dict[int, bool]:
    """``decide``'s ``required`` per PR for one refresh, from the protection of the branch each PR
    actually targets (a stacked PR targets its parent's branch, #1227). Only PRs carrying GitHub's
    ``blocked`` (and in ``only``, when given) are looked up, and each distinct base is read once.
    A PR whose base ref is missing or malformed has an unknown base: True, with no read (never the
    loop's base, which may differ in what it requires). A PR left out maps to True by its caller,
    which ``decide`` never consults without a ``blocked`` reason."""
    out: dict[int, bool] = {}
    by_base: dict[str, bool] = {}
    for pr in prs:
        number = pr.get("number")
        if only is not None and number not in only:
            continue
        if not any(kind == ready.GITHUB for kind, _ in kinds.get(number) or []):
            continue
        base = (pr.get("base") if isinstance(pr.get("base"), dict) else {}).get("ref")
        if not isinstance(base, str) or not base.strip():
            # Vex F1 round 2 on #1947: a missing or malformed base ref is an unknown base, never
            # the loop's: taken as requiring the check (no read), as an unread base is.
            out[number] = True
            continue
        if base not in by_base:
            by_base[base] = base_requires_check(loop, base)
        out[number] = by_base[base]
    return out


def title(state: str) -> str:
    """The one-line title GitHub shows next to the check."""
    return {SUCCESS: "Ready to merge", FAILURE: "Not mergeable",
            PENDING: "Waiting"}.get(state, "Waiting")


# -- posting (M2b-2) ---------------------------------------------------------------------------
#
# The host posts the state with the reviewer seat's credential: a check run when the reviewer is a
# GitHub App (it needs Checks: write; branch protection can pin the check to that App), else a
# commit status (the reviewer's PAT needs repo:status; it cannot be pinned). One record per PR in
# the loop's state dir keeps a write to a real change: a new head, state or summary.

FILE = "merge-check.json"
STATUS_DESCRIPTION_MAX = 140    # GitHub's commit-status description limit


LOCK = util.register_lock("merge-check.lock")
READ_AGAIN = 2                  # how often one refresh reads a PR again that another overtook


# Linux's open-file-description record locks (F_OFD_SETLK / F_OFD_SETLKW, Python 3.12+ names
# them): owned by the descriptor, like ``flock``, so two writers in one process exclude each other
# too, and closing the descriptor releases the lock. A plain ``lockf`` lock is per process.
# Elsewhere the numbers mean other commands, so there is no per-PR lock off Linux.
_OFD = sys.platform.startswith("linux")
_OFD_SETLK = getattr(fcntl, "F_OFD_SETLK", 37)
_OFD_SETLKW = getattr(fcntl, "F_OFD_SETLKW", 38)


def _lock_pr(fd: int, number: int, wait: bool) -> bool:
    """Take byte ``number`` of the lock file exclusively for this descriptor: one PR's writer
    lock (#1257). False when ``wait`` is off and another writer holds that PR. Off Linux, or on a
    filesystem without these locks, it takes the whole file instead (``flock``), so every PR's
    writers share one lock there, as before #1257: a mark then yields to a refresh posting any PR
    (delayed to the next refresh, never lost).

    Before the byte lock it takes a *shared* ``flock`` on the whole file: a writer of a version
    before #1257 takes that file with an exclusive ``flock`` and knows nothing of byte locks, so
    during an upgrade an old refresh still running and a new mark still exclude each other (review
    of #1953). Shared ``flock`` locks never conflict among themselves, so new writers are only
    scoped by the byte lock."""
    if _OFD:
        if not _flock(fd, fcntl.LOCK_SH, wait):
            return False                                # an old-version writer holds the file
        record = struct.pack("@hhqqi0q", fcntl.F_WRLCK, os.SEEK_SET, number, 1, 0)
        try:
            fcntl.fcntl(fd, _OFD_SETLKW if wait else _OFD_SETLK, record)
            return True
        except OSError as exc:
            if exc.errno in (errno.EAGAIN, errno.EACCES):
                return False
            if exc.errno not in (errno.EINVAL, errno.ENOSYS, errno.EOPNOTSUPP):
                raise
        fcntl.flock(fd, fcntl.LOCK_UN)                  # no byte locks here: the whole file below
    return _flock(fd, fcntl.LOCK_EX, wait)


def _flock(fd: int, kind: int, wait: bool) -> bool:
    """``flock`` ``fd`` with ``kind``; False when ``wait`` is off and another descriptor holds a
    conflicting lock."""
    try:
        fcntl.flock(fd, kind | (0 if wait else fcntl.LOCK_NB))
    except BlockingIOError:
        return False
    return True


@contextlib.contextmanager
def _writer(st, number: int, wait: bool = True):
    """The one merge-check writer for PR ``number`` (#1251): held from reading what was posted
    through the POST to recording it, so two writers never both decide nothing is posted for a
    head and both create a run. Scoped to the PR (#1257): a refresh posting PR A never holds off
    a mark for PR B (the record they share is read and written under the state lock). Taken before
    the state lock, never inside it. Yields False when ``wait`` is off and another writer holds
    this PR. The lock file stays empty: a byte-range lock writes nothing."""
    st.dir.mkdir(parents=True, exist_ok=True)
    fd = os.open(st.dir / LOCK, os.O_CREAT | os.O_RDWR, 0o600)
    try:                                # closing the descriptor releases the lock
        yield _lock_pr(fd, int(number), wait)
    finally:
        os.close(fd)


def _digest(state: str, summary: str) -> str:
    import hashlib
    return hashlib.sha256(f"{state}\n{summary}".encode()).hexdigest()[:16]


def post(loop: dict, number: int, head: str, state: str, summary: str,
         run_id: int | None = None) -> tuple[int | None, str]:
    """Write one check (``(run id, "")``) or commit status (``(None, "")``) for ``head``; on a failed
    write ``(run_id, why)``. A check run already posted for this head is updated, not duplicated."""
    from . import config, gh
    login = config.seat_login(loop, "reviewer")
    repo = loop["repo"]
    if config.reviewer_is_app(loop):
        body = {"name": NAME, "head_sha": head,
                "output": {"title": title(state), "summary": summary}}
        if state == PENDING:
            body["status"] = "in_progress"
        else:
            body.update(status="completed", conclusion=state)
        if run_id:
            done = gh.api(loop, f"/repos/{repo}/check-runs/{run_id}", method="PATCH",
                          body={k: v for k, v in body.items() if k != "head_sha"}, login=login)
            if isinstance(done, dict) and done.get("id") == run_id:
                return run_id, ""
            if not gh.last_error().startswith("HTTP 404"):
                # #1230: only a run that is gone gets a new one; any other failure is retried on
                # the next refresh, so a head never carries two runs of the check.
                return run_id, gh.last_error() or "check run not updated"
        done = gh.api(loop, f"/repos/{repo}/check-runs", method="POST", body=body, login=login)
        if isinstance(done, dict) and type(done.get("id")) is int:
            return done["id"], ""
        return run_id, gh.last_error() or "check run not written"
    reasons, link = ruling_target([line[2:] for line in summary.splitlines()
                                   if line.startswith("- ")])
    first = reasons[0] if reasons else summary.splitlines()[0] if summary else ""
    body = {"state": state, "context": NAME,             # a status shows one line: the first reason
            "description": description(state, first), **({"target_url": link} if link else {})}
    done = gh.api(loop, f"/repos/{repo}/statuses/{head}", method="POST", body=body, login=login)
    if isinstance(done, dict) and done.get("context") == NAME:
        return None, ""
    return None, gh.last_error() or "commit status not written"


def ruling_target(reasons: list[str]) -> tuple[list[str], str]:
    """``(reasons, link)``: a ruled reason's link to the ruling's PR comment (``ready.RULING_LINK``,
    #2889) moved out of the reasons, for a commit status's ``target_url``; its one line keeps the
    words, which a 140-character description would otherwise cut for the link."""
    link, kept = "", []
    for reason in reasons:
        text, sep, url = reason.partition(ready.RULING_LINK)
        if sep and not link:
            link = url
        kept.append(text)
    return kept, link


def description(state: str, first: str) -> str:
    """A commit status's one line: the state's title and the first reason, within GitHub's 140
    characters. A longer reason loses its middle, not its end (#2313): the end is the turn's note
    (#753), and a held turn's note ends with when it resumes."""
    text = f"{title(state)}: {first}" if first else title(state)
    if len(text) <= STATUS_DESCRIPTION_MAX:
        return text
    keep = STATUS_DESCRIPTION_MAX - 1
    start = min(64, keep // 2)
    return text[:start] + "…" + text[len(text) - (keep - start):]


def refresh(loop: dict, st, only: set[int] | None = None, log=lambda _msg: None,
            reads: ready.SweepReads | None = None, again: int = READ_AGAIN) -> int:
    """Post the merge check for every open loop PR (or those in ``only``) whose state changed since
    it was last posted; the number written. Nothing is read or written while the check is off. An
    unreadable PR listing writes nothing (never a guess). With ``only``, only those PRs (and the
    PRs they are stacked on) are read (#1645). ``reads``: the watchdog sweep's reads, shared with
    the ready-set notice (#3034); the listing is still this refresh's own.

    A PR decided meanwhile by a refresh that began reading after this one, or marked by a gate, is
    read again, up to ``again`` times, and then left as it is: what was read here may be older
    (#4030)."""
    import time

    from . import config
    if not config.merge_check_on(loop):
        return 0
    with st.locked():                   # what the store held before the listing (#1260)
        before, moves, began = st.kv_get(st.dir / FILE, {}), _moves(st), time.monotonic_ns()
    before = before if isinstance(before, dict) else {}
    prs, kinds, error = ready.collect_kinds(loop, st, only, reads)
    if error:
        log(f"merge check not refreshed: {error}")
        return 0
    written, overtaken = 0, set()
    required = _blocked_counts(loop, prs, kinds, only)
    for pr in prs:
        number = pr["number"]
        head = (pr.get("head") or {}).get("sha") or ""
        if not head or (only is not None and number not in only):
            continue
        state, summary = decide(kinds.get(number) or [], required.get(number, True))
        if state is None:
            continue                                   # not a loop PR: no check
        wrote = _write(loop, st, number, head, state, summary, moves, before, began,
                       {str(p["number"]) for p in prs}, log)
        if wrote is None:
            overtaken.add(number)
            log(f"#{number} @ {head[:7]}: merge check decided by another refresh meanwhile; "
                + ("reading it again" if again else "left as it is"))
        written += bool(wrote)
    if overtaken and again:
        written += refresh(loop, st, overtaken, log, again=again - 1)
    return written


def _write(loop: dict, st, number: int, head: str, state: str, summary: str, moves: dict,
           before: dict, began: int, open_numbers: set[str], log) -> bool | None:
    """Post one PR's decided check when it changed: whether it wrote, or None, with nothing posted,
    when a newer answer came since ``before`` was read (``_decides``). ``moves``: the
    base moves known when the reads behind ``state`` began; a success decided without a later one,
    or while one is not settled, is posted as pending (#3822)."""
    wrote = None
    with _writer(st, number):
        if _decides(st, number, before, began, state):
            move = _moved(st, number, head)
            if state == SUCCESS and move and (move.get("open") or move != moves.get(str(number))):
                state, summary = PENDING, _moved_summary(move)
            wrote = _post_changed(loop, st, number, head, state, summary, before, open_numbers,
                                  log, (move or {}).get("id") or "", began)
    _take_back(loop, st)
    return wrote


def _decides(st, number: int, before: dict, began: int, state: str) -> bool:
    """Whether the refresh that read ``before``, and then GitHub, from ``began`` on decides this PR;
    then the record is marked with ``began``. It gives way to a record changed since by one that
    began later, or by a gate, whose mark has no ``began``. Not to one that began earlier and only
    wrote first: what a refresh is run for, such as a verdict, every later one has read too. But
    one that began earlier can have read this PR later (#4053), so a success always gives way. The
    mark comes before the POST and whatever that does, so it also counts when nothing changes or
    the POST fails (#4030). ``began`` is the host's monotonic clock, one for all its processes.
    The caller is the PR's ``_writer``."""
    path, key = st.dir / FILE, str(number)
    with st.locked():
        memory = st.kv_get(path, {})
        memory = memory if isinstance(memory, dict) else {}
        last = memory.get(key)
        known = last if isinstance(last, dict) else {}
        if last != before.get(key) and (state == SUCCESS or not known.get("began", began) < began):
            return False
        memory[key] = {**known, "began": began}
        st.kv_set(path, memory)
    return True


def _post_changed(loop: dict, st, number: int, head: str, state: str, summary: str, before: dict,
                  open_numbers: set[str], log, move: str = "", began: int = 0) -> bool:
    """Post one PR's check unless it is what was last posted, and record it, with the base ``move``
    it was decided after (the caller's, never one read later) and when the refresh ``began``, if it
    is one (``_decides``); the caller is the PR's ``_writer``."""
    import time
    path, digest = st.dir / FILE, _digest(state, summary)
    with st.locked():
        memory = st.kv_get(path, {})
        memory = memory if isinstance(memory, dict) else {}
        last = memory.get(str(number)) if isinstance(memory.get(str(number)), dict) else {}
    if (last.get("head") == head and last.get("digest") == digest
            and (state != SUCCESS or last.get("move", "") == move)):
        return False
    run_id = last.get("run_id") if last.get("head") == head else None
    run_id, why = post(loop, number, head, state, summary, run_id=run_id)
    if why:
        log(f"#{number} @ {head[:7]}: merge check not posted ({why})")
        return False
    with st.locked():
        memory = st.kv_get(path, {})
        memory = memory if isinstance(memory, dict) else {}
        memory[str(number)] = {"head": head, "state": state, "digest": digest,
                               "at": time.time(), **({"run_id": run_id} if run_id else {}),
                               **({"move": move} if move else {}),
                               **({"began": began} if began else {})}
        # Drop only what the listing shows gone and was already there, unchanged, before
        # it (#1258): a pending mark made mid-refresh, for a PR the listing predates, is
        # kept. Compared by content, not by wall-clock stamps, so a clock stepped back
        # between the two reads cannot make a later mark look older (#1260).
        # Nor what was posted for one whose base moved: its success may have to be taken back.
        moved = _moves(st)
        memory = {k: v for k, v in memory.items()
                  if k in open_numbers or k not in before or v != before[k] or k in moved}
        st.kv_set(path, memory)
    log(f"#{number} @ {head[:7]}: merge check {state}")
    return True


# -- a base move at the same head (#3822) --------------------------------------------------------
#
# The gate records the move before it reads or writes GitHub, and settles it once the PR was read
# and the retarget recorded. A refresh compares it with what it saw when its own reads began. A
# posted success carries the move it was decided after; one that carries another is taken back by
# the gate or, where that found the writer busy, by whoever was (off Linux the lock is one for
# every PR, so that may be another PR's writer). A move is kept when its PR closes: it may be
# reopened at the same head while a refresh that read it before the move has yet to write. The
# next one replaces it, so the file holds one short row for each PR ever moved onto the base.

MOVES = "merge-check-moves.json"     # {"<pr>": {"head", "from", "id", "open"}}


def _moves(st) -> dict:
    """The recorded base moves by PR number; the caller holds the state lock."""
    found = st.kv_get(st.dir / MOVES, {})
    return {k: v for k, v in found.items() if isinstance(v, dict)} if isinstance(found, dict) else {}


def _moved(st, number: int, head: str) -> dict | None:
    """The base move recorded for this PR at ``head``, or None."""
    with st.locked():
        move = _moves(st).get(str(number))
    return move if move and move.get("head") == head else None


def _moved_summary(move: dict) -> str:
    return _waiting(f"moved here from {move.get('from')}")


def base_moved(loop: dict, st, number: int, head: str, left: str) -> None:
    """A PR came onto the loop's base from ``left`` at ``head``: a success posted there is taken
    back, and none decided before this is posted from now on; until ``base_settled``, none at all.
    One that is not on record is written over too (``mark_pending``)."""
    import uuid
    with st.locked():
        st.kv_set(st.dir / MOVES, {**_moves(st), str(number): {
            "head": head, "from": left, "id": uuid.uuid4().hex, "open": True}})
    mark_pending(loop, st, number, head, f"moved here from {left}")


def base_settled(st, number: int, head: str) -> None:
    """The move at ``head`` was read on GitHub, and the retarget recorded where it is one: a
    refresh that starts now decides with it."""
    with st.locked():
        moves = _moves(st)
        if (moves.get(str(number)) or {}).get("head") == head and moves[str(number)].get("open"):
            moves[str(number)]["open"] = False
            st.kv_set(st.dir / MOVES, moves)


def _overtaken(st) -> list[tuple[int, dict]]:
    """Each PR whose posted success a base move overtook, with the move."""
    with st.locked():
        moves, posted = _moves(st), st.kv_get(st.dir / FILE, {})
    found = []
    for key, move in moves.items():
        last = posted.get(key) if isinstance(posted, dict) else None
        if (isinstance(last, dict) and last.get("state") == SUCCESS
                and last.get("head") == move.get("head")
                and (move.get("open") or last.get("move", "") != move.get("id"))):
            found.append((int(key), move))
    return found


def _take_back(loop: dict, st) -> None:
    """Post pending over every success a base move overtook. Called by the gate that records a
    move and after every writer lets go: a gate that finds the writer busy leaves it to that one.
    Best effort, one try for each; the next writer or refresh tries again."""
    from . import config, gh
    tried: set[str] = set()
    try:
        while config.merge_check_on(loop) and (
                left := [(n, m) for n, m in _overtaken(st) if m["id"] not in tried]):
            for number, move in left:
                tried.add(move["id"])
                with _writer(st, number, wait=False) as mine:
                    if mine and (number, move) in _overtaken(st):
                        _post_changed(loop, st, number, move["head"], PENDING,
                                      _moved_summary(move), {}, set(), lambda _msg: None)
    except (Exception, gh.GateBudgetExceeded):  # noqa: S110  as ``mark_pending``
        pass


def _waiting(why: str) -> str:
    """The summary of a check marked pending before the PR is read. A bullet, so a commit status
    reads "Waiting: review queued; …" (#1258), not twice."""
    return f"Waiting.\n\n- {why}; the full check follows once the loop reads this head"


def posted_state(st, number: int, head: str) -> str | None:
    """The state ``merge-check.json`` last recorded posting for this PR at ``head`` (``success``,
    ``pending`` or ``failure``), or None when nothing is recorded for that head."""
    with st.locked():
        memory = st.kv_get(st.dir / FILE, {})
    last = memory.get(str(number)) if isinstance(memory, dict) else None
    if not isinstance(last, dict) or last.get("head") != head:
        return None
    return str(last.get("state") or "")


def has_head(st, number: int, head: str) -> bool:
    """Whether ``merge-check.json`` already holds ``head`` for this PR: the check was decided
    (or marked pending) for it, so nothing new has to be posted on its account."""
    return posted_state(st, number, head) is not None


def mark_pending(loop: dict, st, number: int, head: str, why: str) -> bool:
    """Post ``pending`` for a head nothing has been posted for yet (#1242): a PR entering the loop
    shows the check at once, not after the first refresh. One write, no PR listing, so it is cheap
    enough for a gate; the next ``refresh`` decides the real state and updates the same run.
    Best effort: True only when it wrote."""
    from . import config, gh
    try:
        if not config.merge_check_on(loop) or not head:
            return False
        with _writer(st, number, wait=False) as mine:
            # Not ``mine``: a refresh is posting this PR now, and writes the real state. Only what
            # is known without reading the PR: the next refresh gives the real reasons.
            wrote = mine and not has_head(st, number, head) and _post_changed(
                loop, st, number, head, PENDING, _waiting(why), {}, set(), lambda _msg: None)
        _take_back(loop, st)
        return bool(wrote)
    except (Exception, gh.GateBudgetExceeded):
        # Never changes what the gate decided (shadow review of #1249): the turn is already armed,
        # so a gate budget spent on this extra write must not end the gate as a failure.
        return False


def refresh_new_head(loop: dict, st, number: int, head: str) -> None:
    """A gate declined an event at ``head`` (#1797): post the check for it now, with the reason
    the loop gives, instead of leaving the head without one until the next sweep. Best effort,
    like ``refresh_quietly``; nothing is read or written when the check is off or already holds
    this head, so a redelivered event costs nothing."""
    from . import config, gh
    try:
        if not config.merge_check_on(loop) or has_head(st, number, head):
            return
        refresh_quietly(loop, number)
    except (Exception, gh.GateBudgetExceeded):  # noqa: S110
        pass                   # a gate's spent budget must not turn its decision into a failure


def refresh_quietly(loop: dict, number: int | None = None) -> None:
    """``refresh`` after an event (a verdict, a shadow review, a ruling): best effort, never raises;
    the watchdog's sweep refreshes every open PR anyway."""
    try:
        from . import state as state_mod
        from .util import log
        refresh(loop, state_mod.state_for(loop), only=None if number is None else {number},
                log=log)
    except Exception as exc:              # a check that could not be posted never fails the event
        try:
            from .util import log
            log(f"merge check refresh failed: {type(exc).__name__}: {exc}")
        except Exception:  # noqa: S110  the fallback of the log line itself
            pass
