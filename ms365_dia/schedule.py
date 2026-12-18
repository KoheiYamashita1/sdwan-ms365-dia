"""Register the periodic sync with the operating system's scheduler.

macOS uses a per-user launchd agent; Linux uses a systemd user timer. Elsewhere
only a cron line is suggested. Microsoft asks clients to check the version at
most once an hour, so the shortest interval is one hour.
"""

from __future__ import annotations

import os
import plistlib
import platform
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from collections.abc import Callable

LABEL = "io.github.sdwan-ms365-dia"
UNIT = "sdwan-ms365-dia"
INTERVALS = (1, 2, 3, 4, 6, 8, 12, 24)
ACTIONS = {
    "sync-live": ["--source", "live"],      # fetch from Microsoft, then update SD-WAN Manager
    "sync-latest": ["--source", "latest"],  # use the newest saved snapshot (no Microsoft access)
    "fetch-only": ["--fetch-only"],         # only save a snapshot (no SD-WAN Manager access)
}
Runner = Callable[[list[str]], subprocess.CompletedProcess]


class ScheduleError(RuntimeError):
    pass


def _run(args: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(args, capture_output=True, text=True, timeout=30, check=False)


@dataclass
class Job:
    project_dir: Path
    env_file: Path
    action: str = "sync-live"
    python: str = sys.executable

    @property
    def command(self) -> list[str]:
        if self.action not in ACTIONS:
            raise ScheduleError(f"unknown action {self.action!r}")
        return [self.python, "-m", "ms365_dia", "--env-file", str(self.env_file), "--trigger", "schedule",
                *ACTIONS[self.action]]

    @property
    def log_file(self) -> Path:
        return self.project_dir / "logs" / "schedule.log"


def validate(interval_hours: int, minute: int) -> None:
    if interval_hours not in INTERVALS:
        raise ScheduleError(f"interval must be one of {', '.join(map(str, INTERVALS))} hours")
    if not 0 <= minute <= 59:
        raise ScheduleError("minute must be 0-59")


def cron_line(job: Job, interval_hours: int, minute: int) -> str:
    hours = "*" if interval_hours == 1 else f"*/{interval_hours}"
    command = " ".join(_shell_quote(part) for part in job.command)
    return f"{minute} {hours} * * * cd {_shell_quote(str(job.project_dir))} && {command} >> logs/schedule.log 2>&1"


def _shell_quote(value: str) -> str:
    return value if re.match(r"^[A-Za-z0-9_./:=@+-]+$", value) else "'" + value.replace("'", "'\\''") + "'"


def action_of(command: list[str]) -> str | None:
    for name, args in ACTIONS.items():
        if command[-len(args):] == args:
            return name
    return None


class LaunchdScheduler:
    platform = "macOS launchd"

    def __init__(self, run: Runner = _run, agents_dir: Path | None = None, uid: int | None = None) -> None:
        self.run = run
        self.agents_dir = agents_dir or Path.home() / "Library" / "LaunchAgents"
        self.uid = os.getuid() if uid is None else uid

    @property
    def path(self) -> Path:
        return self.agents_dir / f"{LABEL}.plist"

    @property
    def domain(self) -> str:
        return f"gui/{self.uid}"

    def status(self) -> dict:
        info: dict = {"installed": self.path.is_file(), "loaded": False, "file": str(self.path)}
        if info["installed"]:
            plist = plistlib.loads(self.path.read_bytes())
            calendar = plist.get("StartCalendarInterval", [])
            entries = calendar if isinstance(calendar, list) else [calendar]
            info["minute"] = entries[0].get("Minute", 0) if entries else None
            info["intervalHours"] = 24 // len(entries) if entries and "Hour" in entries[0] else 1
            info["command"] = plist.get("ProgramArguments", [])
            info["action"] = action_of(info["command"])
        result = self.run(["launchctl", "print", f"{self.domain}/{LABEL}"])
        if result.returncode == 0:
            info["loaded"] = True
            for key, pattern in (("lastExitCode", r"last exit code = (.+)"), ("runs", r"\bruns = (\d+)"),
                                 ("state", r"\bstate = (\w+)")):
                m = re.search(pattern, result.stdout)
                if m:
                    info[key] = m.group(1).strip()
        return info

    def install(self, job: Job, interval_hours: int, minute: int) -> None:
        validate(interval_hours, minute)
        if interval_hours == 1:
            calendar: list[dict] = [{"Minute": minute}]
        else:
            calendar = [{"Hour": hour, "Minute": minute} for hour in range(0, 24, interval_hours)]
        job.log_file.parent.mkdir(parents=True, exist_ok=True)
        plist = {
            "Label": LABEL,
            "ProgramArguments": job.command,
            "WorkingDirectory": str(job.project_dir),
            "StartCalendarInterval": calendar,
            "StandardOutPath": str(job.log_file),
            "StandardErrorPath": str(job.log_file),
            "RunAtLoad": False,
            "ProcessType": "Background",
        }
        self.agents_dir.mkdir(parents=True, exist_ok=True)
        self.run(["launchctl", "bootout", f"{self.domain}/{LABEL}"])
        self.path.write_bytes(plistlib.dumps(plist))
        result = self.run(["launchctl", "bootstrap", self.domain, str(self.path)])
        if result.returncode != 0:
            raise ScheduleError(f"launchctl bootstrap failed: {(result.stderr or result.stdout).strip()}")

    def remove(self) -> None:
        self.run(["launchctl", "bootout", f"{self.domain}/{LABEL}"])
        self.path.unlink(missing_ok=True)


class SystemdScheduler:
    platform = "Linux systemd (user)"

    def __init__(self, run: Runner = _run, unit_dir: Path | None = None) -> None:
        self.run = run
        self.unit_dir = unit_dir or Path.home() / ".config" / "systemd" / "user"

    def _systemctl(self, *args: str) -> subprocess.CompletedProcess:
        return self.run(["systemctl", "--user", *args])

    def status(self) -> dict:
        timer = self.unit_dir / f"{UNIT}.timer"
        info: dict = {"installed": timer.is_file(), "loaded": False, "file": str(timer)}
        if info["installed"]:
            service = self.unit_dir / f"{UNIT}.service"
            if service.is_file():
                m = re.search(r"^ExecStart=(.*)$", service.read_text(encoding="utf-8"), re.M)
                info["action"] = action_of(m.group(1).split()) if m else None
            m = re.search(r"OnCalendar=\*-\*-\* (\S+):(\d+):00", timer.read_text(encoding="utf-8"))
            if m:
                info["minute"] = int(m.group(2))
                info["intervalHours"] = 1 if m.group(1) == "*" else int(m.group(1).split("/")[1])
        result = self._systemctl("is-active", f"{UNIT}.timer")
        info["loaded"] = result.stdout.strip() == "active"
        return info

    def install(self, job: Job, interval_hours: int, minute: int) -> None:
        validate(interval_hours, minute)
        hours = "*" if interval_hours == 1 else f"0/{interval_hours}"
        job.log_file.parent.mkdir(parents=True, exist_ok=True)
        self.unit_dir.mkdir(parents=True, exist_ok=True)
        exec_start = " ".join(_shell_quote(part) for part in job.command)
        (self.unit_dir / f"{UNIT}.service").write_text(
            "[Unit]\nDescription=Sync Microsoft 365 NAT DIA policy to Catalyst SD-WAN\n\n"
            f"[Service]\nType=oneshot\nWorkingDirectory={job.project_dir}\nExecStart={exec_start}\n"
            f"StandardOutput=append:{job.log_file}\nStandardError=append:{job.log_file}\n",
            encoding="utf-8")
        (self.unit_dir / f"{UNIT}.timer").write_text(
            "[Unit]\nDescription=Run sdwan-ms365-dia periodically\n\n"
            f"[Timer]\nOnCalendar=*-*-* {hours}:{minute:02d}:00\nPersistent=true\n\n"
            "[Install]\nWantedBy=timers.target\n", encoding="utf-8")
        self._systemctl("daemon-reload")
        result = self._systemctl("enable", "--now", f"{UNIT}.timer")
        if result.returncode != 0:
            raise ScheduleError(f"systemctl enable failed: {(result.stderr or result.stdout).strip()}")

    def remove(self) -> None:
        self._systemctl("disable", "--now", f"{UNIT}.timer")
        for suffix in ("timer", "service"):
            (self.unit_dir / f"{UNIT}.{suffix}").unlink(missing_ok=True)
        self._systemctl("daemon-reload")


def scheduler_for_platform() -> LaunchdScheduler | SystemdScheduler | None:
    system = platform.system()
    if system == "Darwin":
        return LaunchdScheduler()
    if system == "Linux":
        return SystemdScheduler()
    return None
