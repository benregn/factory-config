"""Inline dashboard style and log-viewer script."""

CSS = """
:root { color-scheme: dark; }
* { box-sizing: border-box; }
body { font: 14px/1.45 -apple-system, "SF Mono", Menlo, monospace;
       background: #0d1117; color: #c9d1d9; margin: 0; }
a { color: #58a6ff; text-decoration: none; }
a:hover { text-decoration: underline; }
main { max-width: 1180px; margin: 0 auto; padding: 16px 20px 60px; }
h1 { font-size: 18px; } h2 { font-size: 14px; color: #8b949e;
     text-transform: uppercase; letter-spacing: .08em; margin: 28px 0 8px; }
.health { display: flex; gap: 18px; flex-wrap: wrap; padding: 10px 14px;
     background: #161b22; border: 1px solid #30363d; border-radius: 8px;
     font-size: 12px; color: #8b949e; }
.health b { color: #c9d1d9; font-weight: 600; }
table { border-collapse: collapse; width: 100%; font-size: 13px; }
th { text-align: left; color: #8b949e; font-weight: 500;
     padding: 6px 10px 6px 0; border-bottom: 1px solid #30363d; }
td { padding: 7px 10px 7px 0; border-bottom: 1px solid #21262d;
     vertical-align: top; }
.badge { display: inline-block; padding: 1px 8px; border-radius: 10px;
     font-size: 11px; font-weight: 600; white-space: nowrap; }
.st-running,.st-preparing,.st-claimed,.st-reworking,.st-verified,
.st-publishing { background:#1f6feb33; color:#58a6ff; }
.st-awaiting-review { background:#bb800926; color:#d29922; }
.st-merged { background:#23882336; color:#3fb950; }
.st-failed,.st-needs-decision { background:#f851492a; color:#f85149; }
.st-stopping,.st-closed,.st-cancelled { background:#8b949e22; color:#8b949e; }
.st-queued { background:#8b949e18; color:#c9d1d9; }
.st-accepted { background:#23882336; color:#3fb950; }
.st-rejected { background:#f851492a; color:#f85149; }
details summary { cursor:pointer; color:#58a6ff; font-size:11px; }
.good { color:#3fb950; } .warn { color:#d29922; } .bad { color:#f85149; }
.mut { color:#8b949e; } .small { font-size:12px; }
pre { background:#161b22; border:1px solid #30363d; border-radius:8px;
     padding:12px; overflow-x:auto; font-size:12px; }
button, .btn { background:#21262d; color:#c9d1d9; border:1px solid #30363d;
     border-radius:6px; padding:4px 12px; font:inherit; font-size:12px;
     cursor:pointer; }
button:hover, .btn:hover { background:#30363d; text-decoration:none; }
button.danger { border-color:#f8514966; color:#f85149; }
form.inline { display:inline-block; margin:2px 4px 2px 0; }
input[type=text], select { background:#0d1117; color:#c9d1d9;
     border:1px solid #30363d; border-radius:6px; padding:5px 8px;
     font:inherit; font-size:13px; }
.kv { display:grid; grid-template-columns: 170px 1fr; gap:3px 14px;
     font-size:13px; }
.kv dt { color:#8b949e; } .kv dd { margin:0; }
.notice { background:#bb80091f; border:1px solid #bb800966; color:#d29922;
     border-radius:8px; padding:10px 14px; margin:12px 0; font-size:13px; }
.err { background:#f851491a; border:1px solid #f8514966; color:#f85149;
     border-radius:8px; padding:10px 14px; margin:12px 0; font-size:13px; }
.hdr { display:flex; align-items:baseline; gap:16px; flex-wrap:wrap; }
.hdr nav { font-size:12px; color:#8b949e; }
.hdr nav a { color:#8b949e; margin-right:12px; }
.log { font-size:12px; }
.logrow { display:grid; grid-template-columns:64px 60px minmax(80px,220px) 1fr;
     gap:10px; padding:3px 6px; border-bottom:1px solid #21262d;
     align-items:start; }
.logrow > * { min-width:0; }
.logrow:hover { background:#161b22; }
.lt { color:#8b949e; font-size:11px; padding-top:2px; }
.logrow .badge { background:#8b949e18; color:#8b949e; justify-self:start; }
.logrow .badge.lv-error { background:#f851492a; color:#f85149; }
.logrow .badge.lv-warn { background:#bb800926; color:#d29922; }
.logrow .badge.lv-info { background:#1f6feb33; color:#58a6ff; }
.tgt { color:#8b949e; font-size:11px; padding-top:2px; word-break:break-all; }
.lmsg { white-space:pre-wrap; word-break:break-word;
     overflow-wrap:anywhere; max-height:9.6em; overflow-y:auto;
     padding-right:6px; }
.lmsg:has(details[open]) { max-height:none; }
.ljson summary { cursor:pointer; color:#58a6ff; font-size:11px; }
.lfrag summary { color:#d29922; }
.ljson pre { margin:4px 0 4px 10px; font-size:11px;
     white-space:pre-wrap; overflow-wrap:anywhere; overflow-x:hidden; }
.jkv { list-style:none; margin:2px 0 2px 12px; padding-left:10px;
     border-left:1px solid #21262d; white-space:normal; }
.jkv li { margin:1px 0; }
.jk { color:#79c0ff; }
.jv { white-space:pre-wrap; overflow-wrap:anywhere; }
.jv.js { color:#a5d6ff; }
.jv.jn { color:#d2a8ff; }
.lograwline { grid-column:1/-1; white-space:pre-wrap; word-break:break-word;
     color:#8b949e; }
#lograw { white-space:pre-wrap; overflow-wrap:anywhere; overflow-x:hidden; }
#logfilters { display:block; margin:4px 0 8px; }
#logfilters label { margin-right:10px; white-space:nowrap; }
"""


