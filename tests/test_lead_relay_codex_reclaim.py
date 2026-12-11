"""Reclaiming the Codex turn a killed relay run leaves `inProgress`.

Measured 2026-12-11 on a throwaway thread: killing `codex exec` (taskkill /T /F,
as the relay does at RUN_TIMEOUT) leaves its turn `inProgress`; `codex exec
resume` on the same thread then works, but the dead turn stays `inProgress`
even after the new turn completes. Without reclaiming, `ownership` is UNKNOWN
forever and every delivery to codex-lead is held (six times, 2026-10-24 to
2026-12-11), until an operator rebinds codex-lead to a new thread.

The Codex data directory here is a temporary one built to the observed schema
(thread_turns with turn_id, started_at, rollout_byte_offset), never `~/.codex`.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

import lead_relay
import lead_relay_cli
from lead_relay import CLOSED, OPEN, UNKNOWN, Session
from lead_relay_codex import FREE, HELD, CodexBackend

THREAD = "01a26638-0000-7000-8000-000000000001"
WORKSPACE = r"C:\Users\david\.codex\worktrees\review159-successor\agent-swarm"
TOKEN = "tok-Rp8avt3J91hrEUgdYEKN8E8lX1s2KfmI"
LAUNCHED, ENDED = 1_797_011_311.0, 1_797_014_025.0


class Home:
    """A Codex home with one thread and a rollout holding real turn layouts."""

    def __init__(self, root: Path):
        self.root = root
        self.rollout = root / "sessions" / "2026" / "12" / "11" / f"rollout-2026-12-11T10-00-00-{THREAD}.jsonl"
        self.rollout.parent.mkdir(parents=True)
        self.rollout.write_text(json.dumps({"type": "session_meta", "payload": {"id": THREAD}}) + "\n",
                                encoding="utf-8")
        with closing(sqlite3.connect(root / "state_5.sqlite")) as db, db:
            db.execute("CREATE TABLE threads (id TEXT, rollout_path TEXT, cwd TEXT)")
            db.execute("INSERT INTO threads VALUES (?, ?, ?)",
                       (THREAD, "\\\\?\\" + str(self.rollout), "\\\\?\\" + WORKSPACE))
        with closing(sqlite3.connect(root / "thread_history_1.sqlite")) as db, db:
            db.execute("CREATE TABLE thread_turns (thread_id TEXT, turn_id TEXT, status TEXT, "
                       "started_at INTEGER, rollout_byte_offset INTEGER)")
        (root / "thread-writer-locks").mkdir()
        (root / "thread-writer-locks" / f"{THREAD}.lock").write_bytes(b"")

    def turn(self, turn_id, status, started, prompt, *, offset=None, start=None, reply=None, records=None):
        """Append a turn in the real rollout layout (2026-12-11) and its row.

        task_started, a developer message, turn_context, then the user prompt
        (the token sat 3.6 KB in), then an optional assistant reply.
        """
        at = self.rollout.stat().st_size
        if records is None:
            records = [start or {"type": "event_msg", "payload": {
                           "type": "task_started", "turn_id": turn_id,
                           "turn_attribution": {"turn_id": turn_id, "turn_trigger": "exec"}}},
                       message("developer", "x" * 3000),
                       {"type": "turn_context", "payload": {"turn_id": turn_id}}]
            if prompt is not None:
                records.append(message("user", prompt))
            if reply is not None:
                records.append(message("assistant", reply, part="output_text"))
        with open(self.rollout, "a", encoding="utf-8") as fh:
            for record in records:
                fh.write((record if isinstance(record, str) else json.dumps(record)) + "\n")
        with closing(sqlite3.connect(self.root / "thread_history_1.sqlite")) as db, db:
            db.execute("INSERT INTO thread_turns VALUES (?, ?, ?, ?, ?)",
                       (THREAD, turn_id, status, int(started), at if offset is None else offset))
        return at


def message(role, text, part="input_text"):
    return {"type": "response_item", "payload": {"type": "message", "role": role,
                                                 "content": [{"type": part, "text": text}]}}


def backend(home, tmp_path, lock=FREE, reclaimed=True):
    return CodexBackend(home.root, probe=lambda path: lock, app_server=lambda: None,
                        installed=lambda: None, bin_dir=home.root / "bin",
                        environ={"CODEX_HOME": str(home.root)},
                        reclaimed_dir=(tmp_path / "control" / "codex_reclaimed_turns") if reclaimed else None)


def session():
    return Session("codex-lead", "codex", THREAD, WORKSPACE, None, True)


def attempt(**over):
    base = dict(attempt_id="981366fbe7578874", recipient="codex-lead", pid=4242, proc_start="777",
                container="job:Global\\lead-relay-981366fbe7578874", launched_at=LAUNCHED,
                ended_at=ENDED, token=TOKEN)
    base.update(over)
    return base


def gone(members=()):
    """A process table where the run is dead and its job holds `members`."""
    return SimpleNamespace(is_same=lambda pid, start: False, job_members=lambda name: list(members))


def killed_turn(home):
    home.turn("t-done", "completed", LAUNCHED - 3600, "an older wake")
    home.turn("t-killed", "inProgress", LAUNCHED + 2, f"HANDOFF ... reply `ACK #7638 {TOKEN}`")


def markers(tmp_path):
    folder = tmp_path / "control" / "codex_reclaimed_turns"
    return sorted(p.name for p in folder.glob("*.json")) if folder.is_dir() else []


def test_the_turn_a_killed_run_left_is_reclaimed_and_the_session_released(tmp_path):
    home = Home(tmp_path / "codex")
    killed_turn(home)
    b = backend(home, tmp_path)
    assert b.ownership(session()) == UNKNOWN                      # the bug: held forever
    assert lead_relay.proven_idle(b, gone(), session(), attempt()) == CLOSED
    assert markers(tmp_path) == ["t-killed.json"]
    assert b.ownership(session()) == CLOSED                       # later ticks need no proof
    marker = json.loads((tmp_path / "control" / "codex_reclaimed_turns" / "t-killed.json").read_text())
    assert marker["thread"] == THREAD and marker["attempt_id"] == "981366fbe7578874"


def test_nothing_is_written_to_the_codex_data_directory(tmp_path):
    home = Home(tmp_path / "codex")
    killed_turn(home)
    before = {p: p.read_bytes() for p in home.root.rglob("*") if p.is_file()}
    assert lead_relay.proven_idle(backend(home, tmp_path), gone(), session(), attempt()) == CLOSED
    after = {p: p.read_bytes() for p in home.root.rglob("*") if p.is_file()}
    assert after == before


@pytest.mark.parametrize("processes", [
    SimpleNamespace(is_same=lambda pid, start: True, job_members=lambda name: []),   # run alive
    gone(members=[9001]),                                                            # job still has a member
])
def test_a_run_not_proven_gone_reclaims_nothing(tmp_path, processes):
    home = Home(tmp_path / "codex")
    killed_turn(home)
    assert lead_relay.proven_idle(backend(home, tmp_path), processes, session(), attempt()) == UNKNOWN
    assert markers(tmp_path) == []


def test_an_uncontained_run_proves_nothing(tmp_path):
    home = Home(tmp_path / "codex")
    killed_turn(home)
    assert lead_relay.proven_idle(backend(home, tmp_path), gone(), session(),
                                  attempt(container=None)) == UNKNOWN
    assert markers(tmp_path) == []


def test_a_turn_without_the_runs_token_is_not_the_runs(tmp_path):
    home = Home(tmp_path / "codex")
    home.turn("t-other", "inProgress", LAUNCHED + 2, "someone else's prompt")
    assert lead_relay.proven_idle(backend(home, tmp_path), gone(), session(), attempt()) == UNKNOWN
    assert markers(tmp_path) == []


@pytest.mark.parametrize("started", [LAUNCHED - 60, ENDED + 60])
def test_a_turn_outside_the_runs_window_is_not_the_runs(tmp_path, started):
    home = Home(tmp_path / "codex")
    home.turn("t-killed", "inProgress", started, f"ACK #7638 {TOKEN}")
    assert lead_relay.proven_idle(backend(home, tmp_path), gone(), session(), attempt()) == UNKNOWN
    assert markers(tmp_path) == []


def test_all_or_nothing_when_another_turn_is_in_progress(tmp_path):
    home = Home(tmp_path / "codex")
    killed_turn(home)
    home.turn("t-desktop", "inProgress", LAUNCHED + 30, "typed in the desktop app")
    assert lead_relay.proven_idle(backend(home, tmp_path), gone(), session(), attempt()) == UNKNOWN
    assert markers(tmp_path) == []


def test_an_offset_that_does_not_start_the_turn_proves_nothing(tmp_path):
    home = Home(tmp_path / "codex")
    at = home.turn("t-first", "completed", LAUNCHED - 3600, f"ACK #1 {TOKEN}")
    home.turn("t-killed", "inProgress", LAUNCHED + 2, "no token here", offset=at)  # points at another turn
    assert lead_relay.proven_idle(backend(home, tmp_path), gone(), session(), attempt()) == UNKNOWN
    assert markers(tmp_path) == []


def test_a_held_writer_lock_is_open_and_marks_nothing(tmp_path):
    home = Home(tmp_path / "codex")
    killed_turn(home)
    b = backend(home, tmp_path, lock=HELD)
    assert b.reclaim_turns(session(), attempt()) == OPEN
    assert markers(tmp_path) == []


def test_reclaiming_is_off_without_a_marker_folder(tmp_path):
    home = Home(tmp_path / "codex")
    killed_turn(home)
    b = backend(home, tmp_path, reclaimed=False)
    assert lead_relay.proven_idle(b, gone(), session(), attempt()) == UNKNOWN


def test_a_compressed_rollout_cannot_be_checked_and_stays_held(tmp_path):
    home = Home(tmp_path / "codex")
    killed_turn(home)
    home.rollout.rename(home.rollout.with_name(home.rollout.name + ".zst"))
    assert lead_relay.proven_idle(backend(home, tmp_path), gone(), session(), attempt()) == UNKNOWN
    assert markers(tmp_path) == []


def test_a_later_runs_turn_is_busy_again(tmp_path):
    """A marker covers exactly its turn: a new inProgress turn still holds."""
    home = Home(tmp_path / "codex")
    killed_turn(home)
    b = backend(home, tmp_path)
    assert lead_relay.proven_idle(b, gone(), session(), attempt()) == CLOSED
    home.turn("t-next", "inProgress", ENDED + 600, "the next wake, still running")
    assert b.ownership(session()) == UNKNOWN


@pytest.mark.parametrize("name, content", [
    ("t-killed.json", "not json"),
    ("t-killed.json", json.dumps({"thread": "01a26638-0000-7000-8000-00000000ffff", "turn_id": "t-killed"})),
    ("t-killed.json", json.dumps({"thread": THREAD, "turn_id": "t-other"})),
    ("copied.json", json.dumps({"thread": THREAD, "turn_id": "t-killed"})),   # file name isn't the turn
])
def test_a_marker_that_does_not_name_this_turn_counts_for_nothing(tmp_path, name, content):
    home = Home(tmp_path / "codex")
    killed_turn(home)
    folder = tmp_path / "control" / "codex_reclaimed_turns"
    folder.mkdir(parents=True)
    (folder / name).write_text(content, encoding="utf-8")
    assert backend(home, tmp_path).ownership(session()) == UNKNOWN


def test_turn_rows_without_timing_columns_are_never_reclaimed(tmp_path):
    """An older thread_turns layout (no started_at/offset) keeps today's hold."""
    home = Home(tmp_path / "codex")
    with closing(sqlite3.connect(home.root / "thread_history_1.sqlite")) as db, db:
        db.execute("DROP TABLE thread_turns")
        db.execute("CREATE TABLE thread_turns (thread_id TEXT, turn_id TEXT, status TEXT)")
        db.execute("INSERT INTO thread_turns VALUES (?, 't-killed', 'inProgress')", (THREAD,))
    assert lead_relay.proven_idle(backend(home, tmp_path), gone(), session(), attempt()) == UNKNOWN
    assert markers(tmp_path) == []


