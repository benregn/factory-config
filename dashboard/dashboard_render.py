"""HTML rendering primitives for the factory dashboard."""
from __future__ import annotations

import html
import re
from datetime import UTC, datetime

from libexec.factory_files import parse_iso
from .dashboard_assets import CSS

def utcnow() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def iso_z(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def ago(ts: str | None) -> str:
    """'1h23m ago' / '12m left' / 'YYYY-MM-DD' — compact table time."""
    dt = parse_iso(ts)
    if not dt:
        return ""
    delta = int((datetime.now(UTC) - dt).total_seconds())
    suffix = "ago"
    if delta < 0:
        delta, suffix = -delta, "left"
    if delta >= 90 * 86400:
        return dt.strftime("%Y-%m-%d")
    if delta >= 86400:
        return f"{delta // 86400}d{delta % 86400 // 3600}h {suffix}"
    if delta >= 3600:
        return f"{delta // 3600}h{delta % 3600 // 60}m {suffix}"
    if delta >= 60:
        return f"{delta // 60}m {suffix}"
    return f"{delta}s {suffix}"


def deadline_cell(ts: str | None) -> str:
    dt = parse_iso(ts)
    if not dt:
        return ""
    delta = int((dt - datetime.now(UTC)).total_seconds())
    h, m = abs(delta) // 3600, abs(delta) % 3600 // 60
    if delta <= 0:
        if -delta >= 90 * 86400:
            return f'<span class="bad">exceeded · {ago(ts)}</span>'
        return f'<span class="bad">exceeded {h}h{m:02d}m ago</span>'
    if delta >= 90 * 86400:
        return dt.strftime("%Y-%m-%d")
    cls = ' class="warn"' if delta < 1800 else ""
    return f"<span{cls}>{h}h{m:02d}m left</span>"


def esc(x) -> str:
    return html.escape("" if x is None else str(x))


_WEB_URL = re.compile(r"https?://", re.I)


def link(url, label=None) -> str:
    """An <a> only for http(s) URLs. Worker-supplied values are untrusted:
    a `javascript:` href would execute in the dashboard origin when
    clicked, so every other scheme renders as plain escaped text."""
    url = url or ""
    if _WEB_URL.match(url):
        return f'<a href="{esc(url)}">{esc(label or url)}</a>'
    return esc(label or url)


def badge(state: str) -> str:
    return f'<span class="badge st-{esc(state)}">{esc(state)}</span>'


def hidden(nonce: str, **fields) -> str:
    """Hidden form fields. Every POST carries the per-process CSRF nonce,
    so it goes in with the rest of the fields."""
    fields["nonce"] = nonce
    return "".join(
        f'<input type="hidden" name="{esc(k)}" value="{esc(v)}">'
        for k, v in fields.items()
    )


def button(nonce: str, job: dict, action: str, danger: bool = False,
           **fields) -> str:
    """One inline POST form for a job action."""
    cls = ' class="danger"' if danger else ""
    return (
        f"<form class='inline' method='post' action='/action'>"
        f"{hidden(nonce, job_id=job['id'], action=action, **fields)}"
        f"<button type='submit'{cls}>{action}</button></form>"
    )


def page(title: str, body: str, refresh: int = 0) -> bytes:
    meta = f'<meta http-equiv="refresh" content="{refresh}">' if refresh else ""
    return f"""<!doctype html><html><head><meta charset="utf-8">
<title>{esc(title)} · factory</title>{meta}
<style>{CSS}</style></head><body><main>
<div class="hdr"><h1>factory</h1><nav>
<a href="/">overview</a><a href="/actions">actions</a>
<a href="/enqueue">enqueue</a></nav></div>
{body}</main></body></html>""".encode()


def confirm_page(action_label: str, command: str, hidden: dict[str, str]) -> str:
    hiddens = "".join(
        f'<input type="hidden" name="{esc(k)}" value="{esc(v)}">'
        for k, v in hidden.items()
    )
    return f"""
<h2>Confirm: {esc(action_label)}</h2>
<div class="notice">This runs, serialized with every other action:</div>
<pre>{esc(command)}</pre>
<form method="post" action="/action">{hiddens}
<input type="hidden" name="confirmed" value="1">
<button class="danger" type="submit">Run it</button>
<a class="btn" href="/">Cancel</a></form>"""
