"""Isolated black-box account tier regression: requires redis-server and redis-cli on PATH."""

from concurrent.futures import ThreadPoolExecutor
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import itertools
import json
from pathlib import Path
import signal
import socket
from socketserver import StreamRequestHandler, ThreadingTCPServer
import subprocess
import sys
import tempfile
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, urlsplit
from urllib.request import Request, urlopen

SECRET = "fixture-signing-secret"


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


class Stripe(BaseHTTPRequestHandler):
    """What Stripe knows: checkouts, and the present state of each subscription."""
    checkouts, status, price, offered = [], {}, {}, []
    up, delay = True, 0
    garble = None  # changes an answer before it is sent

    @classmethod
    def buy(cls, customer, sub, tier="pro", payment="paid", status="active"):
        session = {"id": "cs_" + sub, "client_reference_id": customer, "subscription": sub,
                   "metadata": {"herald_tier": tier}, "payment_status": payment}
        cls.checkouts.append(session)
        cls.status[sub] = status
        return session

    def do_GET(self):
        url = urlsplit(self.path)
        query = dict(parse_qsl(url.query))
        if url.path == "/v1/checkout/sessions":
            found = [c for c in self.checkouts
                     if query.get("subscription") in (None, c["subscription"])]
            if "starting_after" in query:
                found = found[[c["id"] for c in found].index(query["starting_after"]) + 1:]
            answer = {"data": [dict(c) for c in found[:50]], "has_more": len(found) > 50}
        else:
            sub = url.path.rpartition("/")[2]
            answer = {"id": sub, "status": self.status.get(sub),
                      "items": {"has_more": False, "data": [
                          {"price": {"id": self.price.get(sub, "price_older")}}]}}
        if self.garble:
            self.garble(answer)
        time.sleep(self.delay)
        self.send_response(200 if self.up else 500)
        self.end_headers()
        try:
            self.wfile.write(json.dumps(answer).encode())
        except BrokenPipeError:
            pass

    def do_POST(self):
        """The start of a checkout, which decides what every later event can name."""
        self.offered.append(dict(parse_qsl(self.rfile.read(
            int(self.headers["Content-Length"])).decode())))
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b'{"url": "https://checkout.invalid/"}')

    def log_message(self, *args):
        pass


class BrokenScan(StreamRequestHandler):
    """Redis, except that it fails to give the second page of a list of keys."""

    def handle(self):
        with socket.create_connection(("127.0.0.1", self.server.redis_port)) as redis:
            def answers():
                while answer := redis.recv(65536):
                    self.request.sendall(answer)

            threading.Thread(target=answers, daemon=True).start()
            pages = 0
            while sent := self.request.recv(65536):
                pages += b"SCAN" in sent
                if pages == 2:
                    self.server.failed = True
                    self.request.sendall(b"-ERR no second page\r\n")
                else:
                    redis.sendall(sent)
            redis.shutdown(socket.SHUT_RDWR)


class StripeServer(ThreadingHTTPServer):
    request_queue_size = 128  # the default of 5 drops connections, each retried after a second


