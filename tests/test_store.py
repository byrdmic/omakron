"""Run claims are transactional, revisions are immutable, and nothing is replayed."""

from __future__ import annotations

import datetime as dt
import sqlite3
from pathlib import Path

import pytest

from omakron import history
from omakron.store import Store, StoreError, parse_utc, utc_now


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "t.db")
    yield s
    s.close()


@pytest.fixture
def routine(store, tmp_path):
    return store.create_routine(
        name="Summary",
        prompt="Summarize the folder.",
        model="claude-sonnet-5",
        cwd=str(tmp_path / "work"),
    )


def test_new_routine_is_paused_manual_revision_one(routine):
    assert routine.revision == 1
    assert routine.enabled is False
    assert routine.schedule_kind == "manual"
    assert routine.cron is None and routine.timezone is None


def test_manual_routine_rejects_cron_fields(store):
    with pytest.raises(StoreError):
        store.create_routine(
            name="x", prompt="y", model="m", cwd="/", cron="* * * * *", timezone="UTC"
        )
    with pytest.raises(StoreError, match="cron schedule"):
        store.create_routine(name="x", prompt="y", model="m", cwd="/", schedule_kind="cron")


def test_enqueue_is_idempotent_per_key(store, routine):
    first, created = store.enqueue_run(
        routine, trigger="manual", idempotency_key="k1", deadline_s=10
    )
    again, created_again = store.enqueue_run(
        routine, trigger="manual", idempotency_key="k1", deadline_s=10
    )
    assert created and not created_again
    assert again.id == first.id
    assert first.routine_snapshot["prompt"] == "Summarize the folder."
    assert first.routine_snapshot["revision"] == 1
    assert len(store.list_runs()) == 1


def test_list_runs_pages_newest_first_and_counts(store, routine):
    ids = [
        store.enqueue_run(routine, trigger="manual", idempotency_key=f"k{i}", deadline_s=10)[0].id
        for i in range(7)
    ]
    newest_first = list(reversed(ids))
    assert [r.id for r in store.list_runs(limit=5)] == newest_first[:5]
    assert [r.id for r in store.list_runs(limit=5, offset=5)] == newest_first[5:]
    assert store.list_runs(limit=5, offset=7) == []
    assert store.count_runs() == 7
    assert store.count_runs(routine_id=routine.id) == 7
    assert store.count_runs(routine_id="missing") == 0


def test_claim_is_exclusive_and_global_concurrency_is_one(store, routine):
    a, _ = store.enqueue_run(routine, trigger="manual", idempotency_key="a", deadline_s=10)
    b, _ = store.enqueue_run(routine, trigger="manual", idempotency_key="b", deadline_s=10)
    claimed = store.claim_next("w1")
    assert claimed.id == a.id and claimed.status == "claimed" and claimed.worker == "w1"
    assert store.claim_next("w2") is None, "a second claim must wait for the active run"
    store.finish_run(a.id, status="failed", problems=["x"])
    assert store.claim_next("w2").id == b.id


def test_stale_queued_run_is_skipped_not_started(store, routine):
    run, _ = store.enqueue_run(routine, trigger="manual", idempotency_key=None, deadline_s=10)
    old = "2020-01-01T00:00:00.000Z"
    store.conn.execute("UPDATE runs SET enqueued_at = ? WHERE id = ?", (old, run.id))
    assert store.claim_next("w") is None
    skipped = store.get_run(run.id)
    assert skipped.status == "skipped"
    assert skipped.problems == ["waited longer than the 14400 s limit (queue_max_wait_s)"]


def test_wait_limit_is_the_one_the_store_was_opened_with(tmp_path):
    store = Store(tmp_path / "limit.db", queue_max_wait_s=60)
    routine = store.create_routine(name="x", prompt="y", model="m", cwd="/")
    stale, _ = store.enqueue_run(routine, trigger="manual", idempotency_key=None, deadline_s=10)
    fresh, _ = store.enqueue_run(routine, trigger="manual", idempotency_key=None, deadline_s=10)
    old = (parse_utc(utc_now()) - dt.timedelta(seconds=90)).isoformat()
    store.conn.execute("UPDATE runs SET enqueued_at = ? WHERE id = ?", (old, stale.id))
    assert store.claim_next("w").id == fresh.id
    assert store.get_run(stale.id).problems == [
        "waited longer than the 60 s limit (queue_max_wait_s)"
    ]
    store.close()


