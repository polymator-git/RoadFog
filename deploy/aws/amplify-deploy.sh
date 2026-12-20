#!/bin/sh
# Build the frontend and deploy it to the Amplify app by upload (no Git
# connection needed). The API goes to the Lambda proxy fogroute-api-proxy,
# whose address is public; the origin secret is never part of the build.
#   sh deploy/aws/amplify-deploy.sh
set -eu
REGION=ap-south-1
APP_ID=d3w0iakvp62v8t
BRANCH=phase-3-aws-deploy
API_BASE=$(aws lambda get-function-url-config --region $REGION --function-name fogroute-api-proxy --query FunctionUrl --output text)
SITE=https://$BRANCH.$APP_ID.amplifyapp.com
cd "$(dirname "$0")/../../frontend"
VITE_API_BASE=$API_BASE npm run build
if [ -f "$HOME/.fogroute-deploy/origin-secret" ] && grep -rqF "$(tr -d '\n' < "$HOME/.fogroute-deploy/origin-secret")" dist; then
  echo "origin secret found in dist: refusing to deploy" >&2; exit 1
fi
ZIP=$(mktemp -d)/site.zip
(cd dist && zip -qr "$ZIP" .)
set -- $(aws amplify create-deployment --region $REGION --app-id $APP_ID --branch-name $BRANCH --query '[jobId,zipUploadUrl]' --output text)
JOB=$1
curl -sf -T "$ZIP" -H 'Content-Type: application/zip' "$2" >/dev/null
aws amplify start-deployment --region $REGION --app-id $APP_ID --branch-name $BRANCH --job-id "$JOB" >/dev/null
STATUS=PENDING
while [ "$STATUS" != SUCCEED ] && [ "$STATUS" != FAILED ] && [ "$STATUS" != CANCELLED ]; do
  sleep 5
  STATUS=$(aws amplify get-job --region $REGION --app-id $APP_ID --branch-name $BRANCH --job-id "$JOB" --query job.summary.status --output text)
done
echo "job $JOB: $STATUS"
[ "$STATUS" = SUCCEED ] || exit 1
for path in / /some/deep/link; do
  code=$(curl -s -o /dev/null -w '%{http_code}' "$SITE$path"); echo "$code  $SITE$path"; [ "$code" = 200 ]
done
code=$(curl -s -o /dev/null -w '%{http_code}' -H "Origin: $SITE" "${API_BASE%/}/api/v1/routing/status"); echo "$code  routing status through the proxy"; [ "$code" = 200 ]
echo "deployed: $SITE"
