# Herald and Agora: product boundary and incremental integration

## Decision proposed

Herald is the communications/routability product: receive and deliver
communications for explicitly selected personas, including but not limited to
collaboration MCP. Agora is the attention product: turn authorized observations
into owner-visible source status, context, commitments, work and decisions.
Neither product owns the other's authority. Do not extract an Agora connector
merely because its name contains MCP, Slack, or HTTP.

The requested hosted direction is Wander GCP alongside Agora, individual Wander
SSO, separate persona identity and usage reporting. Payments UI is not in scope.
These are target requirements, not evidence of currently deployed capabilities.

## Current source evidence

| Source pin | Existing responsibility |
| --- | --- |
| Bianor master `34aab4088d30485a2bc2aaf30c23ca2f7d661861` | README and SPEC already call the product Herald. The Rust workspace has herald-server and herald-cli. SPEC describes an asynchronous webhook relay with opaque payloads, queue receipt, delivery and acknowledgement. The server includes queue, ingest, agent, websocket and registration components, and an existing billing component. The CLI includes polling/streaming and handler components. |
| Agora release `8b18d13d414d48e57f4f0be28eb267ac32039b46` | `worker/scripts/owner-incoming-journal.ts`, `owner-incoming-provider-read.ts`, `owner-incoming-recurring.ts`, and `owner-incoming-runtime.ts` are source observation and upkeep; `worker/src/domain/source-adapter.ts`, `source-feed.ts`, `source-receipts.ts` and `source-items.ts` support source-domain projection; `owner-living-capture.ts` and `owner-living-update.ts` are attention narrative. Board actions/approvals, source/artifact/advisory board and view models are Agora product domain. |

The overlap is the ingress/delivery boundary, not a shared data owner.
Agora's provider-specific selected observations (Slack, Gmail, Linear, Figma,
Calendar and Drive) currently combine source-data retrieval or normalization
with attention presentation. They are not generic communications queues.
Agora's MCP surface also includes product-specific actions and state: the
protocol name does not make those tools Herald responsibilities.

## Responsibility and dependency direction

| Responsibility | Owner |
| --- | --- |
| External communication enrollment and delivery lifecycle; persona endpoint identity; transport usage count and availability | Herald |
| Owner-scoped selected source observation, provenance, coverage, freshness and bounded reconciliation | Agora |
| Attention feed, evidence, commitments, tasks, review/decision presentation | Agora |
| Source-specific read consent and its approved storage boundary | The existing owning integration; not moved by this document |
| Individual user authentication | Approved organization identity boundary; independent product session |
| Persona and communication membership/visibility | Explicitly approved Herald product scope; not equivalent to a user login |
| Approval, authority or actual action authorization | Existing owning system; receipt delivery confers none |

Herald can expose a separately reviewed communications delivery interface.
An Agora consumer may later accept a narrow receipt/observation through its
existing approved source-domain boundary. Dependency is consumer to provider:
Herald does not import or write Agora boards, approvals, or source journals;
Agora does not become the relay's queue or identity provider. A delivery receipt
means transport observed, not source authenticity, accepted progress, approval,
or a successful external business action.

Existing provider connectors remain where they are until a concrete, independently
reviewed interface demonstrates equivalent source authorization, provenance,
revocation and coverage. Keep source-specific payload handling with the owner;
do not expand Herald's existing opaque relay into unrestricted content access.

## Cloud-first collaboration and worker acceptance

The product direction is cloud-first: a closed engineer laptop must not prevent
authorized work from being recorded, observed or continued by an approved
cloud worker. The laptop is an optional access and authoring client, not the
durable coordinator or the default worker host. Agora owns the engineer's
durable work/attention view; Herald delivers a recipient-scoped, non-sensitive
wake or communication envelope. A wake hint is not a task authorization or
instruction to execute. The approved task owner and execution system remain
responsible for task eligibility, scope and accountable outcomes.

A first bounded worker interface is an explicitly typed `validate_pr` request
with an immutable repository/PR/head and canonical request identity. Only
known task types and permitted parameters are eligible for independently
authorized handling. The execution service, not the transport, must check
owner scope, fixed admission policy and current head. No arbitrary command,
prompt expansion, authority transfer, automatic merge, external destination
or credential propagation follows from the message. A cloud job may be
ephemeral; its work and evidence must be durable outside its lifecycle.
Existing native Factory launch and authorization controls are unchanged.

Acceptance distinguishes separate observable facts:

| Evidence | Establishes | Does not establish |
| --- | --- | --- |
| Durable typed receipt | Exact event/request scope recorded | Worker launched or running |
| Independently observed execution start | Exact bounded job started | Actual meaningful work on the PR |
| Current attributable progress or heartbeat | Fresh explicit observation of that execution | Acceptance, indefinite liveness, or completion |
| Terminal worker result | Exact execution ended with recorded disposition | Accepted validation, review approval or merge |
| Separate validation and acceptance receipt | Exact candidate evidence and owning review disposition | Deployment or future worker availability |

A duplicate delivery must not imply a second execution. An ambiguous lost
response or expired observation remains unknown until an authorized
authoritative readback establishes its outcome. A subsequent authorized
worker, receipt consumer and UI must not conflate stale, unverified or
unavailable observations with active work or successful completion.

A bounded synthetic cloud-job launcher pilot has demonstrated job execution;
it did not validate a real PR or establish continuous worker attendance.
The local fixture envelope, mock lifecycle and receipt correlation examples
specify metadata boundaries only. The real Factory-backed acceptance still
requires a separately authorized exact typed task, genuinely attributable
start, progress and terminal receipts, and downstream accepted result.
A laptop-off journey is only delivered when that complete scoped flow is
observed without local laptop availability; no deployment or runtime change
follows from this document.

## Incremental delivery, ordered by actual prerequisites

1. Complete the currently separate Herald work on persona/product login, local
   communications and usage presentation through its own ordinary gates.
   Retain known limitations. The existing billing component is an inventory
   fact, not a mandate to enable a payments UI or remove metering.
2. Agree on a nonsecret, synthetic communication receipt schema and a
   separate source observation representation. Record immutable source/product
   identity, availability, scope and disposition; distinguish transport receipt
   from verified owner-scoped accepted observation. No provider content, raw
   credential or permission material in the cross-product status report.
3. Demonstrate both sides independently with fabricated metadata: an explicit
   allowed persona's delivery appears in its own Herald usage report; Agora
   can present an authorized observation without claiming new acceptance.
   Unknown, stale, declined or unrelated records must remain distinct. Do not
   simulate success by borrowing identities or changing membership.
4. Only after the approved actual hosted identity and resource boundary exists,
   choose one existing communication use case and replace only the redundant
   transport seam, if it is demonstrably redundant. Compare existing and new
   source coverage and receipts in an isolated qualification; maintain the
   current route until exact equivalent behavior is proven. No automatic
   migration, cross-user visibility expansion or activation follows from
   this plan.

## Acceptance and exclusions

- User can distinguish an individual account from a separate communication
  persona, and see recorded usage and actual delivery/availability evidence
  with freshness; absent records are unknown, not zero.
- A communication acknowledged by Herald is not proof that Agora has accepted
  or displayed it, and an Agora observation is not authority to send.
- No payment UI, provider credential transfer, broad access change, live
  resource creation, or new cross-user routing is proposed in this patch.
- This is an architecture decision proposal for the existing repo. It does not
  alter existing SSO/MCP/connector branches, deployment, native workflow,
  identity implementation, or any held qualification.
