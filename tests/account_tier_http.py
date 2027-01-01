"""Isolated black-box account tier regression: requires redis-server and redis-cli on PATH."""

from concurrent.futures import ThreadPoolExecutor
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

    def limit_memory(size):
        subprocess.run(["redis-cli", "-p", str(redis_port), "CONFIG", "SET", "maxmemory", size],
                       check=True, capture_output=True)

    def deliver(event, sent=None):
        body = json.dumps(event).encode()
        sent = int(time.time()) if sent is None else sent
        mac = hmac.new(SECRET.encode(), b"%d." % sent + body, hashlib.sha256).hexdigest()
        return request("/stripe/webhook", body, stripe_signature=f"t={sent},v1={mac}")[0]

    def checkout(id, customer, created, sub, status="paid", tier="pro",
                 kind="checkout.session.completed"):
        return {"id": id, "type": kind, "created": created, "data": {"object": {
            "client_reference_id": customer, "metadata": {"herald_tier": tier},
            "payment_status": status, "subscription": sub}}}

    def ended(id, customer, created, sub):
        return {"id": id, "type": "customer.subscription.deleted", "created": created,
                "data": {"object": {"id": sub, "metadata": {"herald_customer_id": customer}}}}

    def register(customer):
        status, account = request("/register", json.dumps({"customer_id": customer}).encode(),
                                  Content_Type="application/json", X_Forwarded_For=customer)
        assert status == 201, status
        return json.loads(account)["api_key"]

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
            key = register("tier-sample")

            def stored(key=key, customer="tier-sample"):
                """Both records that the relay reads a tier from."""
                return redis_get("apikey:" + key), redis_get("tier:" + customer)

            def tiers(*account):
                record, limit = stored(*account)
                return json.loads(record)["tier"], limit or "free"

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
            paid = checkout("evt_1", "tier-sample", 1, "sub_1")
            assert deliver(paid, sent=now - 3600) == 401
            assert request("/stripe/webhook", b"{}", stripe_signature=f"t={now},v1=00")[0] == 401
            assert request("/stripe/webhook", b"{}")[0] == 401
            for unsettled in ("unpaid", "no_payment_required", None):
                assert deliver(checkout("evt_0", "tier-sample", 1, "sub_1", unsettled)) == 200
            for missing in ("id", "created"):
                assert deliver({k: v for k, v in paid.items() if k != missing}) == 400
            assert deliver(checkout("evt_0", "tier-sample", 1, None)) == 400
            assert stored() == before and redis_get("stripe_event:evt_1") == ""

            # An interrupted delivery leaves nothing behind, so the next one counts.
            limit_memory("1")
            assert deliver(paid) == 500
            limit_memory("0")
            assert stored() == before and redis_get("stripe_event:evt_1") == ""
            paid["type"] = "checkout.session.async_payment_succeeded"
            assert deliver(paid) == 200
            assert tiers() == ("pro", "pro")
            for event, tier in ((ended("evt_2", "tier-sample", 2, "sub_0"), "pro"),
                                (ended("evt_3", "tier-sample", 3, "sub_1"), "free"),
                                (paid, "free"),
                                (checkout("evt_4", "tier-sample", 4, "sub_2"), "pro"),
                                (ended("evt_3", "tier-sample", 3, "sub_1"), "pro")):
                assert deliver(event) == 200
                assert tiers() == (tier, tier), event

            # Any order of delivery, one at a time or all at once with copies, ends the same.
            numbers = itertools.count()
            with ThreadPoolExecutor(12) as pool:
                for length, expected in ((2, "free"), (3, "enterprise"), (4, "free")):
                    for order in itertools.permutations(range(length)):
                        for together in (False, True):
                            name = f"order-{next(numbers)}"
                            account = register(name), name
                            events = [checkout(name + "a", name, 1, name + "x"),
                                      ended(name + "b", name, 2, name + "x"),
                                      checkout(name + "c", name, 3, name + "y", tier="enterprise"),
                                      ended(name + "d", name, 4, name + "y")]
                            batch = [events[i] for i in order]
                            answers = pool.map(deliver, batch * 3) if together else map(deliver, batch)
                            assert set(answers) == {200}
                            assert tiers(*account) == (expected, expected), (order, together)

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
