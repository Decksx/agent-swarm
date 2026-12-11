"""The Codex lead's backend for the wake-up relay: the CLOSED path (#113).

The contract is `docs/design/113-codex-ownership.md` (approved at b9f9f17).
Section numbers below refer to it. Only the headless `codex exec resume` path
is here. The OPEN-path queue stays disabled: no safe attachment to the
desktop-owned thread was shown (#120, comment 6274464189), so an OPEN Codex
lead gets today's notice-only live path and nothing in this module submits
work into an open thread.

Everything read here is Codex's internal storage, not a public API. Anything
unexpected is UNKNOWN, which holds the delivery. Nothing here ever writes to
the Codex data directory: no lock file is removed and no turn row is changed
to make a thread look idle (§2).

A turn the relay itself killed is the one exception to "inProgress is busy".
Killing `codex exec` leaves its turn `inProgress` forever, even after the thread
is resumed and a later turn completes (measured 2026-12-11), so the relay held
codex-lead until an operator rebound it to a new thread, six times. After the
relay has proven the run and its whole job gone, `reclaim_turns` ties each
leftover `inProgress` turn to that run (started inside its window, and the
run's one-time ACK token is in that turn's own first user prompt) and records the turn in
a marker file in the relay's control directory, never in Codex's. `ownership`
then skips marked turns, and the next delivery resumes the same thread.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import sqlite3
import subprocess
import time
from contextlib import closing
from pathlib import Path
from typing import Callable, Optional

from lead_relay_backends import CLOSED, OPEN, UNKNOWN, Session

UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
THREAD_COLUMNS = {"id", "rollout_path", "cwd"}
TURN_COLUMNS = {"thread_id", "status"}
# Every turn status observed on 2026-10-19. Anything else is a layout we
# don't know, and an unknown layout is not proof of idle (§2).
TURN_STATUSES = {"inProgress", "completed", "failed", "interrupted"}
HELD, FREE = "held", "free"
# How far into a turn's rollout its prompt (and so the ACK token) may sit. The
# token was 3.6 KB after the turn's offset in the 2026-12-11 orphan.
TURN_PROMPT_WINDOW = 256 * 1024
# Clock slack between the relay's launch/end times and Codex's turn timestamps.
TURN_WINDOW_SLACK = 5.0
log = logging.getLogger("lead_relay")


def probe_lock(path: Path) -> str:
    """HELD if another process holds the thread's writer lock, else FREE.

    A non-blocking lock attempt, released before returning: this never keeps
    the lock across a return, let alone across a spawn (§2). A crashed writer
    leaves the file behind but the OS drops its lock, so the probe, unlike a
    file-existence check, does not mistake a stale file for an open thread.
    Any other failure raises, and the caller answers UNKNOWN.
    """
    if not path.exists():
        return FREE
    fd = os.open(path, os.O_RDONLY)
    try:
        if os.name == "nt":
            import msvcrt
            try:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                if exc.errno in (13, 36):   # EACCES, EDEADLOCK: held by another process
                    return HELD
                raise
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            try:
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return HELD
            fcntl.flock(fd, fcntl.LOCK_UN)
        return FREE
    finally:
        os.close(fd)


def _read_only(db: Path):
    """A read-only connection that is CLOSED on exit. (`with sqlite3.connect()`
    alone only commits; it would leave a handle open on Codex's database.)"""
    if not db.is_file():
        raise FileNotFoundError(db)
    return closing(sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True, timeout=2))


def _columns(conn: sqlite3.Connection, table: str) -> set:
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def _plain(path: str) -> str:
    """Codex stores Windows paths in extended-length form (`\\\\?\\C:\\...`)."""
    return path[4:] if path.startswith("\\\\?\\") else path


def _same_path(a: str, b: str) -> bool:
    norm = lambda p: os.path.normcase(os.path.normpath(_plain(p)))  # noqa: E731
    return norm(a) == norm(b)


