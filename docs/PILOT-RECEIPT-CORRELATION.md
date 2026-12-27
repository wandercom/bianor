# Synthetic pilot receipt correlation

This standalone consumer-side fixture compares an explicitly supplied
observation for the one fixed Cloud Run pilot descriptor
`wander-factory / us-central1 / bianor-worker-launch-pilot` to a normalized
fabricated validate_pr event. It calls no Google API or command, creates
no job, and does not launch validation. It cannot establish actual provider
start/finish or authenticity from caller text. A mock ledger phase is not a
provider observation.

An observation must carry the event ID, normalized request ID and digest,
the exact job descriptor, execution identity, start and finish timestamp,
and explicit terminal succeeded/failed state. Unrecognized fields, missing
binding, unknown or contradictory timing, stale envelope head or wrong
job scope are refused. The output preserves the caller-declared provider
observation and a digest, records provider_verified=false, and never claims
actual validation started, an accepted result, authority or external effect.
No actual PR or real workload is accepted by the fixture envelope.

A separate authorized operator must obtain actual provider receipt through
the ordinary provider interface, and must independently demonstrate that
the event/digest association was recorded at execution submission, not
attached after the fact. The fixture cannot establish that association by
itself or confer authority to submit another execution.

```sh
python -m unittest discover -s examples -p 'test_pilot_receipt_correlation.py'
```
