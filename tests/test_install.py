"""The first config and the systemd unit."""

import os
import subprocess
import sys

import pytest

from inferry import config, install


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "conf"))
    monkeypatch.delenv("INFERRY_CONFIG", raising=False)
    monkeypatch.chdir(tmp_path)
    return tmp_path / "conf"


def inferry(*args):
    p = subprocess.run([sys.executable, "-m", "inferry", *args], capture_output=True, text=True, timeout=30)
    return p.returncode, p.stdout + p.stderr


def test_the_first_config_is_valid_and_is_never_written_over(home):
    code, said = inferry("--check")
    assert code == 1 and "inferry init" in said
    assert inferry("init")[0] == 0
    code, said = inferry("--check")
    assert code == 0 and str(home / "inferry/config.yaml") in said
    assert (home / "inferry/keys.env").stat().st_mode & 0o777 == 0o600
    (home / "inferry/config.yaml").write_text("mine")
    code, said = inferry("init")
    assert code == 0 and "kept" in said and (home / "inferry/config.yaml").read_text() == "mine"


def test_a_missing_engine_is_told(home, monkeypatch):
    install.init(home)
    monkeypatch.setenv("PATH", str(home))
    cfg = config.load(home / "config.yaml")
    assert "llama-server is not found" in install.missing_programs(cfg)[0]
    (home / "llama-server").write_text("")
    (home / "llama-server").chmod(0o755)
    assert install.missing_programs(cfg) == []


FAKE = """#!/bin/sh
echo "$*" >> "$LOG"
[ "$2" = is-active ] && echo "$STATE"
exit 0
"""


def test_the_service_is_written_and_removed(home, tmp_path, monkeypatch):
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin/systemctl").write_text(FAKE)
    (tmp_path / "bin/systemctl").chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}:/50%:{os.environ['PATH']}")
    monkeypatch.setenv("LOG", str(tmp_path / "log"))
    monkeypatch.setenv("STATE", "active")
    folder = tmp_path / 'a "b" $c'
    install.init(folder)
    code, said = inferry("--config", str(folder / "config.yaml"), "service", "install")
    assert code == 0, said
    unit = (home / "systemd/user/inferry.service").read_text()
    assert r'a \"b\" $$c/config.yaml"' in unit and ":/50%%:" in unit and "TimeoutStopSec=330" in unit
    assert "--user restart inferry.service" in (tmp_path / "log").read_text()
    monkeypatch.setenv("STATE", "failed")
    code, said = inferry("--config", str(folder / "config.yaml"), "service", "install")
    assert code == 1 and "does not run (failed)" in said
    assert "removed" in inferry("service", "remove")[1] and not (home / "systemd/user/inferry.service").exists()
    assert "no service" in inferry("service", "remove")[1]
