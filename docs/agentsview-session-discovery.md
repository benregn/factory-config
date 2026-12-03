# AgentsView session and transcript discovery

This document records the AgentsView CLI, HTTP API, transcript normalization, session-source configuration, and live-update behavior found during documentation and source review. It focuses on AgentsView; other parser projects found during the initial search are omitted.

## Project shape

AgentsView is a local-first application for discovering, parsing, indexing, browsing, searching, and reporting on coding-agent sessions. Its repository describes a Go backend with a Svelte frontend and an optional desktop wrapper. The desktop app, CLI, local HTTP API, session sync, and file watchers use a shared archive under `~/.agentsview/` by default.

The local server listens on `127.0.0.1:8080` by default. It serves the web UI and the HTTP API. The CLI can also be installed and run independently of the desktop UI.

Sources: [repository README](https://github.com/kenn-io/agentsview), [Quick Start](https://github.com/kenn-io/agentsview/blob/main/docs/quickstart.md), [API/session CLI documentation](https://github.com/kenn-io/agentsview/blob/main/docs/session-api.md).

## Pi, OpenCode, and Codex source formats

AgentsView has built-in parsers for all three agents. The documented default roots and source formats are:

| Agent | Default roots | Documented source format |
| --- | --- | --- |
| Pi | `~/.pi/agent/sessions/` | JSONL session files |
| OpenCode | `~/.local/share/opencode/` | SQLite database or `storage/` JSON files |
| Codex | `~/.codex/sessions/` and `~/.codex/archived_sessions/` | JSONL session files |

Provider-specific parsing is used for native layouts. Directory configuration changes discovery roots; it does not add support for an unknown transcript format.

Source: [Session Discovery](https://github.com/kenn-io/agentsview/blob/main/docs/configuration.md#session-discovery).

## Configure session roots

Session roots are configured on the machine running the AgentsView daemon. The HTTP read/list/watch endpoints do not accept a directory argument for ongoing discovery.

Per-provider `dirs` arrays are stored in `~/.agentsview/config.toml`:

```toml
[agents.pi]
dirs = ["/mnt/session-archive/pi"]

[agents.opencode]
dirs = ["/mnt/session-archive/opencode"]

[agents.codex]
dirs = ["/mnt/session-archive/codex"]
```

A non-empty `dirs` array replaces that provider’s default roots. Multiple roots can be listed. Environment variables take precedence over `dirs`; examples documented for these providers include:

- Pi: `PI_CODING_AGENT_SESSION_DIR`, `PI_CODING_AGENT_DIR`, and `PI_DIR`.
- OpenCode: `OPENCODE_DIR`.
- Codex: `CODEX_SESSIONS_DIR` and `CODEX_HOME`.

`agentsview source list --json` reports provider identifiers, default locations, and override names for the installed build. Provider settings and supported alternate homes are also shown in the Session Providers settings section of the UI. Direct edits to `config.toml` are read when the daemon next starts, according to the configuration documentation.

Other source-input paths:

- `POST /api/v1/sessions/sync` accepts a path or session ID for a one-session sync. A path is on the AgentsView server host; a client-local path is not automatically visible to a remote server. The file must match a supported parser format.
- `POST /api/v1/sessions/upload` accepts a JSONL file upload from another machine and stores it under `~/.agentsview/uploads/` before syncing it. Uploading does not add a generic parser for unsupported formats.
- `POST /api/v1/sync` triggers a normal source sync; `POST /api/v1/resync` triggers a full resync. Sync progress is available as a stream, and `GET /api/v1/sync/status` reports status.

Sources: [configuration](https://github.com/kenn-io/agentsview/blob/main/docs/configuration.md), [session sync contract](https://agentsview.io/docs/session-api/#agentsview-session-sync), [session upload](https://github.com/kenn-io/agentsview/blob/main/docs/usage.md#session-upload).

## CLI availability and session commands

The CLI can be installed separately from the desktop app. The docs list `pip install agentsview`, `uvx agentsview`, and standalone installers. On macOS, the desktop app bundles the CLI at `/Applications/AgentsView.app/Contents/MacOS/agentsview`; Homebrew Cask links it into Homebrew’s `bin` directory. The CLI and desktop use the same local archive.

The documented session command group includes:

```sh
agentsview session list --since 7d --json
agentsview session get <session-id> --json
agentsview session messages <session-id> --json
agentsview session tool-calls <session-id> --json
agentsview session export <session-id>
agentsview session sync <path-or-id>
agentsview session watch <session-id>
```

`session messages --json` emits a JSON response with a `messages` array and count/window metadata. It is not the JSONL stream command. `session export` streams the native provider source file and masks detected secrets unless `--reveal` is used. It is not a normalized cross-provider export.

Source: [CLI Reference](https://github.com/kenn-io/agentsview/blob/main/docs/commands.md), [Session API](https://github.com/kenn-io/agentsview/blob/main/docs/session-api.md), [Quick Start](https://github.com/kenn-io/agentsview/blob/main/docs/quickstart.md).

## Normalized session and message records

Each provider parser maps source data to shared AgentsView session/message structures in the archive. The documented common message fields include:

- `ordinal`, `role`, `content`, `timestamp`, `is_system`;
- `thinking_text`, `has_thinking`, and `has_tool_use`;
- model and token-usage fields when the source reports them;
- structured `tool_calls` where available;
- source metadata such as `source_type`, `source_subtype`, and `prompt_source`.

Roles include `user`, `assistant`, `system`, and `tool`. Tool-call records include normalized categories (for example `Bash`, `Read`, `Edit`), while `tool_name` preserves the source’s name. Tool results, result events, tool IDs, and subagent relationships are included when the parser and archive have that information. Provider-specific fields may also be present; missing source data is not inferred as if it were present.

The session detail response contains metadata such as agent, project, timestamps, message counts, health/outcome fields, malformed-line counts, labels, and pull-request links where available. `session messages` and `session tool-calls` are separate reads with pagination/filter options.

Sources: [Session API](https://github.com/kenn-io/agentsview/blob/main/docs/session-api.md), [OpenAPI schema](https://github.com/kenn-io/agentsview/blob/main/openapi.yaml), [normalized parser structures](https://github.com/kenn-io/agentsview/blob/main/internal/parser/types.go).

## Conversation export format

AgentsView has a versioned JSONL conversation export in addition to raw source export. The commands are:

```sh
agentsview export conversations changes --limit 100
agentsview export conversations changes --checkpoint <saved-checkpoint>
agentsview export conversations session <session-id> --text-mode visible
```

The command writes a single-session snapshot as JSONL records: a `header`, session/message change records and text records, optional tool-summary data, and a `trailer`. The contract documents `schema_version: 1`. Message text is emitted in chunks; detected secrets are masked by default, with an explicit `--reveal` option.

Conversation export reads normalized messages from the archive and works for supported agents and imported archive sessions, including sessions whose original source file is unavailable. The exported text path covers user and assistant messages; it omits system and standalone tool-result messages. Separate tool-summary output is aggregate data, not a full sequence of tool inputs and results.

Text modes:

- `stored` exports the archived `content` field; separate thinking and tool fields are omitted, though inline renderings already in `content` remain.
- `visible` exports classified dialogue text without rendered tool-call and reasoning content. When that classification is unavailable in the archive, the export returns an explicit gap rather than inventing text.

The changes listing contains no message text; text is fetched separately. Cursors/checkpoints and message revisions support incremental export and stale-revision detection.

Source: [Conversation Export contract](https://github.com/kenn-io/agentsview/blob/main/docs/conversation-export.md).

## Archive content policy

`archive_content` controls which parsed fields are retained:

| Policy | Documented retained data |
| --- | --- |
| `full` (default) | Parsed messages, reasoning, titles, tools, and results, subject to tool-result category and image settings |
| `transcripts` | Message/thinking text and tool-call metadata; tool inputs and tool results are dropped |
| `usage` | Session/usage/activity metadata and limited content-free boundaries; transcript and tool input/result text is dropped |

Other settings can block selected tool-result categories or drop/offload inline result images. Therefore API output reflects the archive policy and provider parser coverage, not necessarily every item in the source transcript. `usage` policy disables transcript viewing and raw session export.

Source: [Archive content settings](https://github.com/kenn-io/agentsview/blob/main/docs/configuration.md#archive-content).

## HTTP API and live updates

The API uses `/api/v1/` routes. The running server publishes its OpenAPI document at `/openapi.yaml`; `agentsview openapi --yaml` prints the schema embedded in the CLI binary. The Session API documentation describes the CLI/HTTP response contract as additive: fields may be added, and consumers should ignore unknown fields. The installed server’s OpenAPI document identifies its actual endpoints and schema version.

Endpoints relevant to session display include:

| Endpoint | Function |
| --- | --- |
| `GET /api/v1/sessions` | Paginated session listing with filters such as agent, project, machine, and activity time |
| `GET /api/v1/sessions/{id}` | Session details and computed signals |
| `GET /api/v1/sessions/{id}/messages` | Paginated normalized message window; supports direction, ordinal ranges, role filtering, and an around-message window |
| `GET /api/v1/sessions/{id}/tool-calls` | Tool-call records for a session |
| `GET /api/v1/sessions/{id}/timing` | Session timing data |
| `GET /api/v1/sessions/{id}/activity` | Session activity data |
| `GET /api/v1/sessions/{id}/watch` | Per-session Server-Sent Events (SSE) watch |
| `GET /api/v1/events` | General SSE event stream; optional session selectors support session-ready/timing notifications |
| `GET /api/v1/changes/stream?after=<cursor>` | Resumable session/message changes stream; message bodies are fetched separately |

The per-session watch sends an initial timing snapshot when available, `session_updated` notifications, subsequent timing snapshots, and heartbeat events. The CLI `session watch` emits NDJSON wrappers around its watch events; current documented event names are `session_updated` and `heartbeat`. These events notify a consumer that archive state changed; they do not carry the full message body. A consumer reads the changed message window from the messages endpoint.

AgentsView’s dashboard uses SSE to update session views as the archive changes. Live data reflects session files as written and synchronized by AgentsView; it is not model-provider token streaming. Sync and watcher intervals are configurable.

Sources: [Session API](https://github.com/kenn-io/agentsview/blob/main/docs/session-api.md), [Conversation change stream](https://github.com/kenn-io/agentsview/blob/main/docs/conversation-export.md#follow-changes-live), [UI live updates](https://github.com/kenn-io/agentsview/blob/main/docs/usage.md#live-updates), [OpenAPI](https://github.com/kenn-io/agentsview/blob/main/openapi.yaml).

## Network access and authentication

The default listener is loopback-only (`127.0.0.1`). Non-loopback deployments require bearer authentication in current configuration. API requests use `Authorization: Bearer <token>`; the token is stored in the AgentsView config, with environment-variable overrides documented. Host/origin validation and CORS controls also apply.

Native browser `EventSource` cannot set arbitrary request headers. AgentsView’s SSE routes therefore accept a token query parameter as a fallback; the remote-access documentation notes that URL tokens can appear in browser history and proxy logs. The documentation recommends sending a bearer header where the client supports it and filtering query tokens from proxy logs if that fallback is used.

Sources: [Remote Access](https://www.agentsview.io/docs/remote-access/), [Configuration](https://github.com/kenn-io/agentsview/blob/main/docs/configuration.md).

## Source index

- [AgentsView repository](https://github.com/kenn-io/agentsview)
- [CLI Quick Start](https://github.com/kenn-io/agentsview/blob/main/docs/quickstart.md)
- [CLI Reference](https://github.com/kenn-io/agentsview/blob/main/docs/commands.md)
- [Session API](https://github.com/kenn-io/agentsview/blob/main/docs/session-api.md)
- [Session source configuration](https://github.com/kenn-io/agentsview/blob/main/docs/configuration.md#session-discovery)
- [Conversation export format](https://github.com/kenn-io/agentsview/blob/main/docs/conversation-export.md)
- [Remote access and authentication](https://www.agentsview.io/docs/remote-access/)
- [Generated OpenAPI spec](https://github.com/kenn-io/agentsview/blob/main/openapi.yaml)

Documentation on `main` can describe features newer than an installed release. Check that release’s CLI help and `/openapi.yaml` before relying on endpoint or field availability.
