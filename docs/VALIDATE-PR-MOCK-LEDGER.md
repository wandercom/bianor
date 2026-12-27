# Fabricated validate_pr mock ledger

This local test-only seam demonstrates how an already normalized fixture
request is correlated with an explicit fixture event ID. The only registered
mock is a deterministic in-process counter returning a fabricated completed,
failed or unknown result. Nothing is dispatched to a daemon, command,
provider, client, network, approval, merge or remote endpoint.

A caller-supplied disposable SQLite database is initialized with fixture
tables. An atomic reservation associates one event and normalized request
identity. Identical event or request retries return the recorded phase, and
a conflicting event/request digest or stale head is refused. A separate
mock phase records accepted before simulated started and terminal outcome.
An interrupted accepted/started record or unknown outcome remains recorded
and never invokes the mock again. No automatic recovery is assumed. The
receipt says actual_started=false and external_effects=0 at every phase.
Actual acceptance, authority and trusted current-head evidence are not
provided by this fixture. Only the existing normalization contract's
allowed fields participate in the request digest.

Run the isolated tests (only temporary fabricated databases):

```sh
python -m unittest discover -s examples -p 'test_validate_pr*.py'
```

A separate real deployment must establish actual authenticated event source,
durable trusted custody, named task authority and verified outcome lookup;
this mock never supplies those capabilities.
