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


# Job-page log-panel plumbing. The server shapes the rows and raw tail
# into one HTML fragment; the browser only inserts it, applies the level
# checkboxes, toggles raw/structured, and renders a plain row if the fetch
# itself fails.
LOG_JS = r"""
(function () {
var panel = document.getElementById('logpanel'),
    tog = document.getElementById('logtoggle'),
    fil = document.getElementById('logfilters');
function applyFilters() {
  var off = {};
  fil.querySelectorAll('input').forEach(function (c) {
    if (!c.checked) off[c.dataset.lv] = 1;
  });
  panel.querySelectorAll('.logrow').forEach(function (r) {
    r.style.display = (r.dataset.lv && off[r.dataset.lv]) ? 'none' : '';
  });
}
function unescapeRaw(s) {
  // html.escape emits exactly these five entities; reverse them in an
  // order that cannot decode one entity into another.
  return s.replace(/&lt;/g, '<').replace(/&gt;/g, '>')
    .replace(/&quot;/g, '"').replace(/&#x27;/g, "'")
    .replace(/&amp;/g, '&');
}
fil.addEventListener('change', applyFilters);
tog.addEventListener('click', function (e) {
  e.preventDefault();
  var box = panel.querySelector('#log'), raw = panel.querySelector('#lograw');
  if (!box || !raw) return;
  var showRaw = raw.style.display === 'none';
  raw.style.display = showRaw ? '' : 'none';
  box.style.display = showRaw ? 'none' : '';
  fil.style.display = showRaw ? 'none' : '';
  tog.textContent = showRaw ? 'structured' : 'raw';
});
fetch(__LOGURL__).then(function (r) { return r.text(); }).then(function (text) {
  // Recover the raw tail before innerHTML parsing: the HTML parser drops a
  // newline immediately inside <pre> and normalizes carriage returns. The
  // response text itself carries the escaped tail exactly.
  var m = text.match(/<pre id="lograw" style="display:none">([\s\S]*?)<\/pre>/);
  panel.innerHTML = text;
  var exact = panel.querySelector('#lograw');
  if (m && exact) exact.textContent = unescapeRaw(m[1]);
  applyFilters();
}).catch(function (e) {
  var row = document.createElement('div'), cell = document.createElement('span');
  row.className = 'logrow';
  cell.className = 'lograwline';
  cell.textContent = 'log fetch failed: ' + e;
  row.appendChild(cell);
  panel.textContent = '';
  panel.appendChild(row);
});
})();
"""
