"""Run-log pipeline: bounded remote tail, NDJSON shaping, HTML rows.

This module owns the whole log path after run-id resolution: the remote
compound command, the ``__FACTORY_RC__`` envelope, cutoff classification,
newline-only record splitting, chunk reassembly, payload extraction, and
server-side row rendering. The heuristics are ported from the browser
renderer deliberately; they are producer-convention scar tissue, not a wire
contract.
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from factory.control.transport import FactoryError

from .render import esc

# ------------------------------------------------------------- constants --

RC_MARKER_RE = re.compile(r"__FACTORY_RC__(\d+)\s*$")
CUTOFF_RCS = (124, 137)
MESSAGE_CLIP = 8192
CHUNK_CAP = 16
JOINED_CAP = 65536
SPAN_OPENERS_EXAMINED = 10
SPANS_COLLECTED = 8

LABEL_RE = re.compile(r"^\s*\[([^\]]{1,60})\]\s*")
STRUCTURE_CHARS_RE = re.compile(r'[{}",]')
FRESH_START_RE = re.compile(r"^\s*(?:[A-Z]|\{|\[)")
OPENER_START_RE = re.compile(r"^\s*(?:\{|\[)")
LEADING_SPACE_RE = re.compile(r"^\s*")

_MISSING = object()


def _utf16_len(text: str) -> int:
    """JavaScript's string length: UTF-16 code units, not Unicode code points."""
    return sum(2 if ord(ch) > 0xFFFF else 1 for ch in text)


def _utf16_slice(text: str, units: int) -> str:
    """Slice by UTF-16 units without ever emitting half a surrogate pair."""
    used = 0
    for i, ch in enumerate(text):
        width = 2 if ord(ch) > 0xFFFF else 1
        if used + width > units:
            return text[:i]
        used += width
    return text


@dataclass(frozen=True)
class Item:
    """One shaped output item in stream order.

    ``kind`` is ``noise``, ``record``, ``payload``, ``fragment``, or
    ``cutoff``. Payload and fragment items carry the payload text in ``text``;
    noise rows carry their original unstripped line there.
    """

    kind: str
    rec: dict[str, Any] | None = None
    label: str = ""
    text: str = ""


@dataclass
class _Pending:
    rec: dict[str, Any]
    label: str
    text: str
    chunk_count: int = 1


# -------------------------------------------------------------- envelope --


def build_remote(cfg, runner, t: int, run_id: str, lines: int) -> str:
    """The byte shape of the bounded remote ``zeroshot logs`` pipeline."""
    return (
        f"cd {runner.remote_path(cfg.driver_dir)} && "
        f"{{ timeout -k 2s {t}s "
        f"{runner.remote_path(cfg.devenv_bin)} --profile factory"
        f" shell zeroshot logs {runner.remote_arg(run_id)}"
        f' 2>&1; echo "__FACTORY_RC__$?"; }}'
        f" | tail -n {lines + 1}"
    )


def classify(stdout: str, probe_rc: int, stderr: str = "") -> tuple[str, bool]:
    """Strip the rc marker and classify the producer status.

    Returns ``(tail_text, cutoff)``. Timeout's 124/137 verdicts keep the
    collected tail and mark it as a cutoff; every other nonzero producer
    status is a verb failure.
    """
    m = RC_MARKER_RE.search(stdout)
    if probe_rc != 0 or not m:
        raise FactoryError(f"logs rc={probe_rc}: {stderr.strip()[:300]}")
    rc = int(m.group(1))
    out = stdout[: m.start()].rstrip("\n")
    if rc in CUTOFF_RCS:
        return out, True
    if rc != 0:
        raise FactoryError(f"zeroshot logs exited {rc}: {out[-300:] or '(no output)'}")
    return out, False


def cutoff_annotation(t: int) -> str:
    return f"— stream cut off after {t}s (still live) —"


# --------------------------------------------------------------- parsing --


def _reject_constant(_value: str) -> None:
    raise ValueError("JSON constant")


def _try_json(text: str):
    """json.loads with JSON.parse semantics for NaN/Infinity, or MISSING."""
    try:
        return json.loads(text, parse_constant=_reject_constant)
    except json.JSONDecodeError, ValueError, RecursionError:
        return _MISSING


