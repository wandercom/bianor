"""Isolated black-box account tier regression: requires redis-server and redis-cli on PATH."""

import hashlib
import hmac
import itertools
import json
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from redis_reconnect_http import eventual, free_port, stop

SECRET = "fixture-signing-secret"


def exercise(binary):
    redis_port = http_port = free_port()
    while http_port == redis_port:
        http_port = free_port()
    base = f"http://127.0.0.1:{http_port}"

    def request(path, data=None, **headers):
        headers = {k.replace("_", "-"): v for k, v in headers.items() if v}
        try:
            response = urlopen(Request(base + path, data, headers), timeout=4)
        except HTTPError as exc:
            response = exc
        with response:
            return response.status, response.read()

    def listening():
        with socket.create_connection(("127.0.0.1", redis_port), timeout=1):
            return True

    def redis_get(name):
        return subprocess.run(["redis-cli", "-p", str(redis_port), "--raw", "GET", name],
                              check=True, capture_output=True, text=True).stdout.rstrip("\n")

    ids = itertools.count()

    def event(kind, sent=None, id=None, **fields):
        body = json.dumps({"id": id or f"evt_{next(ids)}", "type": kind, "data": {"object": fields}}).encode()
        sent = int(time.time()) if sent is None else sent
        mac = hmac.new(SECRET.encode(), b"%d." % sent + body, hashlib.sha256).hexdigest()
        return request("/stripe/webhook", body, stripe_signature=f"t={sent},v1={mac}")[0]

    def checkout(kind="checkout.session.completed", sent=None, id=None, **fields):
        return event(kind, sent, id, client_reference_id="tier-sample",
                     metadata={"herald_tier": "pro"}, **fields)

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
                "STRIPE_WEBHOOK_SECRET": SECRET,
            }, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            eventual(lambda: request("/health")[0] == 200, "Herald did not start")
            status, account = request("/register", b'{"customer_id": "tier-sample"}',
                                      Content_Type="application/json")
            assert status == 201, status
            key = json.loads(account)["api_key"]

            def stored():
                """Both records that the relay reads a tier from."""
                return redis_get("apikey:" + key), redis_get("tier:tier-sample")

            def tiers():
                account, limit = stored()
                return json.loads(account)["tier"], limit

            before = stored()
            assert json.loads(before[0])["tier"] == "free", before
            answers = set()
            for token in (key, "unknown", None):
                for body in (b'{"tier": "pro"}', b'{"tier": "enterprise"}', b'{"tier": "x"}',
                             b"{}", b"{", b""):
                    answers.add(request("/account/tier", body, Content_Type="application/json",
                                        Authorization=token and f"Bearer {token}"))
                    assert stored() == before, (token, body)
            (status, body), = answers
            assert status == 403, status
            assert json.loads(body) == {"error": {
                "type": "invalid_request", "code": "bad_request",
                "message": "tier changes require a signed payment or a local relay command",
            }}, body

            now = int(time.time())
            assert checkout(sent=now - 3600, payment_status="paid") == 401
            assert request("/stripe/webhook", b"{}", stripe_signature=f"t={now},v1=00")[0] == 401
            assert request("/stripe/webhook", b"{}")[0] == 401
            for unsettled in ("unpaid", "no_payment_required", None):
                assert checkout(payment_status=unsettled) == 200
            assert checkout() == 200
            assert stored() == before

            paid = dict(id="evt_paid", payment_status="paid")
            cancel = dict(id="evt_cancel", metadata={"herald_customer_id": "tier-sample"})
            assert checkout("checkout.session.async_payment_succeeded", **paid) == 200
            assert tiers() == ("pro", "pro")
            for _ in range(2):
                assert event("customer.subscription.deleted", **cancel) == 200
                assert tiers() == ("free", "free")
            assert checkout("checkout.session.async_payment_succeeded", **paid) == 200
            assert tiers() == ("free", "free"), "a handled event counted twice"
            assert checkout(payment_status="paid") == 200
            assert event("customer.subscription.deleted", **cancel) == 200
            assert tiers() == ("pro", "pro"), "a handled event counted twice"

            def set_tier(*args):
                return subprocess.run([binary, "set-tier", *args], capture_output=True, env={
                    "HERALD_REDIS_URL": f"redis://127.0.0.1:{redis_port}/"}).returncode

            upgraded = stored()
            for args in (("nobody", "pro"), ("tier-sample", "gold"), ("tier-sample",)):
                assert set_tier(*args) == 1, args
                assert stored() == upgraded and redis_get("tier:nobody") == ""
            assert set_tier("tier-sample", "free") == 0
            assert tiers() == ("free", "free")
            assert json.loads(stored()[0]) == json.loads(before[0]), "the account lost a field"
        finally:
            stop(server)
            stop(redis)


if __name__ == "__main__":
    exercise(str(Path(sys.argv[1]).resolve()))
    print("Stored tiers change only as documented.")