# Job-page log panel renderer. Parses the NDJSON tail of `zeroshot logs`
# — each line is a RunLogEventNotification {runId, cursor, timestamp,
# execution?, mapIndices, record:{level,target,message}} — into component
# rows. `record.message` is a bounded string that can itself hold JSON
# (whole-message, double-encoded "quoted JSON", or a JSON span inside
# prose): parsed payloads render as a collapsed, pretty-printed block.
# Non-JSON lines (stderr interleave, the cutoff marker, error text)
# render as plain rows. Everything is built with createElement +
# textContent — never innerHTML — so worker-controlled strings can't
# inject markup; the same discipline as link().
LOG_JS = r"""
(function () {
var box = document.getElementById('log'),
    raw = document.getElementById('lograw'),
    tog = document.getElementById('logtoggle'),
    fil = document.getElementById('logfilters');
function el(tag, cls, txt) {
  var e = document.createElement(tag);
  if (cls) e.className = cls;
  e.textContent = txt == null ? '' : txt;
  return e;
}
function tryJson(s) { try { return JSON.parse(s); } catch (e) { return; } }
function matchJson(s, i) {
  var st = [s.charAt(i) === '{' ? '}' : ']'], ins = false, esc = false, j;
  for (j = i + 1; j < s.length && st.length; j++) {
    var c = s.charAt(j);
    if (ins) {
      if (esc) esc = false;
      else if (c === '\\') esc = true;
      else if (c === '"') ins = false;
      continue;
    }
    if (c === '"') { ins = true; continue; }
    if (c === '{') st.push('}');
    else if (c === '[') st.push(']');
    else if (c === '}' || c === ']') {
      if (c !== st[st.length - 1]) return -1;
      st.pop();
    }
  }
  return st.length ? -1 : j;
}
function jsonSpans(s) {
  var out = [];
  for (var i = 0, t = 0; i < s.length && t < 10 && out.length < 8; i++) {
    var c = s.charAt(i);
    if (c !== '{' && c !== '[') continue;
    // Only spans at prose boundaries are embedded payloads — an opener
    // hugged by : [ { , or a quote is a slice of a bigger structure,
    // and carving it out leaks the rest of that structure as text.
    if (i && '{[:,"\''.indexOf(s.charAt(i - 1)) >= 0) continue;
    t++;
    var e = matchJson(s, i);
    if (e < 0) continue;
    if (e < s.length && '}],:,"\''.indexOf(s.charAt(e)) >= 0) continue;
    var v = tryJson(s.slice(i, e));
    if (v && typeof v === 'object') { out.push([i, e, v]); i = e - 1; }
  }
  return out;
}
function jnodes(v, ul, depth) {
  var arr = Array.isArray(v);
  var ks = arr ? v.map(function (_, i) { return i; }) : Object.keys(v);
  ks.forEach(function (k) {
    var val = v[k], li = document.createElement('li');
    var kk = arr ? '[' + k + ']' : String(k);
    if (val && typeof val === 'object') {
      var d = document.createElement('details');
      d.open = depth < 1;
      var n = Array.isArray(val) ? val.length : Object.keys(val).length;
      d.appendChild(el('summary', 'jk', kk + ' ' +
        (Array.isArray(val) ? '[' + n + ']' : '{' + n + '}')));
      var sub = el('ul', 'jkv');
      jnodes(val, sub, depth + 1);
      d.appendChild(sub);
      li.appendChild(d);
    } else {
      li.appendChild(el('span', 'jk', kk));
      var cls = 'jv jn', txt = String(val);
      if (val === null) txt = 'null';
      else if (typeof val === 'string') {
        cls = 'jv js'; txt = '"' + val + '"';
      }
      li.appendChild(document.createTextNode(' '));
      li.appendChild(el('span', cls, txt));
    }
    ul.appendChild(li);
  });
}
function jdet(rawText, v) {
  var d = document.createElement('details');
  d.className = 'ljson';
  d.appendChild(el('summary', '', 'JSON ' +
    (rawText.length > 90 ? rawText.slice(0, 90) + '…' : rawText)));
  var ul = el('ul', 'jkv jtop');
  try { jnodes(v, ul, 0); }
  catch (e) { ul.appendChild(el('li', 'jv', rawText)); }
  d.appendChild(ul);
  return d;
}
function msgNode(m) {
  var w = el('div', 'lmsg'), clip = false;
  if (m && typeof m === 'object') {   // structured message payload
    w.appendChild(jdet(JSON.stringify(m), m));
    return w;
  }
  m = String(m == null ? '' : m);
  if (m.length > 8192) { m = m.slice(0, 8192); clip = true; }
  var v = tryJson(m);
  if (v && typeof v === 'object') { w.appendChild(jdet(m, v)); return w; }
  var t = m.trim(), inner;
  if (t.length > 1 && t.charAt(0) === '"' &&
      typeof (inner = tryJson(t)) === 'string') {
    var v2 = tryJson(inner);
    if (v2 && typeof v2 === 'object') {
      w.appendChild(jdet(inner, v2));
      return w;
    }
    m = inner;  // quoted plain text — show it unquoted
  }
  // A payload truncated at the record's chunk bound won't parse whole:
  // "[label] {json…" or "{json…" — show it as a collapsed fragment
  // box (verbatim text) rather than dumping it as prose. The label
  // only counts when an opener follows it: "[label] prose" and
  // "[label] …mid-structure continuations are plain text, not JSON.
  var lab = m.match(/^\s*(\[[^\]]{1,60})\]\s*/);
  var off = lab ? lab[0].length : (m.match(/^\s*/) || [''])[0].length;
  var ch = m.charAt(off);
  if (ch === '{' || ch === '[') {
    var rest = m.slice(off);
    if (lab && lab[1]) w.appendChild(el('span', '', lab[1]));
    var fv = tryJson(rest);
    w.appendChild(fv && typeof fv === 'object' ? jdet(rest, fv)
                                             : fragBox(rest));
    return w;
  }
  var sps = jsonSpans(m), pos = 0;
  if (sps.length) {
    sps.forEach(function (sp) {
      if (sp[0] > pos) w.appendChild(el('span', '', m.slice(pos, sp[0]) + ' '));
      w.appendChild(jdet(m.slice(sp[0], sp[1]), sp[2]));
      pos = sp[1];
    });
    if (pos < m.length) w.appendChild(el('span', '', ' ' + m.slice(pos)));
    return w;
  }
  w.appendChild(el('span', /^<redacted:/.test(m) ? 'mut' : '', m));
  if (clip) w.appendChild(el('span', 'mut', ' …truncated'));
  return w;
}
function fragBox(text) {
  var fd = document.createElement('details');
  fd.className = 'ljson lfrag';
  fd.appendChild(el('summary', '', 'JSON fragment ' +
    (text.length > 60 ? text.slice(0, 60) + '…' : text)));
  var fp = document.createElement('pre');
  fp.textContent = text;
  fd.appendChild(fp);
  return fd;
}
function rawRow(line) {
  var r = el('div', 'logrow');
  r.appendChild(el('span',
    'lograwline' + (line.indexOf('— stream cut off') === 0 ? ' warn' : ''),
    line));
  return r;
}
// One logical write can be split across several records at the ~1KB
// chunk bound, each chunk re-carrying its "[label]" prefix — and
// streams from different labels interleave. Reassemble per label:
// accumulate a key's payload chunks until the joined text parses, a
// clearly-new message starts, or the stream ends. Items: {raw},
// {rec} (ordinary record), {rec,label,json}, {rec,label,frag}.
function assemble(text) {
  var items = [], pend = Object.create(null);
  function flush(key) {
    var p = pend[key];
    if (p) { items.push({ rec: p.rec, label: p.label, frag: p.text });
             delete pend[key]; }
  }
  text.split('\n').forEach(function (line) {
    if (!line.trim()) return;
    var rec;
    try { rec = JSON.parse(line.replace(/\r$/, '')); }
    catch (e) { items.push({ raw: line }); return; }
    if (!rec || typeof rec !== 'object' ||
        !rec.record || typeof rec.record !== 'object') {
      items.push({ raw: line }); return;
    }
    var msg = rec.record.message;
    if (msg && typeof msg === 'object') { items.push({ rec: rec }); return; }
    var m = String(msg == null ? '' : msg), lab = '', rest = m;
    var lm = m.match(/^\s*\[([^\]]{1,60})\]\s*/);
    // a "[...]"-led JSON array isn't a label — reject captured text that
    // carries structure characters
    if (lm && !/[{}",]/.test(lm[1])) { lab = lm[1]; rest = m.slice(lm[0].length); }
    var key = '\x00' + lab, p = pend[key];
    if (p) {
      var cand = p.text + rest;
      var cv = tryJson(cand);
      if (cv && typeof cv === 'object') {
        items.push({ rec: p.rec, label: p.label, json: cand });
        delete pend[key];
        return;
      }
      if (!/^\s*[A-Z{[]/.test(rest)) {
        p.text = cand; p.n++;
        if (p.n > 16 || p.text.length > 65536) flush(key);
        return;
      }
      flush(key);  // fresh message start; old pending stays incomplete
    }
    var v = tryJson(rest);
    if (v && typeof v === 'object') {
      items.push({ rec: rec, label: lab, json: rest });
    } else if (/^\s*[{[]/.test(rest)) {
      pend[key] = { rec: rec, label: lab, text: rest, n: 1 };
    } else {
      items.push({ rec: rec });
    }
  });
  Object.keys(pend).forEach(flush);
  return items;
}
function logRow(it) {
  if (it.raw != null) return rawRow(it.raw);
  var rec = it.rec;
  var r = rec.record, lv = String(r.level || '').toLowerCase();
  var row = el('div', 'logrow');
  row.dataset.lv = lv;
  var tm = el('span', 'lt');
  if (rec.timestamp != null) {
    var d = new Date(Number(rec.timestamp));
    if (!isNaN(d)) tm.textContent = d.toTimeString().slice(0, 8);
  }
  row.appendChild(tm);
  row.appendChild(el('span', 'badge lv-' + lv, lv ? lv.toUpperCase() : '?'));
  var tg = String(r.target == null ? '' : r.target), exid = '';
  if (rec.execution != null) {
    exid = String(rec.execution);
    tg += ' · ' + (exid.length > 14 ? exid.slice(0, 14) + '…' : exid);
  }
  if (rec.mapIndices && rec.mapIndices.length)
    tg += ' [' + rec.mapIndices.join(',') + ']';
  var tgs = el('span', 'tgt', tg);
  if (exid.length > 14) tgs.title = 'exec ' + exid;
  row.appendChild(tgs);
  if (it.json != null || it.frag != null) {
    var cell = el('div', 'lmsg');
    if (it.label) cell.appendChild(el('span', '', '[' + it.label + '] '));
    cell.appendChild(it.json != null ? jdet(it.json, tryJson(it.json))
                                     : fragBox(it.frag));
    row.appendChild(cell);
  } else {
    row.appendChild(msgNode(r.message));
  }
  return row;
}
fil.addEventListener('change', function () {
  var off = {};
  fil.querySelectorAll('input').forEach(function (c) {
    if (!c.checked) off[c.dataset.lv] = 1;
  });
  box.querySelectorAll('.logrow').forEach(function (r) {
    r.style.display = (r.dataset.lv && off[r.dataset.lv]) ? 'none' : '';
  });
});
tog.addEventListener('click', function (e) {
  e.preventDefault();
  var showRaw = raw.style.display === 'none';
  raw.style.display = showRaw ? '' : 'none';
  box.style.display = showRaw ? 'none' : '';
  fil.style.display = showRaw ? 'none' : '';
  tog.textContent = showRaw ? 'structured' : 'raw';
});
fetch(__LOGURL__).then(function (r) { return r.text(); }).then(function (text) {
  raw.textContent = text;
  assemble(text).forEach(function (it) { box.appendChild(logRow(it)); });
}).catch(function (e) {
  box.appendChild(rawRow('log fetch failed: ' + e));
});
})();
"""