def test_priority_routine_is_claimed_before_older_waiting_runs(tmp_path):
    store = Store(tmp_path / "priority.db", priority_routines=["urgent"])
    kwargs = {"prompt": "y", "model": "m", "cwd": "/"}
    busy = store.create_routine(name="Busy", **kwargs)
    plain = store.create_routine(name="Plain", **kwargs)
    urgent = store.create_routine(name="Urgent", routine_id="urgent", **kwargs)
    queue = {"trigger": "manual", "idempotency_key": None, "deadline_s": 10}
    active, _ = store.enqueue_run(busy, **queue)
    assert store.claim_next("w").id == active.id
    older, _ = store.enqueue_run(plain, **queue)
    newer, _ = store.enqueue_run(plain, **queue)
    last, _ = store.enqueue_run(urgent, **queue)
    assert store.claim_next("w") is None, "a priority run still waits for the active run"
    order = []
    for _ in range(3):
        store.finish_run(active.id, status="succeeded", problems=[])
        active = store.claim_next("w")
        order.append(active.id)
    assert order == [last.id, older.id, newer.id]
    store.close()


def test_side_routines_run_beside_the_main_lane_and_one_at_a_time(tmp_path):
    store = Store(tmp_path / "side.db", side_routines=["triage", "other-side"])
    kwargs = {"prompt": "y", "model": "m", "cwd": "/"}
    coder = store.create_routine(name="Coder", **kwargs)
    triage = store.create_routine(name="Triage", routine_id="triage", **kwargs)
    other = store.create_routine(name="Other side", routine_id="other-side", **kwargs)
    queue = {"trigger": "manual", "idempotency_key": None, "deadline_s": 10}
    main, _ = store.enqueue_run(coder, **queue)
    first, _ = store.enqueue_run(triage, **queue)
    second, _ = store.enqueue_run(other, **queue)
    assert store.claim_next("main").id == main.id, "the main lane never takes a side run"
    assert store.claim_next("main") is None
    assert store.claim_next("side", side=True).id == first.id, "a side run passes the main run"
    assert store.claim_next("side", side=True) is None, "the side lane runs one at a time"
    assert [run.id for run in store.active_runs()] == [main.id, first.id]
    store.finish_run(first.id, status="succeeded", problems=[])
    assert store.claim_next("side", side=True).id == second.id
    store.close()


def test_a_routine_that_changes_lane_never_overlaps_itself(tmp_path):
    store = Store(tmp_path / "moved.db")
    routine = store.create_routine(name="Moved", routine_id="moved", prompt="y", model="m", cwd="/")
    queue = {"trigger": "manual", "idempotency_key": None, "deadline_s": 10}
    running, _ = store.enqueue_run(routine, **queue)
    waiting, _ = store.enqueue_run(routine, **queue)
    assert store.claim_next("main").id == running.id
    store.side_routines = ["moved"]
    assert store.claim_next("side", side=True) is None, "its earlier run is still active"
    store.finish_run(running.id, status="succeeded", problems=[])
    assert store.claim_next("side", side=True).id == waiting.id
    store.close()


def test_finish_requires_an_open_run_and_a_terminal_status(store, routine):
    run, _ = store.enqueue_run(routine, trigger="manual", idempotency_key=None, deadline_s=10)
    with pytest.raises(StoreError):
        store.finish_run(run.id, status="running", problems=[])
    store.finish_run(run.id, status="succeeded", problems=[], result_text="done")
    with pytest.raises(StoreError):
        store.finish_run(run.id, status="failed", problems=["late"])
    assert store.get_run(run.id).status == "succeeded"