# The desktop app's own CLI. Until 2026-11 it ran from
# %LOCALAPPDATA%\OpenAI\Codex\bin\<hash>\codex.exe. The Store (MSIX) build
# 26.1123 runs it from its package, WindowsApps\OpenAI.Codex_<version>\app\resources.
# The VS Code extension's app-server is not the desktop app and does not match.
DESKTOP_CODEX = re.compile(
    r"\\OpenAI\\Codex\\bin\\[^\\]+\\codex\.exe$"
    r"|\\WindowsApps\\OpenAI\.Codex_[^\\]+\\app\\resources\\codex\.exe$", re.IGNORECASE)


def is_desktop_codex(path: Optional[str]) -> bool:
    return bool(path) and DESKTOP_CODEX.search(_plain(path)) is not None


def _powershell(script: str) -> str:
    if os.name != "nt":
        return ""
    try:
        return subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                              capture_output=True, text=True, timeout=15, check=False).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def desktop_app_server() -> Optional[str]:
    """The ExecutablePath of a running desktop `codex.exe app-server`, if any."""
    out = _powershell("Get-CimInstance Win32_Process -Filter \"Name='codex.exe'\" | Where-Object "
                      "{ $_.CommandLine -match ' app-server' } | ForEach-Object { $_.ExecutablePath }")
    return next((p for p in (line.strip() for line in out.splitlines()) if is_desktop_codex(p)), None)


def installed_desktop_cli() -> Optional[str]:
    """The installed Store app's CLI, used when the app is not running."""
    location = _powershell("Get-AppxPackage -Name OpenAI.Codex | Sort-Object Version | "
                           "Select-Object -Last 1 -ExpandProperty InstallLocation").strip()
    if not location:
        return None
    exe = str(Path(location) / "app" / "resources" / "codex.exe")
    return exe if is_desktop_codex(exe) and Path(exe).is_file() else None


