"""Isolated black-box check of the limits that every account shares: requires redis-server and redis-cli on PATH."""

import base64
import json
import os
from pathlib import Path
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

DAY = 24 * 3600
MAX_MESSAGES = 1_000
MAX_BODY = 256 * 1024
MAX_RETENTION = 7 * DAY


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


def stream(port, endpoint, *sent):
    """Open a stream, send JSON messages, and yield what the relay answers."""
    with socket.create_connection(("127.0.0.1", port), timeout=10) as connection:
        nonce = base64.b64encode(os.urandom(16)).decode()
        connection.sendall((f"GET /endpoints/{endpoint}/stream HTTP/1.1\r\nHost: relay\r\n"
                            "Connection: Upgrade\r\nUpgrade: websocket\r\n"
                            f"Sec-WebSocket-Version: 13\r\nSec-WebSocket-Key: {nonce}\r\n\r\n").encode())
        with connection.makefile("rb") as answers:
            assert b" 101 " in answers.readline()
            while answers.readline().strip():
                pass
            for message in sent:
                data = json.dumps(message).encode()
                # A mask of zeros leaves the data as it is.
                connection.sendall(struct.pack(">BBH", 0x81, 0x80 | 126, len(data)) + bytes(4) + data)
            while True:
                kind, size = answers.read(2)
                if size == 126:
                    size, = struct.unpack(">H", answers.read(2))
                elif size == 127:
                    size, = struct.unpack(">Q", answers.read(8))
                data = answers.read(size)
                assert kind == 0x81, kind
                yield json.loads(data)