def test_cancel_queued_ends_now_cancel_running_only_flags(store, routine):
    queued, _ = store.enqueue_run(routine, trigger="manual", idempotency_key="q", deadline_s=10)
    running, _ = store.enqueue_run(routine, trigger="manual", idempotency_key="r", deadline_s=10)
    store.claim_next("w")  # claims `queued` (oldest) -- so make the other the queued one
    assert store.request_cancel(running.id).status == "canceled"
    flagged = store.request_cancel(queued.id)
    assert flagged.status == "claimed" and flagged.cancel_requested
    assert store.cancel_requested(queued.id)
    store.finish_run(queued.id, status="canceled", problems=["canceled by user"])
    with pytest.raises(StoreError, match="already ended"):
        store.request_cancel(queued.id)


def test_reconcile_marks_other_workers_runs_interrupted_without_replay(store, routine):
    run, _ = store.enqueue_run(routine, trigger="manual", idempotency_key=None, deadline_s=10)
    store.claim_next("old-worker")
    store.mark_running(run.id, pid=4242, pgid=4242, proc_start="99", output_dir="/x")
    interrupted = store.reconcile("new-worker")
    assert [r.id for r in interrupted] == [run.id]
    assert interrupted[0].pid == 4242
    after = store.get_run(run.id)
    assert after.status == "interrupted"
    assert "not replayed" in after.problems[0]
    assert store.claim_next("new-worker") is None, "an interrupted run never re-enters the queue"


def test_reconcile_leaves_own_runs_alone(store, routine):
    run, _ = store.enqueue_run(routine, trigger="manual", idempotency_key=None, deadline_s=10)
    store.claim_next("me")
    assert store.reconcile("me") == []
    assert store.get_run(run.id).status == "claimed"


def test_v2_upgrade_adds_the_execution_columns_and_drops_the_triage_ones(tmp_path):
    path = tmp_path / "v2.db"
    with sqlite3.connect(path) as connection:
        connection.executescript((Path(__file__).parent / "fixtures/schema-v2.sql").read_text())
        connection.execute("INSERT INTO schema_meta VALUES('schema_version','2')")
        connection.execute(
            "INSERT INTO routines(id,revision,name,prompt,model,cwd,schedule_kind,"
            "parameter_kind,created_at,updated_at)"
            " VALUES('r',1,'n','p','fake','/','manual','linear_issue','2026','2026')"
        )
    store = Store(path)
    routine = store.get_routine("r")
    assert routine.tools == "default" and routine.permission_mode == "bypassPermissions"
    assert routine.env_passthrough == [] and routine.mcp_config is None
    columns = {row[1] for row in store.conn.execute("PRAGMA table_info(routines)")}
    assert "parameter_kind" not in columns
    run_columns = {row[1] for row in store.conn.execute("PRAGMA table_info(runs)")}
    assert {"parameter", "input_snapshot", "input_sha256", "report"}.isdisjoint(run_columns)
    assert "result_text" in run_columns
    assert next(tmp_path.glob("*.v2-*.backup")).is_file()
    assert "source" in columns and routine.source is None
    store.close()


def test_v3_upgrade_adds_the_source_column_and_keeps_execution_choices(tmp_path):
    path = tmp_path / "v3.db"
    with sqlite3.connect(path) as connection:
        connection.executescript((Path(__file__).parent / "fixtures/schema-v3.sql").read_text())
        connection.execute("INSERT INTO schema_meta VALUES('schema_version','3')")
        connection.execute(
            "INSERT INTO routines(id,revision,name,prompt,model,cwd,schedule_kind,"
            "tools,permission_mode,created_at,updated_at)"
            " VALUES('r',1,'n','p','fake','/','manual','Read,Edit','plan','2026','2026')"
        )
    store = Store(path)
    routine = store.get_routine("r")
    assert routine.source is None and routine.tools == "Read,Edit"
    assert routine.permission_mode == "plan" and routine.prompt == "p"
    assert (
        store.conn.execute("SELECT value FROM schema_meta WHERE key='schema_version'").fetchone()[0]
        == "5"
    )
    assert next(tmp_path.glob("*.v3-*.backup")).is_file()
    store.close()