class CodexBackend:
    """`codex exec resume`, with ownership from the thread's writer lock (§2)."""

    name = "codex"
    # §2: `_hold_reason` asks every tick. Re-probe a held delivery at most this
    # often; only OPEN and UNKNOWN answers are reused, never CLOSED.
    probe_interval = 60.0

    def __init__(self, codex_home: Optional[Path] = None, *,
                 probe: Callable[[Path], str] = probe_lock,
                 app_server: Callable[[], Optional[str]] = desktop_app_server,
                 installed: Callable[[], Optional[str]] = installed_desktop_cli,
                 bin_dir: Optional[Path] = None, environ=None,
                 reclaimed_dir: Optional[Path] = None):
        self.pinned = Path(codex_home) if codex_home else None
        self.environ = os.environ if environ is None else environ
        self.probe = probe
        self.app_server = app_server
        self.installed = installed
        self.bin_dir = bin_dir or Path(os.environ.get("LOCALAPPDATA", "")) / "OpenAI" / "Codex" / "bin"
        # Markers for turns of runs the relay killed (`reclaim_turns`). None
        # turns reclaiming off: every inProgress turn is busy, as before.
        self.reclaimed_dir = Path(reclaimed_dir) if reclaimed_dir else None

    @property
    def home(self) -> Path:
        """The Codex data directory the woken child will use.

        The child inherits the relay's environment (`child_environment` keeps
        CODEX_HOME), so this reads the same variable, at every call. A pinned
        directory that differs from it would let the probe judge one thread
        history while the child resumes another: that raises, so ownership is
        UNKNOWN and the pre-spawn check holds (Codex, #122 at 1797d4e).
        """
        chosen = self.environ.get("CODEX_HOME")
        child = Path(chosen).expanduser() if chosen else Path.home() / ".codex"
        if self.pinned is not None and not _same_path(str(self.pinned), str(child)):
            raise LookupError(f"Codex home {self.pinned} is not the child's {child}")
        return child

    # --- §2 ownership

    def ownership(self, session: Session) -> str:
        try:
            thread = session.session_id.lower()
            if not UUID.fullmatch(thread) or not self.home.is_dir():
                return UNKNOWN
            if self._rollout(session) is None:
                return UNKNOWN
            if self.probe(self.home / "thread-writer-locks" / f"{thread}.lock") == HELD:
                return OPEN
            return UNKNOWN if self._turn_in_progress(thread) else CLOSED
        except Exception:  # noqa: BLE001 -- unreadable is not idle (§2)
            return UNKNOWN

    def _rollout(self, session: Session) -> Optional[Path]:
        """The thread's rollout, after checking the binding it records.

        The `threads` row must name this thread, its workspace must be the
        registered one, and its rollout must exist. A workspace that differs
        is not "unchanged" (§4), so it is UNKNOWN rather than a launch.
        """
        thread = session.session_id.lower()
        with _read_only(self.home / "state_5.sqlite") as conn:
            if not THREAD_COLUMNS <= _columns(conn, "threads"):
                return None
            row = conn.execute("SELECT rollout_path, cwd FROM threads WHERE lower(id) = ?",
                               (thread,)).fetchone()
        if row is None or not row[0] or not row[1] or not _same_path(row[1], session.workspace):
            return None
        rollout = Path(_plain(row[0]))
        if thread not in rollout.name.lower():
            return None
        if not rollout.is_file():
            # Codex compresses a quiet thread's rollout in place to `<name>.jsonl.zst` and keeps
            # the `.jsonl` path in its threads row (seen 2026-12-04: codex-lead was held as
            # session-busy-or-unknown). The compressed file is the same rollout, so it confirms
            # the binding; transcript_mentions already treats `.zst` as "no evidence".
            packed = rollout.with_name(rollout.name + ".zst")
            if not packed.is_file():
                return None
            rollout = packed
        return rollout

    def _turn_in_progress(self, thread: str) -> bool:
        """A turn row still `inProgress`, other than one `reclaim_turns` marked.
        Raises when the table is not as expected, including any status outside
        TURN_STATUSES."""
        return bool(self._live_turns(thread))

    def _live_turns(self, thread: str) -> list:
        """(turn_id, started_at, rollout_byte_offset) of each unmarked inProgress turn."""
        with _read_only(self.home / "thread_history_1.sqlite") as conn:
            columns = _columns(conn, "thread_turns")
            if not TURN_COLUMNS <= columns:
                raise LookupError("thread_turns schema changed")
            extra = ("turn_id, started_at, rollout_byte_offset"
                     if {"turn_id", "started_at", "rollout_byte_offset"} <= columns else "NULL, NULL, NULL")
            rows = conn.execute(f"SELECT status, {extra} FROM thread_turns WHERE lower(thread_id) = ?",
                                (thread,)).fetchall()
        unknown = [r[0] for r in rows if not isinstance(r[0], str) or r[0] not in TURN_STATUSES]
        if unknown:
            raise LookupError(f"unknown turn status {unknown[0]!r}")
        marked = self._marked(thread)
        return [tuple(r[1:]) for r in rows if r[0] == "inProgress" and r[1] not in marked]

    def _marked(self, thread: str) -> set:
        """Turn ids reclaimed for this thread. A marker that can't be read, or
        names another thread, counts for nothing (so its turn stays busy)."""
        if self.reclaimed_dir is None or not self.reclaimed_dir.is_dir():
            return set()
        found = set()
        for path in self.reclaimed_dir.glob("*.json"):
            try:
                marker = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(marker, dict) and marker.get("thread") == thread and \
                    path.stem == marker.get("turn_id"):
                found.add(marker["turn_id"])
        return found

    def reclaim_turns(self, session: Session, attempt) -> str:
        """Mark the inProgress turns `attempt` left behind, then answer afresh.

        Only for the relay's release check, after `run_proven_gone` has shown
        the run and everything in its kill-on-close job is gone. Every
        unmarked inProgress turn on the thread must be this run's: started
        between its launch and its end, with the run's ACK token in the
        turn's own first user prompt (`_turn_prompt_has`). If any turn fails that, or the writer lock is held,
        or the rollout can't be read, nothing is marked and the answer is
        UNKNOWN or OPEN, exactly as before.
        """
        if self.reclaimed_dir is None:
            return UNKNOWN
        try:
            thread = session.session_id.lower()
            rollout = self._rollout(session)
            if rollout is None or rollout.suffix != ".jsonl":
                return UNKNOWN   # missing or compressed: the token can't be checked
            if self.probe(self.home / "thread-writer-locks" / f"{thread}.lock") == HELD:
                return OPEN
            start = float(attempt["launched_at"])
            end = float(attempt["ended_at"] or time.time())
            token = str(attempt["token"] or "")
            live = self._live_turns(thread)
            if not live or not token:
                return self.ownership(session)
            for turn_id, started, offset in live:
                if not turn_id or started is None or offset is None:
                    return UNKNOWN
                if not start - TURN_WINDOW_SLACK <= float(started) <= end + TURN_WINDOW_SLACK:
                    return UNKNOWN
                if not _turn_prompt_has(rollout, int(offset), str(turn_id), token):
                    return UNKNOWN
            self.reclaimed_dir.mkdir(parents=True, exist_ok=True)
            for turn_id, started, _ in live:
                marker = {"thread": thread, "turn_id": str(turn_id), "started_at": started,
                          "attempt_id": attempt["attempt_id"], "recorded_at": time.time()}
                path = self.reclaimed_dir / f"{turn_id}.json"
                tmp = path.with_name(path.name + ".tmp")
                tmp.write_text(json.dumps(marker), encoding="utf-8")
                os.replace(tmp, path)
            log.warning("%s: reclaimed %s's turn(s) %s on thread %s after its run was proven gone",
                        attempt["attempt_id"], attempt["recipient"],
                        ", ".join(str(t[0]) for t in live), thread)
        except Exception:  # noqa: BLE001 -- unreadable is not idle (§2)
            return UNKNOWN
        return self.ownership(session)

    # --- §4 launch

    def cli(self, session: Session) -> str:
        """Resolved at spawn, never cached: the CLI's folder moves on every app update.

        Registered, then the running desktop app's, then the installed Store
        app's, then the newest legacy bin\\<hash> copy (stale once the Store
        build is installed, so it comes last).
        """
        if session.cli and Path(session.cli).is_file():
            return session.cli
        running = self.app_server()
        if running and Path(running).is_file():
            return running
        packaged = self.installed()
        if packaged and Path(packaged).is_file():
            return packaged
        found = sorted(self.bin_dir.glob("*/codex.exe"), key=lambda p: p.stat().st_mtime)
        if found:
            return str(found[-1])
        raise FileNotFoundError("no Codex CLI: none registered, running or installed")

    def command(self, session: Session) -> list[str]:
        """The prompt is not here: it goes on stdin (`-`), out of argv (§4).

        `--skip-git-repo-check` skips only `codex exec`'s refusal to start
        outside a Git checkout. The lead's thread is bound to a non-Git
        import folder, which `_rollout` has just matched to the registration;
        sandbox, approval policy and model stay as configured, and no bypass
        flag is passed (codex-lead's decision, #122 at 1797d4e).
        """
        self.home   # raises on a probe/child home mismatch: a hold, not a launch
        return [self.cli(session), "exec", "resume", "--json", "--skip-git-repo-check",
                session.session_id, "-"]

    def transcript_mentions(self, session: Session, token: str) -> Optional[bool]:
        try:
            rollout = self._rollout(session)
            if rollout is None or rollout.suffix != ".jsonl":
                return None   # missing, or compressed (.jsonl.zst): no evidence
            with open(rollout, encoding="utf-8", errors="replace") as handle:
                return any(token in line for line in handle)
        except Exception:  # noqa: BLE001 -- evidence only; never decides anything
            return None


