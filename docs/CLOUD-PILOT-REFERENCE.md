# Fixed synthetic Cloud Run Jobs pilot reference

This is an inert reference for reproducing the already qualified no-data
sample configuration, not an infrastructure deployment or runner. The
actual project, region and dedicated no-data workload identity remain
operator-selected and independently reviewed. No resource, IAM grant, API,
public endpoint, token or new execution is created by the example.

The only supported workload is the digest-pinned official sample. There
is one task and one parallel slot, one CPU and 512Mi memory, a 60-second task timeout,
zero retries,
and no caller arguments, command override, environment, secret mount,
network configuration or public ingress. The identity must have no data
access; the reference cannot verify that property. Do not import a daily
or production workload into the sample configuration, or treat this
manifest as permission to deploy.

The pilot demonstrates bounded external execution only. It has no actual PR
access, durable Factory worker/validation integration, or causal acceptance
receipt for a real task. A provider start/terminal receipt is distinct from a
verified result, actual meaningful work or accepted delivery.

The reference JSON is deliberately not an apply-ready resource. Placeholders
identify the human-verified resource boundary and are not expanded by this
repository. The static test checks the closed attribute set, official sample digest and
limits.

```sh
python -m unittest discover -s examples -p 'test_cloud_pilot_reference.py'
```