@pytest.mark.parametrize("version", [1, 2, 3, 4])
def test_upgrade_to_v5_leaves_old_runs_without_a_claude_version(tmp_path, version):
    path = tmp_path / "old.db"
    fixture = Path(__file__).parent / f"fixtures/schema-v{version}.sql"
    with sqlite3.connect(path) as connection:
        connection.executescript(fixture.read_text())
        connection.execute("INSERT INTO schema_meta VALUES('schema_version',?)", (str(version),))
        connection.execute(
            "INSERT INTO routines(id,revision,name,prompt,model,cwd,schedule_kind,"
            "created_at,updated_at) VALUES('r',1,'n','p','fake','/','manual','2026','2026')"
        )
        connection.execute(
            "INSERT INTO runs(id,routine_id,routine_revision,trigger,routine_snapshot,status,"
            "enqueued_at,deadline_s,requested_model,resolved_model)"
            " VALUES('old','r',1,'manual','{\"name\":\"n\"}','succeeded','2026',10,'fake','fake-1')"
        )
    store = Store(path)
    version_row = store.conn.execute("SELECT value FROM schema_meta WHERE key='schema_version'")
    assert version_row.fetchone()[0] == "5"
    old = store.get_run("old")
    assert old.resolved_model == "fake-1"
    assert old.to_dict()["claude_version"] is None
    assert history.summary(old)["claude_version"] is None
    assert "- Claude Code: n/a" in history.render_log(old, None, None)
    new, _ = store.enqueue_run(
        store.get_routine("r"), trigger="manual", idempotency_key=None, deadline_s=10
    )
    store.finish_run(new.id, status="succeeded", problems=[], claude_version="9.8.7")
    store.close()

    backup = next(tmp_path.glob(f"*.v{version}-*.backup"))
    with sqlite3.connect(backup) as connection:
        columns = {row[1] for row in connection.execute("PRAGMA table_info(runs)")}
    assert "claude_version" not in columns

    reopened = Store(path)
    assert reopened.get_run(new.id).claude_version == "9.8.7"
    assert reopened.get_run("old").claude_version is None
    reopened.close()


def test_source_is_saved_snapshotted_and_the_sent_prompt_is_recorded(store, tmp_path):
    routine = store.create_routine(
        name="Triage",
        prompt="Body as of import.",
        model="claude-sonnet-5",
        cwd=str(tmp_path),
        source=str(tmp_path / "skill"),
    )
    assert routine.source == str(tmp_path / "skill")
    run, _ = store.enqueue_run(routine, trigger="manual", idempotency_key=None, deadline_s=10)
    assert run.routine_snapshot["source"] == str(tmp_path / "skill")
    with pytest.raises(StoreError, match="not claimed"):
        store.set_snapshot_prompt(run.id, "Body at launch.", source_sha256="abc")
    claimed = store.claim_next("w1")
    assert claimed is not None and claimed.id == run.id
    store.set_snapshot_prompt(run.id, "Body at launch.", source_sha256="abc")
    snapshot = store.get_run(run.id).routine_snapshot
    assert snapshot["prompt"] == "Body at launch." and snapshot["source_sha256"] == "abc"
    assert store.get_routine(routine.id).prompt == "Body as of import."
    changed = store.update_routine(
        routine.id, routine.revision, dict(routine.to_dict(), source=None)
    )
    assert changed.source is None
    assert store.get_run(run.id).routine_snapshot["source"] == str(tmp_path / "skill")


def test_execution_choices_are_saved_and_snapshotted(store, tmp_path):
    routine = store.create_routine(
        name="Coder",
        prompt="Implement the ready card.",
        model="claude-sonnet-5",
        cwd=str(tmp_path),
        tools="Bash,Edit,Read",
        permission_mode="acceptEdits",
        env_passthrough=["GH_TOKEN"],
    )
    run, _ = store.enqueue_run(routine, trigger="manual", idempotency_key=None, deadline_s=10)
    snapshot = run.routine_snapshot
    assert snapshot["tools"] == "Bash,Edit,Read"
    assert snapshot["permission_mode"] == "acceptEdits"
    assert snapshot["env_passthrough"] == ["GH_TOKEN"]
    changed = store.update_routine(routine.id, routine.revision, dict(routine.to_dict(), tools=""))
    assert changed.tools == ""
    assert store.get_run(run.id).routine_snapshot["tools"] == "Bash,Edit,Read"


