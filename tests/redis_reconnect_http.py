"""Isolated black-box Redis restart regression: requires redis-server on PATH."""

import hashlib
import json
from pathlib import Path
import signal
import socket
import subprocess
import sys
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


def free_port():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


def eventual(check, description):
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        try:
            if check():
                return
        except (OSError, URLError):
            pass
        time.sleep(0.1)
    raise AssertionError(description)


def stop(process):
    if process is not None and process.poll() is None:
        process.send_signal(signal.SIGTERM)
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)


def exercise(binary):
    redis_port, http_port = free_port(), free_port()
    assert redis_port != http_port
    base = f"http://127.0.0.1:{http_port}"
    password = "demogroup"
    member_path = "/channels/family"

    def request(path, payload=None, token=None):
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        req = Request(base + path, None if payload is None else json.dumps(payload).encode(), headers)
        try:
            response = urlopen(req, timeout=4)
        except HTTPError as exc:
            response = exc
        with response:
            return response.status, response.read()

    with tempfile.TemporaryDirectory(prefix="herald-reconnect-") as directory:
        def start_redis():
            process = subprocess.Popen(
                ["redis-server", "--bind", "127.0.0.1", "--port", str(redis_port),
                 "--dir", directory, "--appendonly", "yes", "--appendfsync", "always",
                 "--save", ""], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )

            def listening():
                with socket.create_connection(("127.0.0.1", redis_port), timeout=1) as connection:
                    connection.sendall(b"*1\r\n$4\r\nPING\r\n")
                    return connection.recv(16) == b"+PONG\r\n"

            try:
                eventual(listening, "Redis did not start")
            except Exception:
                stop(process)
                raise
            return process

        redis = start_redis()
        server = None
        try:
            server = subprocess.Popen([binary], env={
                "HERALD_DEV_MODE": "1",
                "HERALD_REDIS_URL": f"redis://127.0.0.1:{redis_port}/",
                "HERALD_LISTEN_ADDR": f"127.0.0.1:{http_port}",
                "HERALD_FAMILY_JOIN_DIGEST": hashlib.sha256(password.encode()).hexdigest(),
            }, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            eventual(lambda: request("/health")[0] == 200, "Herald did not start")
            status, body = request(member_path + "/join", {"name": "Recovery test", "password": password})
            assert status == 201
            token = json.loads(body)["token"]
            status, body = request(member_path + "/messages", {
                "text": "Persist this message", "idempotency_key": "reconnect-proof",
            }, token)
            assert status == 200
            original_id = json.loads(body)["id"]

            stop(redis)
            assert request("/health")[0] == 503, "Redis is down but Herald reports healthy"
            redis = start_redis()
            eventual(lambda: request("/health")[0] == 200, "Herald did not reconnect to Redis")
            status, body = request(member_path + "/messages", token=token)
            assert status == 200
            assert [message["id"] for message in json.loads(body)["messages"]] == [original_id]
            assert server.poll() is None, "Herald process exited during the outage"
        finally:
            stop(server)
            stop(redis)


if __name__ == "__main__":
    exercise(str(Path(sys.argv[1]).resolve()))
    print("Redis down: readiness fails. Redis back: same Herald process, token and message.")