def _turn_prompt_has(rollout: Path, offset: int, turn_id: str, token: str) -> bool:
    """The rollout at `offset` starts exactly this turn, and the turn's own
    first user prompt holds `token`.

    Records are parsed, not searched: the first must be the `task_started`
    event naming `turn_id`; the answer comes from the first user `message`
    after it, and only from its `input_text` parts. A later `task_started`
    (the next turn) before any user prompt, a malformed record, or running
    off the end of the window is False. A raw substring search was not
    enough: it found the token in a LATER turn's prompt, or in an assistant
    or tool record, and reclaimed a turn the run never owned (#275 review).
    """
    with open(rollout, "rb") as handle:
        handle.seek(offset)
        chunk = handle.read(TURN_PROMPT_WINDOW)
    lines = chunk.split(b"\n")
    if not chunk.endswith(b"\n"):
        lines = lines[:-1]          # a record cut off by the window is not evidence
    records = (line for line in lines if line.strip())
    try:
        first = json.loads(next(records))
    except (StopIteration, ValueError):
        return False
    if not _starts_turn(first, turn_id):
        return False
    for raw in records:
        try:
            record = json.loads(raw)
        except ValueError:
            return False
        if not isinstance(record, dict):
            return False
        payload = record.get("payload")
        if not isinstance(payload, dict):
            continue
        if record.get("type") == "event_msg" and payload.get("type") == "task_started":
            return False            # the next turn began: this one has no prompt in reach
        if record.get("type") == "response_item" and payload.get("type") == "message" \
                and payload.get("role") == "user":
            parts = payload.get("content")
            return isinstance(parts, list) and any(
                isinstance(part, dict) and part.get("type") == "input_text"
                and isinstance(part.get("text"), str) and token in part["text"] for part in parts)
    return False


