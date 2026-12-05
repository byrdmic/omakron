"""The run executor: claim, launch, record, store, in that order.

Two worker threads per service, one per lane: the main lane and the side
lane of ``side_routines``. Each claims the oldest queued run of its lane in a
transaction, runs Claude Code with the routine's prompt on stdin and the
routine's tools and permission mode under :func:`omakron.runner.supervise`,
records how the process ended, stores the model's result durably, and only
then writes the terminal status. A step that cannot store its output turns the
run into a failure, because a success the service cannot show is not one.
A run that ends failed or timed out also raises one desktop notification
through ``notify-send``, so a routine that breaks overnight is seen in the
morning without opening the popup.
"""

from __future__ import annotations

import logging
import shutil
import subprocess
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from omakron import history, skills
from omakron.runner import (
    STOP_CANCEL,
    STOP_SHUTDOWN,
    Launch,
    Outcome,
    Supervised,
    Verdict,
    child_env,
    classify,
    claude_argv,
    parse_stream,
    supervise,
    write_durably,
)
from omakron.store import Run, Store

log = logging.getLogger("omakron.worker")

NOTIFY_STATUSES = (Outcome.FAILED, Outcome.TIMED_OUT)
NOTIFY_TIMEOUT_S = 5.0
# A note from run_now goes after the prompt under this heading.
NOTE_HEADING = "\n\n## For this run only\n\n"


def notify_desktop(title: str, body: str) -> None:
    """Best effort ``notify-send``. Title and body travel as argv, never shell text."""
    command = shutil.which("notify-send")
    if command is None:
        return
    subprocess.run(
        [command, "--app-name=Omakron", "--urgency=critical", "--", title, body],
        check=False,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=NOTIFY_TIMEOUT_S,
    )


@dataclass(frozen=True, slots=True)
class WorkerConfig:
    claude_executable: str
    runs_dir: Path
    managed_workdir: Path  # the only place the worker will create a working folder
    notify: Callable[[str, str], None] = notify_desktop


