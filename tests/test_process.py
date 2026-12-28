"""Inferry as a process: signals, the port, the pause that survives a restart."""

import json
import resource
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

import inferry


class Slow(BaseHTTPRequestHandler):
    """An OpenAI-compatible server that always works and answers after a second or as long as it is told."""

    def do_GET(self):
        self.reply()

    def do_POST(self):
        time.sleep(json.loads(self.rfile.read(int(self.headers["Content-Length"]))).get("takes", 1))
        self.reply()

    def reply(self):
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"{}")

    def log_message(self, *a): ...


@pytest.fixture
def setup(tmp_path):
    engine = ThreadingHTTPServer(("127.0.0.1", 0), Slow)
    threading.Thread(target=engine.serve_forever, daemon=True).start()
    with ThreadingHTTPServer(("127.0.0.1", 0), Slow) as s:
        port = s.server_address[1]
    raw = {"server": {"port": port}, "backends": {"x": {"type": "openai", "url": f"http://127.0.0.1:{engine.server_address[1]}"}},
           "models": [{"id": "m", "backend": "x", "gpu": False}]}
    (tmp_path / "config.yaml").write_text(json.dumps(raw))
    yield tmp_path, raw, f"http://127.0.0.1:{port}"
    engine.shutdown()


def test_idle_connections_do_not_use_up_the_open_files(setup):
    folder, _, url = setup
    port = int(url.rsplit(":", 1)[1])
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    if hard < 2000:
        pytest.skip("this system allows too few open files")
    resource.setrlimit(resource.RLIMIT_NOFILE, (hard, hard))       # for the connections of this test
    held = []
    try:
        with running(folder, url, preexec_fn=lambda: resource.setrlimit(resource.RLIMIT_NOFILE, (256, hard))):
            held = [socket.create_connection(("127.0.0.1", port), timeout=5) for _ in range(600)]
            assert ask(url + "/health")[0] == 200
    finally:
        for s in held:
            s.close()
        resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))


def command(folder, *args):
    return [sys.executable, "-m", "inferry", "--config", str(folder / "config.yaml"), *args]


def ask(url, body=None):
    data = None if body is None else json.dumps(body).encode()
    try:
        with urllib.request.urlopen(urllib.request.Request(url, data, {"Content-Type": "application/json"}), timeout=10) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


@contextmanager
def running(folder, url, **popen):
    p = subprocess.Popen(command(folder), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, **popen)
    try:
        for _ in range(100):
            try:
                ask(url + "/health")
                break
            except OSError:
                time.sleep(0.05)
        yield p
    finally:
        p.kill()
        p.communicate()


def test_a_stop_lets_the_running_request_finish(setup):
    folder, _, url = setup
    with running(folder, url) as p:
        answers = {}
        threads = [threading.Thread(target=lambda i=i: answers.update({i: ask(url + "/v1/completions", {"model": "m"})}))
                   for i in range(2)]
        for t in threads:
            t.start()
            time.sleep(0.2)
        p.send_signal(signal.SIGTERM)
        for t in threads:
            t.join()
        assert answers[0] == (200, {})
        assert answers[1][0] == 503 and answers[1][1]["error"]["code"] == "shutting_down"
        assert p.wait(5) == 0


def test_a_second_signal_stops_at_once(setup):
    folder, _, url = setup
    with running(folder, url) as p:
        cut = []

        def client():
            try:
                cut.append(ask(url + "/v1/completions", {"model": "m", "takes": 8})[0] != 200)
            except OSError:
                cut.append(True)
        t = threading.Thread(target=client)
        t.start()
        time.sleep(0.2)
        p.send_signal(signal.SIGINT)
        time.sleep(0.1)
        p.send_signal(signal.SIGINT)
        assert p.wait(6) == 0
        t.join()
        assert cut == [True]


def test_sighup_reloads_and_a_bad_file_changes_nothing(setup):
    folder, raw, url = setup

    def ids():
        return [m["id"] for m in ask(url + "/v1/models")[1]["data"]]

    with running(folder, url) as p:
        (folder / "config.yaml").write_text("models: [")
        p.send_signal(signal.SIGHUP)
        time.sleep(0.3)
        assert ids() == ["m"] and "not used" in ask(url + "/api/state")[1]["events"][0]["text"]
        raw["models"][0]["aliases"] = ["again"]
        (folder / "config.yaml").write_text(json.dumps(raw))
        p.send_signal(signal.SIGHUP)
        time.sleep(0.5)
        assert ids() == ["m", "again"]


def test_the_pause_survives_a_restart(setup):
    folder, _, url = setup
    for before, action, after in ((False, "pause", True), (True, "resume", False), (False, None, False)):
        with running(folder, url) as p:
            assert ask(url + "/health")[1]["paused"] is before
            if action:
                ask(f"{url}/api/{action}", {})
                assert ask(url + "/health")[1]["paused"] is after
            p.terminate()
            assert p.wait(5) == 0


def test_a_busy_port_is_told_in_one_line(setup):
    folder, _, url = setup
    with running(folder, url):
        second = subprocess.run(command(folder), capture_output=True, text=True, timeout=10)
        assert second.returncode == 1 and "Address already in use" in second.stderr and "Traceback" not in second.stderr


def test_version_and_check(setup):
    folder, _, _ = setup
    out = subprocess.run(command(folder, "--version"), capture_output=True, text=True).stdout
    assert out.strip() == f"inferry {inferry.__version__}"
    assert subprocess.run(command(folder, "--check"), capture_output=True).returncode == 0
