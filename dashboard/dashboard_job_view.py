"""Job-detail page rendering from already-read worker data."""
from __future__ import annotations

import json
from urllib.parse import quote

from libexec import factory_status
from .dashboard_assets import LOG_JS
from .dashboard_render import badge, button, esc, hidden, link


def job_detail(*, j, job_id, detail, nonce):
    """Render one job page. `detail` carries the worker reads the page
    needs — snapshot, resolved run, status, checkpoints — so this
    function renders and never reads."""
    head = (
        f"<h2>{link(j['issue_url'], f'{j["repo"]}#{j["issue_number"]}')}"
        f" · attempt {j['attempt']} · {badge(j['state'])}</h2>"
    )

    snap_html = ""
    if j["job_dir"]:
        snap = detail.snapshot
        if "_error" in snap:
            snap_html = (
                f'<div class="err">worker snapshot: {esc(snap["_error"])}</div>'
            )
        else:
            receipt = snap.get("receipt") or {}
            meta = snap.get("meta") or {}
            rows = []
            for k in ("state", "runId", "submissionKey", "note", "updatedAt"):
                if receipt.get(k):
                    rows.append((f"receipt.{k}", esc(receipt[k])))
            for k in (
                "featureBranch",
                "deliveryHead",
                "workspace",
                "baseSha",
                "createdAt",
            ):
                if meta.get(k):
                    rows.append((k, esc(meta[k])))
            if not rows:
                rows.append(("files", "no receipt/meta yet"))
            snap_html = (
                "<dl class='kv'>"
                + "".join(f"<dt>{k}</dt><dd>{v}</dd>" for k, v in rows)
                + "</dl>"
            )
        snap_html = (
            f"<h2>worker snapshot "
            f"<a class='btn small' "
            f"href='/job/{job_id}?refresh=1'>refresh</a></h2>" + snap_html
        )
    else:
        snap_html = (
            '<div class="notice">no job_dir yet — '
            "job has not staged on the worker</div>"
        )

    # One run id for the whole page: the worker receipt is the truth
    # for a bound run, the coordinator row is the fallback. If both
    # exist and disagree the operator sees the drift and resume is
    # disabled rather than acting on one run while viewing another.
    if detail.drift:
        receipt = detail.snapshot.get("receipt") or {}
        snap_html += (
            '<div class="err">run id drift: worker receipt has '
            f"<b>{esc(receipt.get('runId') or '')}</b> but the coordinator "
            f"row has <b>{esc(j['run_id'] or '')}</b> — verify before "
            "acting; resume is disabled.</div>"
        )

    # run detail
    run_html = ""
    run_id = detail.run_id
    if run_id:
        if detail.status_error:
            run_html += (
                f'<div class="err">zeroshot status: '
                f"{esc(detail.status_error)}</div>"
            )
        else:
            st = detail.status
            phase = factory_status.extract_phase(st)
            term = factory_status.terminal_result(st)
            urls = factory_status.collect_urls(st)
            run_html += (
                f"<h2>run <span class='mut'>{esc(run_id)}</span>"
                f"</h2><dl class='kv'>"
                f"<dt>phase</dt><dd>{esc(phase or '?')}</dd>"
            )
            if term is not None:
                run_html += (
                    f"<dt>terminal</dt><dd>{esc(factory_status.term_text(term))}</dd>"
                )
            lin = factory_status.get_lineage(st)
            if lin.get("resumedFrom") or lin.get("successorRunId"):
                run_html += (
                    f"<dt>lineage</dt><dd>"
                    f"from {esc(lin.get('resumedFrom'))} → "
                    f"{esc(lin.get('successorRunId'))}</dd>"
                )
            for u in urls:
                run_html += f"<dt>url</dt><dd>{link(u)}</dd>"
            run_html += "</dl>"

        # checkpoints for the resume form
        cps = detail.checkpoints

        log_url = f"/job/{job_id}/log?run={quote(run_id)}"
        run_html += (
            "<h2>logs <a class='btn small' id='logtoggle' "
            "href='#'>raw</a></h2>"
            "<div id='logfilters' class='mut small'>"
            + "".join(
                f"<label><input type='checkbox' data-lv='{lv}' "
                f"checked>{lv}</label> "
                for lv in ("error", "warn", "info", "debug", "trace")
            )
            + "</div>"
            "<div id='log' class='log'></div>"
            "<pre id='lograw' style='display:none'></pre>"
            f"<script>{LOG_JS.replace('__LOGURL__', json.dumps(log_url))}</script>"
        )

        # action forms — resume is disabled on drift so the operator
        # can never act on a run other than the one being shown.
        run_html += "<h2>actions</h2>"
        if detail.drift:
            run_html += (
                '<p class="mut small">resume disabled — '
                "run id drift (see above)</p>"
            )
        else:
            if cps:
                opts = "".join(f"<option>{esc(c)}</option>" for c in cps)
                cp_field = f"<select name='checkpoint'>{opts}</select> "
            else:
                cp_field = (
                    "<input type='text' name='checkpoint' "
                    "placeholder='checkpoint id'> "
                )
            run_html += (
                f"<form class='inline' method='post' action='/action'>"
                f"{hidden(nonce, job_id=j['id'], action='resume')}"
                f"{cp_field}"
                f"<button type='submit'>Resume from checkpoint</button>"
                f"</form>"
            )
        run_html += button(nonce, j, "stop", danger=True)

    # job-level actions by state
    jb = ""
    if j["job_dir"]:
        jb += button(nonce, j, "observe")
        jb += (
            '<p class="mut small">observe reconciles the receipt — '
            "it can replay a frozen submission; it is an explicit "
            "action, never part of a page view. <code>factory "
            "done</code> stays on the worker CLI: its checkout/"
            "receipt deletion is not serialized against "
            "coordinator rework.</p>"
        )

    dbrows = "".join(
        f"<dt>{esc(k)}</dt><dd>{esc(v)}</dd>"
        for k, v in j.items()
        if v not in (None, "")
    )
    body = (
        f"<a href='/'>&larr; overview</a>{head}{snap_html}"
        f"{run_html}{jb}"
        f"<h2>db row</h2><dl class='kv'>{dbrows}</dl>"
    )
    return body