class Worker:
    """Owns one store connection, opened on the thread that runs the loop."""

    def __init__(
        self,
        *,
        store_factory: Callable[[], Store],
        config: WorkerConfig,
        worker_id: str,
        wake: threading.Event,
        stopping: threading.Event,
        before_claim: Callable[[Store], None] = lambda store: None,
        side: bool = False,
    ):
        self._store_factory = store_factory
        self._store: Store | None = None
        self.config = config
        self.worker_id = worker_id
        self.wake = wake
        self.stopping = stopping
        self.before_claim = before_claim
        self.side = side

    # ------------------------------------------------------------------- loop

    @property
    def store(self) -> Store:
        if self._store is None:
            self._store = self._store_factory()
        return self._store

    def run_forever(self, idle_wait_s: float = 1.0) -> None:
        while not self.stopping.is_set():
            try:
                worked = self.run_once()
            except Exception:
                log.exception("worker loop error")
                worked = False
            if not worked:
                self.wake.wait(idle_wait_s)
                self.wake.clear()

    def run_once(self) -> bool:
        # One transaction, so a settings change answered before this claim applies to it.
        with self.store._tx():
            self.before_claim(self.store)
            run = self.store.claim_next(self.worker_id, side=self.side)
        if run is None:
            return False
        log.info("claimed run %s (%s)", run.id, run.routine_snapshot["name"])
        self.execute(run)
        return True

    # ---------------------------------------------------------------- execute

    def _fail(self, run: Run, problems: list[str], **extra: Any) -> None:
        log.warning("run %s failed: %s", run.id, problems)
        self.store.finish_run(run.id, status=Outcome.FAILED, problems=problems, **extra)
        self._notify(run.id)
        if extra.get("output_dir"):
            self._write_log(run.id, Path(extra["output_dir"]), None, None)

    def _notify(self, run_id: str) -> None:
        """One desktop notification per failed or timed-out run. The status is already durable."""
        try:
            final = self.store.get_run(run_id)
            if final.status not in NOTIFY_STATUSES:
                return
            explanation = history.failure(final)
            title = f"{final.routine_snapshot['name']}: run {final.status.replace('_', ' ')}"
            body = "\n".join(part for part in (*final.problems[:1], explanation["help"]) if part)
            self.config.notify(title, body)
        except Exception:
            log.exception("run %s: desktop notification was not sent", run_id)

    def _write_log(self, run_id: str, out_dir: Path, stream: Any, stderr_tail: str | None) -> None:
        """``log.md``: the readable account. Best effort; the status is already durable."""
        try:
            final = self.store.get_run(run_id)
            write_durably(
                out_dir / "log.md", history.render_log(final, stream, stderr_tail).encode("utf-8")
            )
        except Exception:
            log.exception("run %s: readable log was not written", run_id)

    def execute(self, run: Run) -> None:
        settings = history.output_settings(self.store)
        base = Path(settings["log_dir"]) if settings.get("log_dir") else self.config.runs_dir
        out_dir = base / run.id
        try:
            out_dir.mkdir(parents=True, exist_ok=False, mode=0o700)
        except OSError as exc:
            self._fail(run, [f"output could not be stored: {exc}"])
            return
        cwd = self._ensure_cwd(run, Path(run.routine_snapshot["cwd"]))
        if cwd is None:
            return

        routine = run.routine_snapshot
        prompt = routine["prompt"]
        source_sha256 = None
        if routine.get("source"):
            # The skill file is the prompt. Read it now and record what was sent.
            try:
                skill = skills.load(routine["source"])
            except skills.SkillError as exc:
                self._fail(run, [str(exc)], output_dir=str(out_dir))
                return
            prompt, source_sha256 = skill.prompt, skill.sha256
        if routine.get("note"):
            prompt += NOTE_HEADING + routine["note"]
        if source_sha256 is not None or routine.get("note"):
            self.store.set_snapshot_prompt(run.id, prompt, source_sha256=source_sha256)
        try:
            argv = claude_argv(
                routine["model"],
                executable=self.config.claude_executable,
                tools=routine.get("tools", "default"),
                permission_mode=routine.get("permission_mode", "bypassPermissions"),
                mcp_config=routine.get("mcp_config"),
                session_id=run.id,
            )
        except ValueError as exc:
            self._fail(run, [str(exc)], output_dir=str(out_dir))
            return
        launch = Launch(
            argv=argv,
            cwd=cwd,
            env=child_env(extra=routine.get("env_passthrough") or []),
            stdin_text=prompt,  # the prompt is stdin, never argv
            deadline_s=run.deadline_s,
        )

        def stop_check() -> str | None:
            if self.stopping.is_set():
                return STOP_SHUTDOWN
            if self.store.cancel_requested(run.id):
                return STOP_CANCEL
            return None

        def on_started(pid: int, pgid: int, proc_start: str | None) -> None:
            self.store.mark_running(
                run.id, pid=pid, pgid=pgid, proc_start=proc_start or "", output_dir=str(out_dir)
            )

        supervised = supervise(
            launch,
            out_dir=out_dir,
            stop_check=stop_check,
            on_started=on_started,
            max_output_bytes=settings["max_output_bytes"],
        )
        if supervised.launch_error:
            self._fail(run, [supervised.launch_error], output_dir=str(out_dir))
            return
        if supervised.storage_error:
            self._fail(run, [supervised.storage_error], output_dir=str(out_dir))
            return
        self._record_and_store(run, supervised, out_dir)

    def _ensure_cwd(self, run: Run, cwd: Path) -> Path | None:
        """Only folders under the managed workdir are created; others must already exist."""
        if cwd.is_dir():
            return cwd
        if not cwd.is_relative_to(self.config.managed_workdir):
            self._fail(run, [f"working folder does not exist: {cwd}"])
            return None
        try:
            cwd.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            self._fail(run, [f"working folder could not be created: {exc}"])
            return None
        return cwd

    def _record_and_store(self, run: Run, supervised: Supervised, out_dir: Path) -> None:
        try:
            stdout_text = supervised.stdout_path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            self._fail(run, [f"output could not be read back: {exc}"])
            return
        stream = parse_stream(stdout_text)

        if supervised.output_limit_exceeded:
            verdict = Verdict(Outcome.FAILED, ("output exceeded the size limit; process stopped",))
        else:
            verdict = classify(
                exit_code=supervised.exit_code,
                stream=stream,
                timed_out=supervised.timed_out,
                canceled=supervised.canceled,
                interrupted=supervised.interrupted,
            )

        output_sha: str | None = None
        if verdict.ok:
            # The model's own result is what the run shows. Store it before the
            # status says succeeded.
            try:
                output_sha = write_durably(
                    out_dir / "result.md", stream.result_text.encode("utf-8")
                )
            except OSError as exc:
                verdict = Verdict(Outcome.FAILED, (f"output could not be stored: {exc}",))

        self.store.finish_run(
            run.id,
            status=verdict.outcome,
            problems=list(verdict.problems),
            exit_code=supervised.exit_code,
            resolved_model=(stream.init or {}).get("model"),
            claude_version=stream.claude_version,
            models_used=stream.resolved_models,
            result_text=stream.result_text or None,
            output_dir=str(out_dir),
            output_sha256=output_sha,
            stderr_tail=supervised.stderr_tail or None,
        )
        log.info("run %s ended %s", run.id, verdict.outcome)
        self._notify(run.id)
        self._write_log(run.id, out_dir, stream, supervised.stderr_tail or None)
