#!/bin/sh
# Deploy the FogRoute frontend + /api proxy to Vercel, then smoke-test it.
#
# Prerequisite (interactive, once):   npx vercel@latest login
# Then from the repo root:            sh deploy/vercel/deploy.sh
#
# The ALB secret is read from ~/.fogroute-deploy/origin-secret and piped into
# Vercel's encrypted environment variables. It is never printed or written to
# the repository.
set -eu

REPO=$(cd "$(dirname "$0")/../.." && pwd)
FRONTEND="$REPO/frontend"
PROJECT=fogroute
ORIGIN_URL=http://fogroute-alb-555677141.ap-south-1.elb.amazonaws.com
SECRET_FILE="$HOME/.fogroute-deploy/origin-secret"
VERCEL="npx --yes vercel@latest"

[ -s "$SECRET_FILE" ] || { echo "missing $SECRET_FILE" >&2; exit 1; }
cd "$FRONTEND"

$VERCEL whoami >/dev/null 2>&1 || { echo "Not logged in: run 'npx vercel@latest login' first." >&2; exit 1; }

# Link (creates the project on first run; settings come from vercel.json).
[ -f .vercel/project.json ] || $VERCEL link --yes --project "$PROJECT"

# Production environment variables (replaced each run so they stay current).
# Values go in on stdin, never as arguments, so they do not appear in `ps`.
printf '%s' "$ORIGIN_URL" | $VERCEL env add FOGROUTE_ORIGIN_URL --environment production --force >/dev/null
tr -d '\n' < "$SECRET_FILE" | $VERCEL env add FOGROUTE_ORIGIN_SECRET --environment production --sensitive --force >/dev/null
echo "environment variables set"

# The secret must never be in the browser bundle.
npm run build >/dev/null
if grep -rqF "$(tr -d '\n' < "$SECRET_FILE")" dist; then echo "secret found in dist/; aborting" >&2; exit 1; fi

LOG=$(mktemp)
$VERCEL deploy --prod --yes >"$LOG" 2>&1 || { cat "$LOG" >&2; rm -f "$LOG"; exit 1; }
# Prefer the stable production alias; fall back to the deployment's own URL.
URL=$(grep -iE 'aliased' "$LOG" | grep -oE 'https://[A-Za-z0-9.-]+\.vercel\.app' | tail -1)
[ -n "$URL" ] || URL=$(grep -oE 'https://[A-Za-z0-9.-]+\.vercel\.app' "$LOG" | tail -1)
rm -f "$LOG"
[ -n "$URL" ] || { echo "could not find the deployment URL" >&2; exit 1; }
echo "deployed: $URL"

# Smoke tests through the public HTTPS URL.
BASE=$(printf '%s' "$URL" | sed 's:/*$::')
fail=0
check() { if [ "$2" = "$3" ]; then echo "ok   $1 ($2)"; else echo "FAIL $1: got $2, want $3" >&2; fail=1; fi; }
check "index.html" "$(curl -s -o /dev/null -w '%{http_code}' "$BASE/")" 200
check "routing status" "$(curl -s -o /dev/null -w '%{http_code}' "$BASE/api/v1/routing/status")" 200
code=$(curl -s -o /tmp/fogroute-smoke.json -w '%{http_code}' -X POST -H 'content-type: application/json' \
  "$BASE/api/v1/optimize-route" \
  -d '{"origin":{"lat":28.6139,"lon":77.2090},"destination":{"lat":30.7333,"lon":76.7794}}')
check "Delhi -> Chandigarh route" "$code" 200
python3 - <<'EOF' || fail=1
import json, sys
d = json.load(open("/tmp/fogroute-smoke.json"))
n, synthetic = len(d.get("routes", [])), d.get("synthetic_exposure")
print("     routes=%d synthetic=%s" % (n, synthetic))
sys.exit(0 if n and not synthetic else 1)
EOF
rm -f /tmp/fogroute-smoke.json
[ $fail -eq 0 ] && echo "All smoke tests passed: $BASE" || { echo "Smoke tests failed" >&2; exit 1; }
