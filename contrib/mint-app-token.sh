#!/usr/bin/env bash
# mint-app-token.sh — mint a repository-scoped GitHub App *installation token*
# on a trusted machine. The App private key stays here; only the short-lived
# token travels to the worker (into the factory secrets file).
#
#   contrib/mint-app-token.sh --app-id 123456 --installation-id 45678901 \
#       --key /path/to/app.private-key.pem [--repos owner/repo] \
#       > ~/.local/state/factory/secrets/github-token
#
# Requires: openssl, curl, jq. Prints only the token on stdout.
set -euo pipefail

app_id="" installation_id="" key="" repos=""
while [ $# -gt 0 ]; do
  case "$1" in
    --app-id) app_id="$2"; shift 2 ;;
    --installation-id) installation_id="$2"; shift 2 ;;
    --key) key="$2"; shift 2 ;;
    --repos) repos="$2"; shift 2 ;;  # comma-separated owner/repo list
    *) echo "unknown arg $1" >&2; exit 2 ;;
  esac
done
[ -n "$app_id" ] && [ -n "$installation_id" ] && [ -n "$key" ] \
  || { echo "need --app-id, --installation-id, --key" >&2; exit 2; }
[ -r "$key" ] || { echo "cannot read key $key" >&2; exit 1; }

b64url() { openssl base64 -A | tr '+/' '-_' | tr -d '='; }

now="$(date +%s)"
header='{"alg":"RS256","typ":"JWT"}'
payload="$(jq -nc --argjson iat "$((now - 60))" --argjson exp "$((now + 540))" --arg iss "$app_id" \
  '{iat:$iat, exp:$exp, iss:$iss}')"

unsigned="$(printf '%s' "$header" | b64url).$(printf '%s' "$payload" | b64url)"
sig="$(printf '%s' "$unsigned" | openssl dgst -sha256 -sign "$key" | b64url)"
jwt="$unsigned.$sig"

body='{}'
if [ -n "$repos" ]; then
  names="$(printf '%s' "$repos" | jq -Rc 'split(",") | map(split("/")[1])')"
  body="$(jq -nc --argjson r "$names" '{repositories:$r, permissions:{contents:"write",pull_requests:"write",issues:"read"}}')"
fi

curl_args=(
  -X POST
  -H "Authorization: Bearer $jwt"
  -H "Accept: application/vnd.github+json"
  -H "X-GitHub-Api-Version: 2022-11-28"
)
[ -n "$repos" ] && curl_args+=(-d "$body")
resp="$(curl -fsSL "${curl_args[@]}" \
  "https://api.github.com/app/installations/$installation_id/access_tokens")"

token="$(printf '%s' "$resp" | jq -r '.token // empty')"
[ -n "$token" ] || { echo "no token in installation response" >&2; exit 1; }
printf '%s\n' "$token"
# The token expires in ~1 hour; $resp also carries .expires_at for reference:
expires="$(printf '%s' "$resp" | jq -r '.expires_at // "?"')"
printf 'token minted, expires %s\n' "$expires" >&2
