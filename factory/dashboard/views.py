"""Dashboard screen rendering with explicitly supplied read adapters."""

from __future__ import annotations

from datetime import UTC, datetime

from .render import ago, badge, deadline_cell, esc, iso_z, link, parse_iso


def overview(
    jobs,
    unit,
    probe,
    pending,
    run_table,
    db_path,
    token_refresh_seconds,
    in_flight,
    events,
):
    token = "n/a"
    running = [j for j in jobs if j["state"] in in_flight]
    pushed = [parse_iso(j["token_pushed_at"]) for j in running]
    pushed = [p for p in pushed if p]
    if pushed:
        age = (datetime.now(UTC) - max(pushed)).total_seconds()
        ok = age < token_refresh_seconds * 1.5
        token = (
            f'<span class="{"good" if ok else "bad"}">'
            f"{'fresh' if ok else 'STALE'} "
            f"({ago(iso_z(max(pushed)))})</span>"
        )
    health = (
        f"<div><b>coordinator</b> {esc(unit)}</div>"
        f"<div><b>worker</b> {esc(probe)}</div>"
        f"<div><b>worker token</b> {token}</div>"
        f"<div><b>outbox</b> {pending()} pending</div>"
    )

    def row(j) -> str:
        issue = link(j["issue_url"], f"#{j['issue_number']}") + f" a{j['attempt']}"
        pr = link(j["pr_url"], f"#{j['pr_number']}") if j["pr_number"] else ""
        runid = (j["run_id"] or "")[:8]
        return (
            f"<tr><td><a href='/job/{j['id']}'>"
            f"{esc(j['submission_key'])}</a></td>"
            f"<td>{issue}</td><td>{badge(j['state'])}</td>"
            f"<td class='mut'>{esc(runid)}</td><td>{pr}</td>"
            f"<td>{deadline_cell(j['deadline_at'])}</td>"
            f"<td class='mut small'>{esc(j['fail_reason'] or '')}</td>"
            f"<td class='mut'>{ago(j['updated_at'])}</td></tr>"
        )

    groups = [
        ("needs decision", lambda j: j["state"] == "needs-decision"),
        (
            "in flight",
            lambda j: j["state"] in in_flight or j["state"] in ("claimed", "queued"),
        ),
        ("planning", lambda j: j["state"] in ("scoping", "planning", "parked")),
        ("awaiting review", lambda j: j["state"] == "awaiting-review"),
        ("finished", lambda j: True),
    ]
    seen: set[int] = set()
    sections = []
    for title, pred in groups:
        rows = [j for j in jobs if j["id"] not in seen and pred(j)]
        seen.update(j["id"] for j in rows)
        if not rows:
            continue
        sections.append(
            f"<h2>{title} ({len(rows)})</h2><table>"
            "<tr><th>job</th><th>issue</th><th>state</th><th>run</th>"
            "<th>pr</th><th>deadline</th><th>note</th><th>upd</th></tr>"
            + "".join(row(j) for j in rows)
            + "</table>"
        )
    if not jobs:
        sections.append(
            '<div class="notice">no jobs — is '
            f"{esc(db_path)} the right coordinator.db? "
            "Enqueue one via <a href='/enqueue'>enqueue</a>.</div>"
        )

    # Orphan zeroshot runs (no job row references them).
    orphan = ""
    table = run_table()
    if table is None:
        orphan = (
            '<h2>zeroshot runs</h2><div class="err">'
            "zeroshot list unavailable (worker down?)</div>"
        )
    else:
        known = {j["run_id"] for j in jobs if j["run_id"]}
        runs = [
            r
            for r in table.get("runs", [])
            if isinstance(r, dict) and r.get("runId") not in known
        ]
        if runs:
            lis = "".join(
                f"<tr><td class='mut'>{esc(r.get('runId'))}</td>"
                f"<td>{esc((r.get('status') or {}).get('phase') or r.get('phase') or '')}</td></tr>"
                for r in runs[:20]
            )
            orphan = (
                f"<h2>zeroshot runs not bound to a job "
                f"({len(runs)})</h2><table>{lis}</table>"
            )

    # The coordinator's own log mirror — what it saw and decided. Newest
    # first; runs of the identical line (idle polls) collapse to ×N.  # noqa: RUF003
    groups: list[list] = []
    for e in events():
        if groups and groups[-1][0] == e["line"]:
            groups[-1][1] += 1
        else:
            groups.append([e["line"], 1, e["at"]])
    activity = ""
    if groups:
        activity = (
            "<h2>activity</h2><table>"
            + "".join(
                f"<tr><td class='mut'>{ago(at)}</td><td>{esc(line)}"
                + (f" <span class='mut'>×{n}</span>" if n > 1 else "")  # noqa: RUF001 — deliberate UI glyph
                + "</td></tr>"
                for line, n, at in groups[:30]
            )
            + "</table>"
        )

    body = f'<div class="health">{health}</div>' + activity + "".join(sections) + orphan
    return body
