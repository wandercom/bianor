# Fabricated daemon task-envelope contract: validate_pr

Herald remains an opaque transport. This independent local example is a
consumer-side validation and normalization contract for exactly one task
kind, not a transport endpoint or daemon implementation.

An explicit fabricated envelope supplies request ID, fixture repository,
PR number, exact immutable head and options. The only supported option is
a fixed named fixture validation profile; unknown options are dropped
without retaining their values. Unknown top-level fields, invalid required
fields, wrong declared scope, unsupported profile and stale head are refused.
No actual repository, credentials, arbitrary prompt, executable or callback
is consumed by the handler. No command, provider request or job is started.

The external fixture rules declare the expected repo, PR, current head and
allowed profiles. They are fabricated declarations, not identity, permission
or authority. An exact normalized digest is the receipt of normalization,
not a validation result, launch acknowledgment, review or approval. Retrying
the same request with the same normalized fields returns the same receipt
if supplied the identical prior receipt. A different normalized request with
that prior receipt is refused. The current-head check always precedes retry
readback. A real daemon must use independently trusted current-head and
scope evidence, durable request-ID deduplication and atomic admission with
actual separately authorized processing. This example performs none of that.
There is no durable store, implicit task acceptance, runtime, or external
action.

```sh
python examples/validate_pr_envelope.py < examples/validate_pr_envelope.json
python -m unittest discover -s examples -p 'test_validate_pr_envelope.py'
```