def exercise(binary):
    redis_port, http_port = free_port(), free_port()
    assert redis_port != http_port
    base = f"http://127.0.0.1:{http_port}"

    def request(path, data=None, key=None, **headers):
        headers = {name.replace("_", "-"): value for name, value in headers.items()}
        if key:
            headers["Authorization"] = f"Bearer {key}"
        try:
            response = urlopen(Request(base + path, data, headers), timeout=20)
        except HTTPError as exc:
            response = exc
        with response:
            return response.status, response.read()

    def redis_cli(*args):
        return subprocess.run(["redis-cli", "-e", "-p", str(redis_port), "--raw", *args],
                              check=True, capture_output=True, text=True).stdout.rstrip("\n")

    def listening():
        with socket.create_connection(("127.0.0.1", redis_port), timeout=1):
            return True

    def register(customer, **extra):
        status, account = request("/register", json.dumps({"customer_id": customer, **extra}).encode(),
                                  X_Forwarded_For=customer)
        assert status == 201, status
        return json.loads(account)["api_key"]

    def retention(answer):
        return int(redis_cli("TTL", "meta:" + json.loads(answer)["message_id"].removeprefix("msg_")))

    with tempfile.TemporaryDirectory(prefix="herald-limits-") as directory:
        redis = server = None
        try:
            redis = subprocess.Popen(
                ["redis-server", "--bind", "127.0.0.1", "--port", str(redis_port),
                 "--dir", directory, "--save", ""],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            eventual(listening, "Redis did not start")
            environment = {
                "HERALD_DEV_MODE": "1",
                "HERALD_REDIS_URL": f"redis://127.0.0.1:{redis_port}/",
                "HERALD_LISTEN_ADDR": f"127.0.0.1:{http_port}",
            }
            server = subprocess.Popen([binary], env=environment,
                                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            eventual(lambda: request("/health")[0] == 200, "Herald did not start")

            # A plan that an older version stored with an account means nothing now.
            for number, plan in enumerate((None, "free", "standard", "pro", "enterprise")):
                name = f"account-{number}"
                key = register(name, config={"retention_days": 365})
                record = json.loads(redis_cli("GET", "apikey:" + key))
                assert set(record) == {"customer_id", "created_at"}, record
                if plan:
                    redis_cli("SET", "apikey:" + key, json.dumps(dict(record, tier=plan)))
                    redis_cli("SET", "tier:" + name, plan)

                largest = bytes([65 + number]) * MAX_BODY
                status, answer = request(f"/{name}/inbox", largest, X_Event="created")
                assert status == 200, (plan, status)
                assert MAX_RETENTION - 60 < retention(answer) <= MAX_RETENTION, plan
                assert request(f"/{name}/inbox", largest + b"x")[0] == 413, plan
                status, polled = request("/endpoints/inbox/messages", key=key)
                message, = json.loads(polled)["data"]
                assert status == 200 and base64.b64decode(message["body"]) == largest, plan
                assert message["headers"]["x-event"] == "created", plan

                assert request(f"/{name}/live", b"streamed", X_Event="created")[0] == 200
                answers = stream(http_port, "live", {"type": "auth", "api_key": key})
                assert next(answers)["type"] == "auth_ok", plan
                message = next(answers)
                assert base64.b64decode(message["body"]) == b"streamed", plan
                assert message["headers"]["x-event"] == "created", plan
                answers.close()

                redis_cli("SET", "rate:" + name, str(MAX_MESSAGES - 1))
                assert [request(f"/{name}/inbox", body)[0] for body in (b"last", b"over")] == [200, 429], plan

            # An account may ask for less, and for bodies that the relay doesn't encrypt.
            key = register("brief", config={"retention_days": 2, "encryption": "none"})
            status, answer = request("/brief/live", b"plain")
            assert status == 200 and 2 * DAY - 60 < retention(answer) <= 2 * DAY
            answers = stream(http_port, "live", {"type": "auth", "api_key": key})
            assert next(answers)["type"] == "auth_ok"
            assert base64.b64decode(next(answers)["body"]) == b"plain"
            answers.close()

            redis_cli("RPUSH", "queue:brief:full", *(str(n) for n in range(MAX_MESSAGES - 1)))
            assert request("/brief/full", b"fits")[0] == 200
            status, answer = request("/brief/full", b"over")
            assert status == 429 and json.loads(answer)["error"]["code"] == "queue_depth_exceeded"

            # Only the account that holds a message can keep it longer, and only through its endpoint.
            other = register("other")
            answers = stream(http_port, "live", {"type": "auth", "api_key": key})
            assert next(answers)["type"] == "auth_ok"
            assert request("/brief/live", b"held")[0] == 200
            held = next(answers)["message_id"]
            answers.close()
            lease = "visibility:" + held.removeprefix("msg_")
            for token, endpoint, expected in ((other, "live", 404), (key, "inbox", 404), (key, "live", 200)):
                redis_cli("EXPIRE", lease, "100")
                path = f"/endpoints/{endpoint}/messages/{held}/heartbeat"
                assert request(path, b"", key=token)[0] == expected, endpoint
                assert (int(redis_cli("TTL", lease)) > 100) == (expected == 200)
                redis_cli("EXPIRE", lease, "100")
                answers = stream(http_port, endpoint, {"type": "auth", "api_key": token},
                                 {"type": "heartbeat", "message_id": held},
                                 {"type": "ack", "message_id": "not-a-message"})
                # The relay answers in order, so the error shows that it's done with the heartbeat.
                assert [next(answers)["type"] for _ in range(2)] == ["auth_ok", "error"]
                assert (int(redis_cli("TTL", lease)) > 100) == (expected == 200), endpoint
                answers.close()

            # Nobody can change an account's limits, and the old addresses don't store what they're sent.
            held = redis_cli("--no-raw", "KEYS", "*"), redis_cli("GET", "apikey:" + key)
            for path in ("/account/tier", "/account/billing", "/stripe/webhook", "/billing/x"):
                for token in (None, key):
                    status, answer = request(path, b'{"tier": "enterprise"}', key=token)
                    assert status == 404 and json.loads(answer)["error"]["type"], (path, status)
            assert request("/account/billing", key=key)[0] in (404, 405)
            assert (redis_cli("--no-raw", "KEYS", "*"), redis_cli("GET", "apikey:" + key)) == held

            for arguments in (["set-tier", "brief", "pro"], ["paid-accounts"], ["--help"]):
                run = subprocess.run([binary, *arguments], env=environment, capture_output=True, timeout=10)
                assert run.returncode == 1, arguments
        finally:
            stop(server)
            stop(redis)


if __name__ == "__main__":
    exercise(str(Path(sys.argv[1]).resolve()))
    print("Every account has the same limits.")