def _clean_host(monkeypatch):
    """No operator settings anywhere: not in the process env, and not in the
    HKCU\\Environment fallback that both readers use on Windows (#275 review)."""
    import host_settings
    for name in ("CLAUDE_RATE_GUARD_DIR", lead_relay.RELAY_SECRET):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(host_settings, "setting", lambda name: None)
    monkeypatch.setitem(lead_relay.Hub.__init__.__kwdefaults__, "user_environment", lambda name: None)


def test_a_clean_host_really_lacks_what_build_needs(tmp_path, monkeypatch):
    """Witness that `_clean_host` is clean: unstubbed, build() refuses."""
    import lead_chat
    _clean_host(monkeypatch)
    (tmp_path / "control").mkdir()
    with pytest.raises((SystemExit, lead_chat.LeadChatError)):
        lead_relay_cli.build(tmp_path / "control" / "lead_relay.db", tmp_path / "control")
    monkeypatch.setattr(lead_relay_cli, "claude_usage", lambda: (lambda: None, lambda *a: None))
    with pytest.raises(lead_chat.LeadChatError):
        lead_relay_cli.build(tmp_path / "control" / "lead_relay.db", tmp_path / "control")


def test_the_relay_keeps_its_markers_beside_its_database(tmp_path, monkeypatch):
    # build() also builds Claude's guard and the hub client, which need the
    # operator's CLAUDE_RATE_GUARD_DIR and RELAY_HUB_SECRET; this test is only
    # about the Codex wiring, so it runs on a simulated clean host (#275 review).
    _clean_host(monkeypatch)
    monkeypatch.setattr(lead_relay_cli, "claude_usage", lambda: (lambda: None, lambda *a: None))
    monkeypatch.setattr(lead_relay_cli, "Hub", lambda: object())
    (tmp_path / "control").mkdir()
    relay = lead_relay_cli.build(tmp_path / "control" / "lead_relay.db", tmp_path / "control")
    try:
        assert relay.backends["codex"].reclaimed_dir == tmp_path / "control" / "codex_reclaimed_turns"
    finally:
        relay.db.close()


