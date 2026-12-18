"""Run history shared by the CLI, the scheduler, and the web UI.

Each run appends one JSON line to <state dir>/history.jsonl and writes its log
to <state dir>/runs/<run id>.log. Only the newest MAX_RUNS logs are kept.
"""

from __future__ import annotations

import json
import logging
import re
import secrets
from contextlib import contextmanager
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

log = logging.getLogger("ms365_dia")

MAX_RUNS = 200
RUN_ID_RE = re.compile(r"^\d{8}T\d{6}Z-[0-9a-f]{6}$")


@dataclass
class RunRecord:
    id: str
    trigger: str
    kind: str
    started_at: str
    finished_at: str = ""
    ok: bool | None = None
    deployed: bool = False
    changes: list[str] = field(default_factory=list)
    error: str = ""
    source: str = ""
    version: str = ""
    snapshot_id: str = ""

    def as_dict(self) -> dict:
        return {"id": self.id, "trigger": self.trigger, "kind": self.kind, "startedAt": self.started_at,
                "finishedAt": self.finished_at, "ok": self.ok, "deployed": self.deployed,
                "changes": self.changes, "error": self.error, "source": self.source,
                "version": self.version, "snapshotId": self.snapshot_id}


class History:
    def __init__(self, state_dir: Path) -> None:
        self.file = state_dir / "history.jsonl"
        self.runs_dir = state_dir / "runs"

    @contextmanager
    def record(self, trigger: str, kind: str) -> Iterator[RunRecord]:
        now = datetime.now(timezone.utc)
        run = RunRecord(id=f"{now:%Y%m%dT%H%M%SZ}-{secrets.token_hex(3)}", trigger=trigger, kind=kind,
                        started_at=now.isoformat(timespec="seconds"))
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        handler = logging.FileHandler(self.runs_dir / f"{run.id}.log", encoding="utf-8")
        handler.setLevel(logging.INFO)
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        log.addHandler(handler)
        try:
            yield run
            if run.ok is None:
                run.ok = True
        except BaseException as exc:
            run.ok, run.error = False, run.error or str(exc) or type(exc).__name__
            raise
        finally:
            log.removeHandler(handler)
            handler.close()
            run.finished_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
            with self.file.open("a", encoding="utf-8") as out:
                out.write(json.dumps(run.as_dict(), ensure_ascii=False) + "\n")
            self._prune()

    def _prune(self) -> None:
        logs = sorted(self.runs_dir.glob("*.log"))
        for old in logs[:-MAX_RUNS]:
            old.unlink(missing_ok=True)
        if self.file.is_file():
            lines = self.file.read_text(encoding="utf-8").splitlines()
            if len(lines) > MAX_RUNS:
                self.file.write_text("\n".join(lines[-MAX_RUNS:]) + "\n", encoding="utf-8")

    def list(self, limit: int = 50) -> list[dict]:
        if not self.file.is_file():
            return []
        runs = []
        for line in self.file.read_text(encoding="utf-8").splitlines():
            try:
                runs.append(json.loads(line))
            except json.JSONDecodeError:
                continue
        return list(reversed(runs))[:limit]

    def log_text(self, run_id: str) -> str:
        if not RUN_ID_RE.match(run_id):
            raise ValueError("invalid run id")
        path = self.runs_dir / f"{run_id}.log"
        if not path.is_file():
            raise FileNotFoundError("log not found (it may have been pruned)")
        return path.read_text(encoding="utf-8")
