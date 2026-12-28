"""`inferry init` and `inferry service`: a first config and a systemd unit for the user who runs it. Never needs root."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from importlib.resources import files
from pathlib import Path

from .config import Config

UNIT = "inferry.service"
TEMPLATES = {"config.yaml": 0o644, "llama-models.ini": 0o644, "keys.env": 0o600}


class InstallError(RuntimeError):
    pass


def config_home() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")


def find_config() -> Path:
    """The file to use when none is named: here, then the user's, then the machine's."""
    own = config_home() / "inferry/config.yaml"
    return next((p for p in (Path("config.yaml"), own, Path("/etc/inferry/config.yaml")) if p.is_file()), own)


def init(folder: Path) -> list[str]:
    """Write the first config. A file that is there already is left alone. Returns what was done, line by line."""
    done = []
    try:
        folder.mkdir(parents=True, exist_ok=True)
        for name, mode in TEMPLATES.items():
            try:
                fd = os.open(folder / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
            except FileExistsError:
                done.append(f"kept    {folder / name}")
                continue
            with os.fdopen(fd, "wb") as f:
                f.write(files("inferry").joinpath("templates", name).read_bytes())
            done.append(f"created {folder / name}")
    except OSError as e:
        raise InstallError(f"{e.filename}: {e.strerror}") from None
    return done


def missing_programs(cfg: Config) -> list[str]:
    """Engines that Inferry is to start but cannot find."""
    out = []
    for b in cfg.backends.values():
        if b.service.type == "process":
            path = b.service.env.get("PATH", os.environ.get("PATH"))
            program = b.service.command[0]
            if shutil.which(os.path.join(b.service.cwd or "", program) if "/" in program else program, path=path) is None:
                out.append(f"backends.{b.id}: the program {program} is not found")
    return out


# ---- the systemd unit

def _quoted(text: str) -> str:
    for a, b in (("\\", "\\\\"), ('"', '\\"'), ("%", "%%")):
        text = text.replace(a, b)
    return f'"{text}"'


def unit_text(program: list[str], config: Path, cfg: Config) -> str:
    # `$` begins a variable in ExecStart, but not in Environment.
    command = " ".join(_quoted(a).replace("$", "$$") for a in (*program, "--config", str(config)))
    return f"""\
# Written by: inferry service install
[Unit]
Description=Inferry: router and GPU scheduler for local models

[Service]
ExecStart={command}
# Engines are looked up here. A service does not get the PATH of your shell by itself.
Environment={_quoted("PATH=" + os.environ.get("PATH", os.defpath))}
# A changed config.yaml: systemctl --user reload inferry. Nothing is cut off.
ExecReload=/bin/kill -HUP $MAINPID
Restart=on-failure
RestartSec=5
# On a stop the running requests finish first, and the engines must not get the signal before Inferry is done.
TimeoutStopSec={cfg.server.drain_timeout_s + 30:.0f}
KillMode=mixed
NoNewPrivileges=true

[Install]
WantedBy=default.target
"""


def own_command() -> list[str]:
    """How to start this program again: by the link it was called through, so that an update does not break the unit."""
    called = Path(sys.argv[0])
    if called.name == "__main__.py":
        return [sys.executable, "-m", "inferry"]
    return [os.path.abspath(called)]


def _systemctl(*args: str, check: bool = True) -> str:
    try:
        p = subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True, timeout=400)
    except FileNotFoundError:
        raise InstallError("systemd is not installed here; start `inferry` in your own way") from None
    except subprocess.TimeoutExpired:
        raise InstallError(f"systemctl {args[0]} does not come to an end") from None
    if check and p.returncode:
        raise InstallError(f"systemctl --user {' '.join(args)}: {p.stderr.strip() or f'exit code {p.returncode}'}")
    return p.stdout.strip()


def install_service(config: Path, cfg: Config) -> Path:
    unit = config_home() / "systemd/user" / UNIT
    _systemctl("--version")
    unit.parent.mkdir(parents=True, exist_ok=True)
    unit.write_text(unit_text(own_command(), config.resolve(), cfg), encoding="utf-8")
    _systemctl("daemon-reload")
    _systemctl("enable", UNIT)
    _systemctl("restart", UNIT)
    time.sleep(2)                                      # long enough to find the port taken
    if (state := _systemctl("is-active", UNIT, check=False)) != "active":
        raise InstallError(f"the service is installed but does not run ({state}); see: journalctl --user -u inferry")
    return unit


def remove_service() -> bool:
    unit = config_home() / "systemd/user" / UNIT
    if not unit.exists():
        return False
    _systemctl("disable", "--now", UNIT)
    unit.unlink()
    _systemctl("daemon-reload")
    return True
