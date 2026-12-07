# Isolated Devin proxy pilot

This is an experiment, not a factory provider change. `devin-2api` is an
unofficial adapter that uses Devin's private upstream protocol; account
eligibility, subscription billing, tool calling, streaming, and compatibility
with Pi and Zeroshot must be tested, not assumed. Do not point production jobs
at it until those checks pass. Login to the official CLI is separate from Pi's
`/login` and from any Devin platform API key.

On a Linux worker, in a factory-profile shell, an operator can create the pilot
from the installed pinned packages (the destination must not already exist):

```sh
python3 contrib/devin-pilot.py init \
  --devin-dir "$(dirname "$(dirname "$(readlink -f "$(command -v devin)")")")" \
  --proxy "$(readlink -f "$(command -v devin-2api)")"
```

It installs its own copy of the CLI and adapter in
`~/.local/state/factory/devin-proxy-pilot`, creates and enables a separate user
service, and does not edit factory settings, jobs, or reviewer configuration.
The service listens only on `127.0.0.1:18991`. Its generated downstream API
key and dashboard password, database, cached upstream credentials and other
state are private to the OS user; request-level debug capture is disabled.
This is not zero retention: interrupted streams can persist responses and tool
arguments. Use only non-sensitive test prompts and data.
The token store is seeded before serving and startup refuses a missing/inactive
pilot key or enabled anonymous token. Do not delete all the proxy's tokens or
expose its port: upstream treats an empty token store as open access. Avoid the
admin panel for this pilot. The service may log upstream errors, so inspect and
redact logs before sharing them.

New pilots have no per-token request-rate or concurrency limit. The adapter
still imposes its default server-wide concurrency ceiling of 1024, and Devin
may apply its own limits. Existing pilots retain their token database and
configuration when the installer changes; updating this script does not alter
those limits.

On the worker, perform the official interactive login; do not paste credentials
into chat. The explicit XDG setting gives this pilot its own CLI credential
store, separate from your normal Devin CLI login:

```sh
PILOT="$HOME/.local/state/factory/devin-proxy-pilot"
XDG_DATA_HOME="$PILOT/xdg-data" "$PILOT/devin/bin/devin" auth login
systemctl --user restart devin-proxy-pilot.service
python3 "$PILOT/pilot.py" smoke
```

The smoke command first confirms that requests with no key or a bad key get
401, then lists models using the private pilot key. A model list alone is not
proof that inference works. After inspecting the advertised model IDs, use one
explicit paid/usage-consuming chat request, for example:

```sh
python3 "$PILOT/pilot.py" smoke --chat swe-2-max
```

Use a model from the actual list if different. A successful chat still does not
prove streaming, tool calls, Pi integration, or factory compatibility; those
are separate follow-up tests. To stop or inspect this service:

```sh
systemctl --user stop devin-proxy-pilot.service
systemctl --user status devin-proxy-pilot.service
journalctl --user -u devin-proxy-pilot.service -n 50
```

Stopping does not disable it across logins/reboots; use `systemctl --user disable --now devin-proxy-pilot.service` to do both. The gateway doctor in the
current factory checks `/models` without a key, so it is not a valid health
check for this protected pilot. The pilot must not replace the existing gateway
or reviewer settings merely to make that check pass.

If initial installation fails, it deliberately leaves the pilot directory and
unit for inspection rather than overwriting them on retry. Stop/disable the
unit and inspect its status and journal. If the pilot is disposable, remove
only its unit and private pilot directory, reload the user daemon, and rerun
`init`; otherwise preserve the state and investigate. An interruption during
the adapter's first database migration can also leave an incomplete database:
the startup guard may refuse it rather than risk an open listener. Preserve
any credentials or state you need before recreating the pilot.