def exercise(binary):
    redis_port = http_port = free_port()
    while http_port == redis_port:
        http_port = free_port()
    base = f"http://127.0.0.1:{http_port}"

    def request(path, data=None, **headers):
        headers = {k.replace("_", "-"): v for k, v in headers.items() if v}
        try:
            response = urlopen(Request(base + path, data, headers), timeout=20)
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

    def redis_keys():
        return set(subprocess.run(["redis-cli", "-p", str(redis_port), "--raw", "KEYS", "*"],
                                  check=True, capture_output=True, text=True).stdout.splitlines())

    def redis_dump(name):
        return subprocess.run(["redis-cli", "-p", str(redis_port), "DUMP", name],
                              check=True, capture_output=True).stdout

    def redis_cli(*args):
        subprocess.run(["redis-cli", "-e", "-p", str(redis_port), *args],
                       check=True, capture_output=True)

    def deliver(event, sent=None):
        body = json.dumps(event).encode()
        sent = int(time.time()) if sent is None else sent
        mac = hmac.new(SECRET.encode(), b"%d." % sent + body, hashlib.sha256).hexdigest()
        return request("/stripe/webhook", body, stripe_signature=f"t={sent},v1={mac}")[0]

    def paid(session, kind="checkout.session.completed"):
        return {"type": kind, "data": {"object": session}}

    def ended(sub, kind="customer.subscription.deleted"):
        return {"type": kind, "data": {"object": {"id": sub}}}

    def register(customer):
        status, account = request("/register", json.dumps({"customer_id": customer}).encode(),
                                  Content_Type="application/json", X_Forwarded_For=customer)
        assert status == 201, status
        return json.loads(account)["api_key"]

    with tempfile.TemporaryDirectory(prefix="herald-tier-") as directory:
        redis = server = None
        stripe = StripeServer(("127.0.0.1", 0), Stripe)
        threading.Thread(target=stripe.serve_forever, daemon=True).start()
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
                "STRIPE_WEBHOOK_SECRET": SECRET,
                "STRIPE_API_KEY": "fixture",
                "STRIPE_API_URL": f"http://127.0.0.1:{stripe.server_port}",
            }
            server = subprocess.Popen([binary], env=environment, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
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

            status, body = request("/account/billing", Authorization=f"Bearer {key}")
            assert status == 200 and len(json.loads(body)["upgrade_options"]) == 3, body
            assert [(o["client_reference_id"], o["metadata[herald_tier]"], o["mode"])
                    for o in Stripe.offered] == [("tier-sample", tier, "subscription")
                                                 for tier in ("standard", "pro", "enterprise")]

            now = int(time.time())
            first = paid(Stripe.buy("tier-sample", "sub_1"))
            assert deliver(first, sent=now - 3600) == 401
            assert request("/stripe/webhook", b"{}", stripe_signature=f"t={now},v1=00")[0] == 401
            assert request("/stripe/webhook", b"{}")[0] == 401
            for unsettled in ("unpaid", "no_payment_required", None):
                assert deliver(paid(dict(first["data"]["object"], payment_status=unsettled))) == 200
            assert deliver(paid(dict(first["data"]["object"], subscription=None))) == 400
            assert stored() == before

            # Whatever fails, the event isn't answered as handled and nothing is half done.
            def interrupted(event, held):
                Stripe.up = False
                assert deliver(event) == 500
                Stripe.up = True
                for stop, resume in ((("CONFIG", "SET", "maxmemory", "1"),
                                      ("CONFIG", "SET", "maxmemory", "0")),
                                     (("ACL", "SETUSER", "default", "-mset"),
                                      ("ACL", "SETUSER", "default", "+mset"))):
                    redis_cli(*stop)
                    assert deliver(event) == 500, stop
                    redis_cli(*resume)
                    assert stored() == held, stop

            interrupted(first, before)
            assert deliver(dict(first, type="checkout.session.async_payment_succeeded")) == 200
            assert tiers() == ("pro", "pro")
            assert deliver(ended("sub_unknown")) == 200
            Stripe.status["sub_1"] = "canceled"
            interrupted(ended("sub_1"), stored())
            for event in (ended("sub_1"), first):  # a late copy of the payment changes nothing
                assert deliver(event) == 200
                assert tiers() == ("free", "free"), event
            Stripe.buy("tier-sample", "sub_unpaid", "enterprise", payment="unpaid")
            for status, tier in (("past_due", "pro"), ("unpaid", "free"), ("active", "pro")):
                Stripe.status["sub_1"] = status
                assert deliver(ended("sub_1", "customer.subscription.updated")) == 200
                assert tiers() == (tier, tier), status

            # A subscription moved to another price counts as what it costs now.
            prices = {o["metadata[herald_tier]"]: o["line_items[0][price]"] for o in Stripe.offered}
            for tier in ("enterprise", "standard", "pro"):
                Stripe.price["sub_1"] = prices[tier]
                assert deliver(ended("sub_1", "customer.subscription.updated")) == 200
                assert tiers() == (tier, tier), tier

            # Any order of delivery, one at a time or all at once with copies, ends the same.
            numbers = itertools.count()
            with ThreadPoolExecutor(12) as pool:
                for left, expected in (("", "free"), ("x", "pro"), ("xy", "enterprise")):
                    for order in itertools.permutations(range(4)):
                        for together in (False, True):
                            name = f"order-{next(numbers)}"
                            Stripe.checkouts.clear()
                            account = register(name), name
                            events = []
                            for sub, tier in (("x", "pro"), ("y", "enterprise")):
                                status = "active" if sub in left else "canceled"
                                events += [paid(Stripe.buy(name, name + sub, tier, status=status)),
                                           ended(name + sub)]
                            batch = [events[i] for i in order]
                            answers = pool.map(deliver, batch * 3) if together else map(deliver, batch)
                            assert set(answers) == {200}
                            assert tiers(*account) == (expected, expected), (order, together)

            # A check that was slow to hear from Stripe doesn't undo a newer one.
            slow = register("slow"), "slow"
            event = paid(Stripe.buy("slow", "sub_slow"))
            assert deliver(event) == 200
            with ThreadPoolExecutor(1) as pool:
                Stripe.delay = 0.5
                answer = pool.submit(deliver, event)
                eventual(lambda: redis_get("stripe_check:slow") == "2", "no second check")
                time.sleep(0.1)
                Stripe.status["sub_slow"], Stripe.delay = "canceled", 0
                assert deliver(ended("sub_slow")) == 200
                assert answer.result() == 200
            assert tiers(*slow) == ("free", "free")

            def set_tier(*args):
                return subprocess.run([binary, "set-tier", *args], capture_output=True, env={
                    "HERALD_REDIS_URL": f"redis://127.0.0.1:{redis_port}/"}).returncode

            # An account that paid before subscriptions were recorded, twice.
            old = register("old"), "old"
            for number in range(60):  # enough checkouts of others to need a second page
                Stripe.buy("other", f"sub_other_{number}", status="canceled")
            assert set_tier("old", "enterprise") == 0
            Stripe.buy("old", "sub_old", "enterprise", status="canceled")
            Stripe.buy("old", "sub_new", "pro")
            assert deliver(ended("sub_old")) == 200
            assert tiers(*old) == ("pro", "pro")

            # An account whose registration was interrupted before its key could be found by name.
            legacy = register("legacy"), "legacy"
            event = paid(Stripe.buy("legacy", "sub_legacy"))
            redis_cli("DEL", "customer_apikey:legacy")
            redis_cli("SET", "apikey:copy", redis_get("apikey:" + legacy[0]))
            held = stored(*legacy)
            assert deliver(event) == 500, "two accounts with one name"
            assert stored(*legacy) == held and redis_get("customer_apikey:legacy") == ""
            redis_cli("DEL", "apikey:copy")
            assert deliver(event) == 200
            assert tiers(*legacy) == ("pro", "pro")
            assert redis_get("customer_apikey:legacy") == legacy[0]
            assert deliver(paid(Stripe.buy("nobody", "sub_nobody"))) == 404

            # Stripe answers, but not clearly: nothing changes until an answer is whole.
            def garbled(event, account, *changes):
                held = stored(*account), redis_keys()
                for change in changes:
                    Stripe.garble = staticmethod(change)
                    assert deliver(event) == 500, change
                    assert (stored(*account), redis_keys() - held[1]) == (held[0], set()), change
                Stripe.garble = None
                assert deliver(event) == 200

            def each(**fields):
                return lambda answer: [c.update(fields) for c in answer.get("data", ())]

            lists = (lambda a: a.pop("data", a.pop("status", None)),
                     lambda a: a.update(data=None, status=None),
                     lambda a: a.pop("has_more", a.pop("status", None)),
                     lambda a: a.update(data=[], has_more=True, status=None),
                     each(client_reference_id=7), each(id=None),
                     lambda a: [c.pop("client_reference_id") for c in a.get("data", ())])
            fresh = register("garbled"), "garbled"
            assert set_tier("garbled", "pro") == 0
            Stripe.buy("garbled", "sub_garbled", "pro")
            garbled(ended("sub_garbled", "customer.subscription.updated"), fresh, *lists,
                    each(subscription="sub_else"), each(payment_status=None), each(metadata={}),
                    lambda a: a.update(data=a["data"] + [dict(a["data"][0], client_reference_id="x")])
                    if a.get("data") else None)
            garbled(paid(Stripe.checkouts[-1]), fresh,
                    *(lambda a, s=status: a.update(status=s) for status in (None, 1, "new")),
                    lambda a: a.update(id="sub_else"),
                    *(lambda a, i=items: "items" in a and a.update(items=i) for items in (
                        None, {}, {"has_more": False}, {"has_more": False, "data": []},
                        {"data": [{"price": {"id": prices["standard"]}}]},
                        {"has_more": True, "data": [{"price": {"id": prices["standard"]}}]},
                        *({"has_more": False, "data": [{"price": {"id": prices["standard"]}}, item]}
                          for item in ({}, {"price": None}, {"price": {"id": None}}, {"price": {"id": ""}})))))
            assert tiers(*fresh) == ("pro", "pro")
            Stripe.buy(None, "sub_unrelated", status="canceled")
            assert deliver(ended("sub_unrelated")) == 200

            # The operator's comparison names who has more than they pay for, and only reads.
            register("gift")
            assert set_tier("gift", "enterprise") == 0
            register("puzzle")
            assert set_tier("puzzle", "pro") == 0
            Stripe.buy("puzzle", "sub_puzzle", status="new")

            def snapshot():  # DUMP gives the whole value of a key of any type
                return {name: redis_dump(name) for name in redis_keys()}

            def compare(**changes):
                run = subprocess.run([binary, "paid-accounts"], capture_output=True, text=True,
                                     timeout=60, env=dict(environment, **changes))
                # An account's line begins with its quoted name, and a log line doesn't.
                return run.returncode, [x for x in run.stdout.splitlines() if x[0] == '"']

            held = snapshot()
            code, lines = compare()
            assert code == 1, "an account that couldn't be compared passed for a clean result"
            assert snapshot() == held, "a comparison wrote something"
            assert '"puzzle" has pro and pays for something unclear in Stripe' in lines, lines
            assert '"gift" has enterprise and pays for free' in lines, lines
            assert '"garbled" has pro and pays for pro' in lines, lines
            assert '"old" has pro and pays for pro' in lines, lines
            # It comes after the one that couldn't be compared.
            assert lines[-1].startswith('"tier-sample" has pro'), lines
            assert not any('"slow"' in line for line in lines), lines
            Stripe.status["sub_puzzle"] = "active"
            code, lines = compare()
            assert code == 0 and '"puzzle" has pro and pays for pro' in lines, lines

            # Part of the accounts is no answer, and the Stripe key goes nowhere else.
            with ThreadingTCPServer(("127.0.0.1", 0), BrokenScan) as broken:
                broken.daemon_threads, broken.redis_port, broken.failed = True, redis_port, False
                threading.Thread(target=broken.serve_forever, daemon=True).start()
                url = f"redis://127.0.0.1:{broken.server_address[1]}/"
                assert compare(HERALD_REDIS_URL=url) == (1, []) and broken.failed
                broken.shutdown()
            for url in ("http://127.0.0.1:80@stripe.invalid", "https://stripe.invalid", "x"):
                code, lines = compare(STRIPE_API_URL=url)
                assert code not in (0, 1) and not lines, (url, code, lines)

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
            stripe.shutdown()


if __name__ == "__main__":
    exercise(str(Path(sys.argv[1]).resolve()))
    print("Stored tiers change only as documented.")
