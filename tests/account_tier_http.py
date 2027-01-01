"""Isolated black-box account tier regression: requires redis-server on PATH."""

import json
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from redis_reconnect_http import eventual, free_port, stop


def exercise(binary):
    redis_port, http_port = free_port(), free_port()
    base = f"http://127.0.0.1:{http_port}"

    def request(path, payload=None, token=None):
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        data = None if payload is None else json.dumps(payload).encode()
        try:
            response = urlopen(Request(base + path, data, headers), timeout=4)
        except HTTPError as exc:
            response = exc
        with response:
            return response.status, response.read()

    def listening():
        with socket.create_connection(("127.0.0.1", redis_port), timeout=1):
            return True

    with tempfile.TemporaryDirectory(prefix="herald-tier-") as directory:
        redis = server = None
        try:
            redis = subprocess.Popen(
                ["redis-server", "--bind", "127.0.0.1", "--port", str(redis_port),
                 "--dir", directory, "--save", ""],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            eventual(listening, "Redis did not start")
            server = subprocess.Popen([binary], env={
                "HERALD_DEV_MODE": "1",
                "HERALD_REDIS_URL": f"redis://127.0.0.1:{redis_port}/",
                "HERALD_LISTEN_ADDR": f"127.0.0.1:{http_port}",
            }, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            eventual(lambda: request("/health")[0] == 200, "Herald did not start")
            status, account = request("/register", {"customer_id": "tier-sample"})
            assert status == 201, status
            key = json.loads(account)["api_key"]
            before = request("/account/billing", token=key)
            for token in (key, "unknown", None):
                for payload in ({"tier": "pro"}, {"tier": "enterprise"}, {"tier": "x"}, {}):
                    status, body = request("/account/tier", payload, token)
                    assert status == 403, (status, body)
                    assert b"signed payment" in body, body
            assert request("/account/billing", token=key) == before
        finally:
            stop(server)
            stop(redis)


if __name__ == "__main__":
    exercise(str(Path(sys.argv[1]).resolve()))
    print("Tier requests over HTTP are refused and leave the account as it was.")