def _starts_turn(record, turn_id: str) -> bool:
    """The `task_started` event of exactly `turn_id` (layout observed 2026-12-11)."""
    if not isinstance(record, dict) or record.get("type") != "event_msg":
        return False
    payload = record.get("payload")
    if not isinstance(payload, dict) or payload.get("type") != "task_started":
        return False
    attribution = payload.get("turn_attribution")
    return payload.get("turn_id") == turn_id and isinstance(attribution, dict) \
        and attribution.get("turn_id") == turn_id


# --- §5 a local duration guard for Codex runs ------------------------------------


def _finite(value) -> bool:
    """A real number: not a bool, NaN or infinity (JSON accepts `NaN`)."""
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def codex_usage(path: Path, *, budget_seconds: float, window_seconds: float = 5 * 3600,
                now: Callable[[], float] = time.time):
    """(check, record) over a small JSON file of (start, elapsed) runs.

    A local budget only: it bounds how much headless Codex time the relay
    starts in a window. It says nothing about the Codex account's own quota.
    An unreadable file raises from `check`, which the relay treats as
    `guard-unavailable` (fail closed), and from `record`, which it retries.
    """
    for value in (budget_seconds, window_seconds):
        if not _finite(value) or value <= 0:
            raise ValueError(f"budget and window must be positive, finite numbers: {value!r}")

    def load() -> list:
        """The runs, or ValueError. Corrupt usage is not unused budget."""
        if not path.exists():
            return []
        runs = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(runs, list) or not all(
                isinstance(run, list) and len(run) == 2 and all(_finite(v) and v >= 0 for v in run)
                for run in runs):
            raise ValueError(f"{path} holds a malformed run")
        return runs

    def check() -> Optional[str]:
        cutoff = now() - window_seconds
        used = sum(float(run[1]) for run in load() if float(run[0]) + float(run[1]) > cutoff)
        return "codex-budget" if used >= budget_seconds else None

    def record(start: float, elapsed: float) -> None:
        if not (_finite(start) and _finite(elapsed) and start >= 0 and elapsed >= 0):
            raise ValueError(f"not a run: {start!r}, {elapsed!r}")
        cutoff = now() - window_seconds   # load() raises first: the file is kept
        runs = [run for run in load() if float(run[0]) + float(run[1]) > cutoff]
        runs.append([float(start), float(elapsed)])
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(runs), encoding="utf-8")
        os.replace(tmp, path)

    return check, record