def test_a_new_time_turns_the_schedule_on_and_other_edits_keep_it(store, tmp_path):
    routine = store.create_routine(
        name="Report",
        prompt="Original",
        model="claude-sonnet-5",
        cwd=str(tmp_path),
        schedule_kind="cron",
        cron="53 16 * * 1-5",
        timezone="America/New_York",
        enabled=True,
    )
    edited = store.update_routine(
        routine.id, routine.revision, dict(routine.to_dict(), prompt="Changed")
    )
    assert edited.enabled
    off = store.set_enabled(edited.id, edited.revision, False)
    renamed = store.update_routine(off.id, off.revision, dict(off.to_dict(), name="Renamed"))
    assert not renamed.enabled
    retimed = store.update_routine(
        renamed.id, renamed.revision, dict(renamed.to_dict(), cron="0 9 * * 1-5")
    )
    assert retimed.enabled and retimed.cron == "0 9 * * 1-5"
    manual = store.update_routine(
        retimed.id,
        retimed.revision,
        dict(retimed.to_dict(), schedule_kind="manual", cron=None, timezone=None),
    )
    assert not manual.enabled
    back = store.update_routine(
        manual.id,
        manual.revision,
        dict(manual.to_dict(), schedule_kind="cron", cron="0 9 * * *", timezone="UTC"),
    )
    assert back.enabled


def test_result_text_is_kept_and_bounded(store, routine):
    run, _ = store.enqueue_run(routine, trigger="manual", idempotency_key=None, deadline_s=10)
    store.finish_run(run.id, status="succeeded", problems=[], result_text="x" * 70_000)
    assert len(store.get_run(run.id).result_text) == 64 * 1024


def test_schema_version_mismatch_refuses_to_open(tmp_path):
    path = tmp_path / "v.db"
    Store(path).close()
    conn = sqlite3.connect(str(path))
    conn.execute("UPDATE schema_meta SET value = '999' WHERE key = 'schema_version'")
    conn.commit()
    conn.close()
    with pytest.raises(StoreError, match="schema version 999"):
        Store(path)


def test_routine_snapshot_survives_later_routine_state(store, routine):
    run, _ = store.enqueue_run(routine, trigger="manual", idempotency_key=None, deadline_s=10)
    store.conn.execute(
        "UPDATE routines SET prompt = 'changed', revision = 2 WHERE id = ?", (routine.id,)
    )
    assert store.get_run(run.id).routine_snapshot["prompt"] == "Summarize the folder."
    assert store.get_run(run.id).routine_revision == 1


def test_delete_hides_the_routine_cancels_queued_work_and_keeps_snapshots(store, routine):
    queued, _ = store.enqueue_run(routine, trigger="manual", idempotency_key="q", deadline_s=10)
    with pytest.raises(StoreError, match="reload"):
        store.delete_routine(routine.id, expected_revision=routine.revision + 1)
    deleted = store.delete_routine(routine.id, expected_revision=routine.revision)
    assert deleted.deleted_at is not None and deleted.enabled is False
    assert deleted.revision == routine.revision + 1
    assert store.list_routines() == []
    assert [r.id for r in store.list_routines(include_deleted=True)] == [routine.id]
    canceled = store.get_run(queued.id)
    assert canceled.status == "canceled"
    assert canceled.problems == ["routine deleted before start"]
    assert canceled.routine_snapshot["prompt"] == "Summarize the folder."
    with pytest.raises(StoreError, match="deleted"):
        store.enqueue_run(deleted, trigger="manual", idempotency_key="later", deadline_s=10)
    with pytest.raises(StoreError, match="reload"):
        store.delete_routine(routine.id, expected_revision=deleted.revision)