# --- #275 review: the token must come from this turn's own user prompt -----------------


def test_a_foreign_turn_before_the_runs_turn_is_not_reclaimed(tmp_path):
    """Foreign first, relay second: the token in the LATER turn must not count for the first."""
    home = Home(tmp_path / "codex")
    home.turn("t-other", "inProgress", LAUNCHED + 1, "typed in the desktop app")
    home.turn("t-killed", "inProgress", LAUNCHED + 2, f"ACK #7638 {TOKEN}")
    assert lead_relay.proven_idle(backend(home, tmp_path), gone(), session(), attempt()) == UNKNOWN
    assert markers(tmp_path) == []


def test_a_token_only_in_an_assistant_reply_is_not_the_prompt(tmp_path):
    home = Home(tmp_path / "codex")
    home.turn("t-other", "inProgress", LAUNCHED + 2, "an unrelated prompt", reply=f"I saw {TOKEN}")
    assert lead_relay.proven_idle(backend(home, tmp_path), gone(), session(), attempt()) == UNKNOWN
    assert markers(tmp_path) == []


def test_a_turn_with_no_prompt_before_the_next_turn_is_not_the_runs(tmp_path):
    home = Home(tmp_path / "codex")
    home.turn("t-killed", "inProgress", LAUNCHED + 2, None)                     # no user prompt
    home.turn("t-done", "completed", LAUNCHED + 3, f"ACK #7638 {TOKEN}")        # next turn has it
    assert lead_relay.proven_idle(backend(home, tmp_path), gone(), session(), attempt()) == UNKNOWN
    assert markers(tmp_path) == []


