#!/usr/bin/env bash
# Publishes ./frontend to the Amplify app created by the SAM stack (manual deployment).
#   ./scripts/deploy_frontend.sh [stack-name]        default stack name: shaadi-seating
# Needs: aws CLI configured for the same account/region as the stack, zip, curl.
set -euo pipefail
cd "$(dirname "$0")/.."
STACK="${1:-shaadi-seating}"

out() { aws cloudformation describe-stacks --stack-name "$STACK" \
  --query "Stacks[0].Outputs[?OutputKey=='$1'].OutputValue" --output text; }

API_URL="$(out ApiUrl)"
APP_ID="$(out AmplifyAppId)"
SITE_URL="$(out SiteUrl)"
echo "API:  $API_URL"
echo "App:  $APP_ID"

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
cp -R frontend/. "$WORK/site"
# Point the frontend at the deployed API.
printf 'window.SEATING_CONFIG = { API_BASE: "%s" };\n' "$API_URL" > "$WORK/site/config.js"
(cd "$WORK/site" && zip -qr "$WORK/site.zip" .)

read -r JOB_ID ZIP_URL < <(aws amplify create-deployment --app-id "$APP_ID" --branch-name main \
  --query '[jobId, zipUploadUrl]' --output text)
curl -fsS -T "$WORK/site.zip" "$ZIP_URL"
aws amplify start-deployment --app-id "$APP_ID" --branch-name main --job-id "$JOB_ID" >/dev/null
echo "Deployment $JOB_ID started. Site: $SITE_URL (give it a minute)"
