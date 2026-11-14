/**
 * factory-common — the shared, audited extension loaded on every factory Pi
 * node. It is deliberately tiny: an append-only audit line per session and two
 * tools that run the project's own `factory:prepare` / `factory:check` devenv
 * tasks inside the job checkout. It registers nothing else, opens no UI, and
 * does not touch sessions, hooks, or model/provider plumbing that Zeroshot
 * owns. Headless-safe: every code path works under --mode json.
 */

import { appendFileSync, mkdirSync } from "node:fs";
import { dirname } from "node:path";
import { Type } from "typebox";
import { defineTool, type ExtensionAPI } from "@earendil-works/pi-coding-agent";

const AUDIT_LOG = process.env.FACTORY_AUDIT_LOG ?? "";
const ROLE = process.env.FACTORY_ROLE ?? "node";
const CHECK_TIMEOUT_MS = 30 * 60 * 1000; // project checks can compile for a while
const CHECK_MAX_BUFFER = 8 * 1024 * 1024;

function audit(line: string): void {
	if (!AUDIT_LOG) return;
	try {
		mkdirSync(dirname(AUDIT_LOG), { recursive: true });
		appendFileSync(AUDIT_LOG, `${new Date().toISOString()}\t${ROLE}\t${line}\n`);
	} catch {
		// Audit must never break a node.
	}
}

function makeTaskTool(pi: ExtensionAPI, task: "factory:prepare" | "factory:check") {
	const name = task === "factory:check" ? "factory_check" : "factory_prepare";
	return defineTool({
		name,
		label: name,
		description:
			`Run the project's \`${task}\` devenv task inside this job checkout ` +
			`and return its output. This is the canonical way to prepare or verify ` +
			`the workspace; do not improvise alternative check commands.`,
		parameters: Type.Object({}),
		async execute(_toolCallId, _params, signal, _onUpdate, ctx) {
			const started = Date.now();
			const result = await pi.exec(
				"devenv",
				["--profile", "factory", "tasks", "run", task],
				{
					cwd: ctx.cwd,
					signal,
					timeout: CHECK_TIMEOUT_MS,
					maxBuffer: CHECK_MAX_BUFFER,
				},
			);
			const secs = Math.round((Date.now() - started) / 1000);
			audit(`${name} exit=${result.code} killed=${result.killed} ${secs}s`);
			const out = [result.stdout, result.stderr]
				.filter((s) => s && s.trim().length > 0)
				.join("\n--- stderr ---\n");
			const status = result.killed
				? `KILLED (timeout/abort after ${secs}s)`
				: result.code === 0
					? "OK"
					: `FAILED (exit ${result.code})`;
			return {
				content: [
					{
						type: "text" as const,
						text: `${task} ${status}\n\n${out || "(no output)"}`,
					},
				],
				details: { code: result.code, killed: result.killed, truncated: result.truncated },
			};
		},
	});
}

export default function (pi: ExtensionAPI) {
	pi.registerTool(makeTaskTool(pi, "factory:prepare"));
	pi.registerTool(makeTaskTool(pi, "factory:check"));
	pi.on("session_start", async () => {
		audit(`session_start cwd=${process.cwd()} mode=${process.env.PI_MODE ?? ""}`);
	});
}