def _is_container(value) -> bool:
    return isinstance(value, dict | list)


def _compact_json(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _message_text(value) -> str:
    """The message text the pipeline shapes.

    The validate-gated producer sends strings. Absent/null stays empty; any
    other JSON value degrades to compact JSON text rather than JavaScript's
    lossy ``[object Object]`` coercion.
    """
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    return _compact_json(value)


def assemble(text: str) -> list[Item]:
    """Split a log tail into noise, record, payload, and fragment items.

    Chunk reassembly is keyed by the producer's plain-text ``[label]``
    prefix. It joins chunks with no separator, recognizes a fresh message
    start by the same uppercase/opener heuristic the browser used, and
    flushes incomplete end-of-stream pendings only after every complete row.
    """
    items: list[Item] = []
    pend: dict[str, _Pending] = {}

    def flush(key: str) -> None:
        p = pend.pop(key, None)
        if p is not None:
            items.append(Item("fragment", p.rec, p.label, p.text))

    for line in text.split("\n"):
        if not line.strip():
            continue
        parse_line = line[:-1] if line.endswith("\r") else line
        rec = _try_json(parse_line)
        if not isinstance(rec, dict) or not isinstance(rec.get("record"), dict):
            items.append(Item("noise", text=line))
            continue

        record = rec["record"]
        # Assembly never clips: chunks must reassemble byte-for-byte. The
        # 8192-unit clip is render-side only, for plain message cells.
        m = _message_text(record.get("message"))
        lab = ""
        rest = m
        lm = LABEL_RE.match(m)
        if (
            lm
            and not STRUCTURE_CHARS_RE.search(lm.group(1))
            and _utf16_len(lm.group(1)) <= 60
        ):
            lab = lm.group(1)
            rest = m[len(lm.group(0)) :]

        key = "\x00" + lab
        p = pend.get(key)
        if p is not None:
            cand = p.text + rest
            cv = _try_json(cand)
            if _is_container(cv):
                items.append(Item("payload", p.rec, p.label, cand))
                del pend[key]
                continue
            if not FRESH_START_RE.match(rest):
                p.text = cand
                p.chunk_count += 1
                if p.chunk_count > CHUNK_CAP or _utf16_len(p.text) > JOINED_CAP:
                    flush(key)
                continue
            # A clearly-new message starts while the old payload is still
            # unparsable: the old pending can never complete, so it becomes
            # a fragment at this stream position.
            flush(key)

        v = _try_json(rest)
        if _is_container(v):
            items.append(Item("payload", rec, lab, rest))
        elif OPENER_START_RE.match(rest):
            pend[key] = _Pending(rec, lab, rest)
        else:
            items.append(Item("record", rec))

    for key in list(pend):
        flush(key)
    return items


# --------------------------------------------------------------- rendering --


def _match_json(s: str, i: int) -> int:
    """Balanced-bracket match from opener ``i``, string/escape aware.

    Returns the index one past the matching closer, or -1. This intentionally
    mirrors the browser scanner, including its treatment of mismatched closers.
    """
    stack = ["}" if s[i] == "{" else "]"]
    in_string = False
    escaped = False
    j = i + 1
    while j < len(s) and stack:
        c = s[j]
        if in_string:
            if escaped:
                escaped = False
            elif c == "\\":
                escaped = True
            elif c == '"':
                in_string = False
            j += 1
            continue
        if c == '"':
            in_string = True
        elif c == "{":
            stack.append("}")
        elif c == "[":
            stack.append("]")
        elif c in "}]":
            if c != stack[-1]:
                return -1
            stack.pop()
        j += 1
    return -1 if stack else j


def _json_spans(s: str) -> list[tuple[int, int, Any]]:
    """Balanced JSON object/array spans embedded at prose boundaries."""
    out: list[tuple[int, int, Any]] = []
    i = 0
    examined = 0
    while (
        i < len(s) and examined < SPAN_OPENERS_EXAMINED and len(out) < SPANS_COLLECTED
    ):
        c = s[i]
        if c not in "{[":
            i += 1
            continue
        if i and s[i - 1] in "{[:,\"'":
            i += 1
            continue
        examined += 1
        end = _match_json(s, i)
        if end >= 0 and not (end < len(s) and s[end] in "}],:,\"'"):
            value = _try_json(s[i:end])
            if _is_container(value):
                out.append((i, end, value))
                i = end
                continue
        i += 1
    return out


def _scalar(value) -> tuple[str, str]:
    if isinstance(value, str):
        return f'"{value}"', "jv js"
    if value is None:
        return "null", "jv jn"
    return _compact_json(value), "jv jn"


def _tree_items(value, depth: int) -> str:
    rows = []
    if isinstance(value, list):
        entries = list(enumerate(value))
        array = True
    else:
        entries = list(value.items())
        array = False
    for key, val in entries:
        kk = f"[{key}]" if array else str(key)
        if isinstance(val, dict | list):
            n = len(val)
            shape = f"[{n}]" if isinstance(val, list) else f"{{{n}}}"
            open_attr = " open" if depth < 1 else ""
            rows.append(
                f'<li><details{open_attr}><summary class="jk">{esc(kk)} {shape}</summary>'
                f'<ul class="jkv">{_tree_items(val, depth + 1)}</ul></details></li>'
            )
        else:
            text, cls = _scalar(val)
            rows.append(
                f'<li><span class="jk">{esc(kk)}</span> '
                f'<span class="{cls}">{esc(text)}</span></li>'
            )
    return "".join(rows)


def _json_details(raw_text: str, value) -> str:
    summary = (
        _utf16_slice(raw_text, 90) + "…" if _utf16_len(raw_text) > 90 else raw_text
    )
    try:
        tree = _tree_items(value, 0)
    except RecursionError:
        tree = f'<li class="jv">{esc(raw_text)}</li>'
    return (
        f'<details class="ljson"><summary>JSON {esc(summary)}</summary>'
        f'<ul class="jkv jtop">{tree}</ul></details>'
    )


def _fragment_box(text: str) -> str:
    summary = _utf16_slice(text, 60) + "…" if _utf16_len(text) > 60 else text
    return (
        f'<details class="ljson lfrag"><summary>JSON fragment {esc(summary)}</summary>'
        f"<pre>{esc(text)}</pre></details>"
    )


def _payload_cell(label: str, text: str, fragment: bool = False) -> str:
    """One labeled payload/fragment cell body."""
    parts = []
    if label:
        parts.append(f"<span>{esc('[' + label + '] ')}</span>")
    value = _MISSING if fragment else _try_json(text)
    if _is_container(value):
        parts.append(_json_details(text, value))
    else:
        parts.append(_fragment_box(text))
    return "".join(parts)


def _message_html(message) -> str:
    """Render one record message cell, including embedded payload markup."""
    m = _message_text(message)
    clip = False
    if _utf16_len(m) > MESSAGE_CLIP:
        m = _utf16_slice(m, MESSAGE_CLIP)
        clip = True

    value = _try_json(m)
    if _is_container(value):
        return f'<div class="lmsg">{_json_details(m, value)}</div>'

    trimmed = m.strip()
    if len(trimmed) > 1 and trimmed.startswith('"'):
        inner = _try_json(trimmed)
        if isinstance(inner, str):
            inner_value = _try_json(inner)
            if _is_container(inner_value):
                return f'<div class="lmsg">{_json_details(inner, inner_value)}</div>'
            m = inner

    label_match = LABEL_RE.match(m)
    if label_match:
        label = label_match.group(1)
        off = len(label_match.group(0))
    else:
        label = ""
        leading = LEADING_SPACE_RE.match(m)
        off = len(leading.group(0)) if leading else 0
    if off < len(m) and m[off] in "{[":
        rest = m[off:]
        return f'<div class="lmsg">{_payload_cell(label, rest)}</div>'

    spans = _json_spans(m)
    if spans:
        parts = []
        pos = 0
        for start, end, value in spans:
            if start > pos:
                parts.append(f"<span>{esc(m[pos:start] + ' ')}</span>")
            parts.append(_json_details(m[start:end], value))
            pos = end
        if pos < len(m):
            parts.append(f"<span>{esc(' ' + m[pos:])}</span>")
        return f'<div class="lmsg">{"".join(parts)}</div>'

    cls = ' class="mut"' if m.startswith("<redacted:") else ""
    out = f"<span{cls}>{esc(m)}</span>"
    if clip:
        out += '<span class="mut"> …truncated</span>'
    return f'<div class="lmsg">{out}</div>'


def _plain_row(text: str, warn: bool = False) -> str:
    cls = "lograwline warn" if warn else "lograwline"
    return f'<div class="logrow"><span class="{cls}">{esc(text)}</span></div>'


def _timestamp(value) -> str:
    try:
        number = float(value)
    except TypeError, ValueError:
        return ""
    if not math.isfinite(number):
        return ""
    try:
        return datetime.fromtimestamp(number / 1000, UTC).strftime("%H:%M:%S")
    except OverflowError, OSError, ValueError:
        return ""


def _row(item: Item) -> str:
    if item.kind == "noise":
        return _plain_row(item.text)
    if item.kind == "cutoff":
        return _plain_row(item.text, warn=True)
    if item.rec is None:
        return ""

    record = item.rec.get("record") or {}
    raw_level = record.get("level") or ""
    level = _message_text(raw_level).lower() if raw_level else ""
    badge_text = level.upper() if level else "?"
    out = (
        f'<div class="logrow" data-lv="{esc(level)}">'
        f'<span class="lt">{esc(_timestamp(item.rec.get("timestamp")))}</span>'
        f'<span class="badge lv-{esc(level)}">{esc(badge_text)}</span>'
    )

    target = _message_text(record.get("target"))
    exec_id = ""
    if item.rec.get("execution") is not None:
        exec_id = _message_text(item.rec.get("execution"))
        target += " · " + (
            _utf16_slice(exec_id, 14) + "…" if _utf16_len(exec_id) > 14 else exec_id
        )
    indices = item.rec.get("mapIndices")
    if isinstance(indices, list) and indices:
        target += " [" + ",".join(_message_text(v) for v in indices) + "]"
    title = f' title="exec {esc(exec_id)}"' if _utf16_len(exec_id) > 14 else ""
    out += f'<span class="tgt"{title}>{esc(target)}</span>'

    if item.kind in ("payload", "fragment"):
        cell = _payload_cell(item.label, item.text, fragment=item.kind == "fragment")
        out += f'<div class="lmsg">{cell}</div></div>'
    else:
        out += _message_html(record.get("message")) + "</div>"
    return out


def render_rows(items: list[Item], cutoff: str = "") -> str:
    rows = "".join(_row(item) for item in items)
    if cutoff:
        rows += _row(Item("cutoff", text=cutoff))
    return rows


def _raw_text(tail_text: str, cutoff: str = "") -> str:
    if not cutoff:
        return tail_text
    return tail_text + "\n" + cutoff


def render_raw(tail_text: str, cutoff: str = "") -> str:
    """The escaped raw-view body: verbatim tail plus any cutoff annotation."""
    return esc(_raw_text(tail_text, cutoff))


def render(tail_text: str, cutoff: str = "") -> str:
    """The one-fragment wire format: shaped rows plus the hidden raw tail."""
    rows = render_rows(assemble(tail_text), cutoff)
    if not rows:
        rows = _plain_row("(empty)")
    return (
        f'<div id="log" class="log">{rows}</div>'
        f'<pre id="lograw" style="display:none">{render_raw(tail_text, cutoff)}</pre>'
    )


def error_fragment(text: str) -> str:
    """A plain one-row fragment for drift, missing run ids, and verb errors."""
    return (
        f'<div id="log" class="log">{_plain_row(text)}</div>'
        f'<pre id="lograw" style="display:none">{esc(text)}</pre>'
    )


def log_fragment(runner, cfg, log_timeout: int, run_id: str, lines: int) -> str:
    """The IO edge: probe the bounded remote pipeline and render its tail."""
    remote = build_remote(cfg, runner, log_timeout, run_id, lines)
    p = runner.probe(remote, timeout=log_timeout + 25)
    tail, cutoff = classify(p.stdout, p.returncode, p.stderr)
    annotation = cutoff_annotation(log_timeout) if cutoff else ""
    return render(tail, annotation)
