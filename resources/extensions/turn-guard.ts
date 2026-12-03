/**
 * turn-guard — the mechanical read-only enforcement for scoping/planning
 * turns. Loaded explicitly on turn pi nodes (never on implementation nodes).
 * Two independent layers, so a lost `--tools` argument never reopens the
 * surface on its own:
 *
 * 1. Write-capable built-in tools (bash, edit, write, powershell) are blocked
 *    outright — a turn can never mutate the workspace copy, run git, or reach
 *    the network through a shell.
 * 2. Read-family tools (read, grep, find, ls) are path-confined to the
 *    workspace copy: any path resolving outside it is blocked, so worker
 *    credential files (~/.config/factory tokens, zeroshot state) stay
 *    unreachable even though pi's read tool itself is not confined.
 *
 * The remaining exfiltration channel is the agent's own final response; the
 * confinement exists so there is nothing sensitive within reach to leak.
 */

import { realpathSync } from "node:fs";
import { resolve, sep } from "node:path";
import { isToolCallEventType, type ExtensionAPI } from "@earendil-works/pi-coding-agent";

const READ_TOOLS = ["read", "grep", "find", "ls"] as const;

function realpathOrSelf(p: string): string {
	try {
		return realpathSync(p);
	} catch {
		return p; // nonexistent paths: lexical resolution is all we have
	}
}

export default function (pi: ExtensionAPI) {
	let root: string | undefined;

	pi.on("tool_call", async (event, ctx) => {
		if (!root) {
			// The workspace copy root, canonicalized once — macOS /tmp is itself
			// a symlink, and the copy can sit under it.
			root = realpathOrSelf(resolve(ctx.cwd));
		}
		// Deny-by-default: anything outside the four read-only built-ins is
			// blocked — the known write tools AND any custom/codemode/MCP tool
			// that configuration drift might one day declare. One exception
			// carved out below: zeroshot's session-injected typed-output tool,
			// which is the turn's designed egress and carries no workspace or
			// credential access at all.
		const toolName = (event as { toolName?: string }).toolName ?? "";
		const isReadTool = (READ_TOOLS as readonly string[]).includes(toolName);
		if (!isReadTool) {
			if (toolName.toLowerCase().replace(/_/g, "") === "structuredoutput") {
				return undefined;
			}
			return {
				block: true,
				reason:
					`turn-guard: '${toolName}' is unavailable in scoping/planning turns — ` +
					"they are read-only over the workspace copy; your output is the typed final response",
			};
		}
		for (const name of READ_TOOLS) {
			if (isToolCallEventType(name, event)) {
				const input = event.input as { path?: string };
				const p = input.path ?? ".";
				const resolved = realpathOrSelf(resolve(ctx.cwd, p));
				if (resolved !== root && !resolved.startsWith(root + sep)) {
					return {
						block: true,
						reason:
							`turn-guard: '${p}' resolves outside the workspace copy — ` +
							"turns may only read the copied repository",
					};
				}
			}
		}
		return undefined;
	});
}