@pytest.mark.parametrize("start", [
    {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "t-killed"}},          # no attribution
    {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "t-killed",
                                      "turn_attribution": {"turn_id": "t-elsewhere"}}},       # attribution mismatch
    {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "t-elsewhere",
                                      "turn_attribution": {"turn_id": "t-killed"}}},          # turn_id mismatch
    {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "t-elsewhere",
                                      "turn_attribution": {"turn_id": "t-elsewhere"}}},       # another turn's start
    {"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "t-killed",
                                      "turn_attribution": {"turn_id": "t-killed"}}},          # not a start
    {"type": "response_item", "payload": {"type": "task_started", "turn_id": "t-killed",
                                          "turn_attribution": {"turn_id": "t-killed"}}},      # wrong record type
])
def test_the_offset_must_hold_exactly_this_turns_start_record(tmp_path, start):
    home = Home(tmp_path / "codex")
    home.turn("t-killed", "inProgress", LAUNCHED + 2, f"ACK #7638 {TOKEN}", start=start)
    assert lead_relay.proven_idle(backend(home, tmp_path), gone(), session(), attempt()) == UNKNOWN
    assert markers(tmp_path) == []


@pytest.mark.parametrize("bad", ["{not json", json.dumps(["a", "list"])])
def test_a_malformed_record_before_the_prompt_proves_nothing(tmp_path, bad):
    home = Home(tmp_path / "codex")
    start = {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "t-killed",
                                              "turn_attribution": {"turn_id": "t-killed"}}}
    home.turn("t-killed", "inProgress", LAUNCHED + 2, None,
              records=[start, bad, message("user", f"ACK #7638 {TOKEN}")])
    assert lead_relay.proven_idle(backend(home, tmp_path), gone(), session(), attempt()) == UNKNOWN
    assert markers(tmp_path) == []


def test_a_prompt_cut_off_by_the_window_proves_nothing(tmp_path, monkeypatch):
    import lead_relay_codex
    home = Home(tmp_path / "codex")
    at = home.turn("t-killed", "inProgress", LAUNCHED + 2, f"ACK #7638 {TOKEN}")
    size = home.rollout.stat().st_size - at
    monkeypatch.setattr(lead_relay_codex, "TURN_PROMPT_WINDOW", size - 2)      # ends mid-prompt
    assert lead_relay.proven_idle(backend(home, tmp_path), gone(), session(), attempt()) == UNKNOWN
    monkeypatch.setattr(lead_relay_codex, "TURN_PROMPT_WINDOW", size)
    assert lead_relay.proven_idle(backend(home, tmp_path), gone(), session(), attempt()) == CLOSED


def test_a_token_outside_the_prompts_input_text_parts_does_not_count(tmp_path):
    home = Home(tmp_path / "codex")
    start = {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "t-other",
                                              "turn_attribution": {"turn_id": "t-other"}}}
    home.turn("t-other", "inProgress", LAUNCHED + 2, None,
              records=[start, message("user", f"attached file mentions {TOKEN}", part="input_file")])
    assert lead_relay.proven_idle(backend(home, tmp_path), gone(), session(), attempt()) == UNKNOWN
    assert markers(tmp_path) == []
