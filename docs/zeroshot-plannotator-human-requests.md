# Zeroshot human requests and external answer channels

## Scope and evidence

This note records the system behavior and integration interfaces discussed for Zeroshot human-request nodes, Plannotator Inbox, and GitHub Issue comments. It distinguishes published system contracts from integration behavior that has not been implemented or tested here.

The `factory-config` repository at the inspected revision pins Zeroshot `17.5.0` in [`nix/packages.nix`](../nix/packages.nix). References to Zeroshot's `current` documentation describe the published documentation at the time of research; the pinned binary was not run to verify every documented behavior.

## Zeroshot request node

- The documented graph worker is `builtin.request.ask@1`. It is a request-verifier worker, configured in a RuntimePlan with a request binding (`{"kind":"request"}`). [Ask a person](https://the-open-engine.github.io/zeroshot/current/guides/ask-a-person/)
- The verifier input contract has one required string field named `text`. The graph declares the answer signals and output fields. The documented output is a flat record of scalar fields; signals are finite enum labels. [GraphSpec contract](https://the-open-engine.github.io/zeroshot/current/reference/graph-spec/), [Ask a person](https://the-open-engine.github.io/zeroshot/current/guides/ask-a-person/)
- On reaching a request, Zeroshot records the request and suspends the attempt/run. A person supplies an answer through `zeroshot answer`; a suspended run continues through a successor. Earlier completed nodes are not rerun. [Ask a person](https://the-open-engine.github.io/zeroshot/current/guides/ask-a-person/)
- The answer contains the declared signals and required output fields and is validated against that request's contract. The request has an identity; concurrent or repeated requests can require specifying the request/part identity when answering. [Ask a person](https://the-open-engine.github.io/zeroshot/current/guides/ask-a-person/)
- The documented default deadline is seven days; the maximum is 30 days. Timeout is represented as a request error that the graph can route. [Ask a person](https://the-open-engine.github.io/zeroshot/current/guides/ask-a-person/)
- Requests can occur inside supported graph structures including sequences, choices, loops, parallel groups, and maps. Parallel branches may continue while a request branch is waiting. [Ask a person](https://the-open-engine.github.io/zeroshot/current/guides/ask-a-person/)
- Zeroshot documents worker resolution through a `WorkerRegistry` and a portable worker-binding architecture. Its current portable-bindings reference says no portable worker binding implementation is shipped. Graph node kinds are specified by the closed GraphSpec contract; the reviewed documentation does not describe a drop-in API for registering new node kinds. [Portable worker bindings](https://the-open-engine.github.io/zeroshot/current/reference/cluster/portable-bindings/), [GraphSpec contract](https://the-open-engine.github.io/zeroshot/current/reference/graph-spec/)
- Zeroshot v17.5.0 release notes include support for checkpoint waits and requests inside parallel groups. [v17.5.0 release](https://github.com/the-open-engine/zeroshot/releases/tag/v17.5.0)

## Plannotator Inbox

- Plannotator Inbox is an agent-facing message and review interface. An agent can send a message containing a `:::question` block; the person answers in the Inbox. The reply is added to the thread as a new message. For supported agent integrations, replies are delivered as a new session turn; other clients can read the thread later. [Inbox reference documentation](https://plannotator.ai/docs/reference/inbox/)
- The documented `send_message` tool can address an existing thread using a message ID (`reply_to`) and may include question blocks. `read_thread` reads the thread transcript and replies. [Inbox tool API reference](https://github.com/backnotprop/plannotator/blob/main/apps/marketing/src/content/docs/reference/inbox.md)
- The CLI supports `plannotator inbox call [--session <id>] <action> [<json> | -]` to invoke one Inbox action and return JSON. Its implementation forwards an MCP `tools/call` request to the Inbox process at a loopback address. It is a local CLI client, not a general webhook endpoint. [Inbox agent guide](https://github.com/backnotprop/plannotator/blob/main/docs/agent-guides/inbox.md), [`inbox call` implementation](https://github.com/backnotprop/plannotator/blob/main/apps/hook/server/inbox-call-command.ts)
- Inbox thread history is stored by Plannotator on the machine running the Inbox. The UI can be made available to the owner's other devices over their tailnet; the Inbox's agent/MCP interfaces remain local to the host. [Inbox reference documentation](https://plannotator.ai/docs/reference/inbox/)
- A reply notification/wake is associated with an agent session. Thread reads can also recover replies later. The documented Inbox CLI/MCP interface does not define a general external HTTP webhook for arbitrary application processes. [Inbox reference documentation](https://plannotator.ai/docs/reference/inbox/)

## GitHub Issue comments

- GitHub's REST API can list Issue comments with `GET /repos/{owner}/{repo}/issues/{issue_number}/comments` and create one with `POST /repos/{owner}/{repo}/issues/{issue_number}/comments`. The create request has a required `body`; the endpoint documentation does not specify an idempotency-key parameter. The same endpoints apply to pull requests because every pull request is also an issue. [REST API: Issue comments](https://docs.github.com/en/rest/issues/comments)
- GitHub's `issue_comment` webhook event includes `created`, `edited`, and `deleted` actions, among others. A `created` delivery includes the comment and issue objects. [Webhook events and payloads](https://docs.github.com/en/webhooks/webhook-events-and-payloads)
- Webhook deliveries include an `X-GitHub-Delivery` GUID. GitHub's webhook guidance describes using it to recognize duplicate or replayed deliveries; a redelivery retains the original delivery ID. When a webhook secret is configured, the request includes `X-Hub-Signature-256` for validating the payload. [Webhook delivery headers and events](https://docs.github.com/en/webhooks/webhook-events-and-payloads), [Webhook best practices](https://docs.github.com/en/webhooks/using-webhooks/best-practices-for-using-webhooks)

## Round-trip integration properties

The following describes the adapter pattern considered in this discussion; no connector is present in this repository and no end-to-end integration was tested.

- An adapter can associate a Zeroshot request with an external conversation using a stable key containing the target and run identity plus the request/part identity, and retain the destination's message/thread/comment identifier.
- The adapter can present the request text and declared answer options/fields in the external channel, then translate a reply into the signals and output expected by Zeroshot.
- For Plannotator, the documented send/read operations provide message and thread IDs; a reply can be recovered by rereading the associated thread. The API does not provide a generic webhook to notify an arbitrary Zeroshot process.
- For GitHub, an adapter can publish an Issue comment through the REST API and receive `issue_comment` webhooks. The webhook delivery ID identifies a webhook delivery, not the associated Zeroshot request; correlating a comment to a request requires request identity to be represented or stored separately.
- Because the external channel and Zeroshot are separate systems, an adapter has to retain correlation and processing state and reconcile uncertain outcomes against Zeroshot's request/run state. A delivery notification alone does not establish that Zeroshot accepted an answer.
- End-to-end exactly-once behavior across independent systems is not documented by either product. A bridge can deduplicate/reconcile its own operations, but the reviewed APIs do not document a shared transaction spanning the channel and Zeroshot.

## Sources

- Zeroshot, [Ask a person](https://the-open-engine.github.io/zeroshot/current/guides/ask-a-person/)
- Zeroshot, [GraphSpec contract](https://the-open-engine.github.io/zeroshot/current/reference/graph-spec/)
- Zeroshot, [Portable worker bindings](https://the-open-engine.github.io/zeroshot/current/reference/cluster/portable-bindings/)
- Zeroshot, [v17.5.0 release notes](https://github.com/the-open-engine/zeroshot/releases/tag/v17.5.0)
- Plannotator, [Inbox reference documentation](https://plannotator.ai/docs/reference/inbox/)
- Plannotator, [Inbox agent guide](https://github.com/backnotprop/plannotator/blob/main/docs/agent-guides/inbox.md)
- Plannotator, [Inbox tool API reference](https://github.com/backnotprop/plannotator/blob/main/apps/marketing/src/content/docs/reference/inbox.md)
- GitHub, [REST API: Issue comments](https://docs.github.com/en/rest/issues/comments)
- GitHub, [Webhook events and payloads](https://docs.github.com/en/webhooks/webhook-events-and-payloads)
- GitHub, [Webhook best practices](https://docs.github.com/en/webhooks/using-webhooks/best-practices-for-using-webhooks)
