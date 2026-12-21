#!/usr/bin/env bash
# Run a ZAP plan (Sprint 2 #159, Sprint 3 #277) against ZAP_TARGET with the token of test user A.
#
#   ZAP_HOME=~/Applications/ZAP_2.16.1 ZAP_TARGET=http://127.0.0.1:8080 ZAP_TOKEN=<jwt> scripts/security/run_zap.sh
#   ZAP_PLAN=zap-sprint3.yaml also needs ZAP_SELLER_TOKEN and ZAP_PARTNER_TOKEN.
#
# The token is written only into scripts/security/out/ (git-ignored), never into the plan in git.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
: "${ZAP_HOME:?folder of ZAP (zap.sh)}" "${ZAP_TARGET:?URL to scan}" "${ZAP_TOKEN:?JWT of test user A}"
export ZAP_REPORT_DIR="${ZAP_REPORT_DIR:-$HERE/out}"
export ZAP_VERCEL_BYPASS="${ZAP_VERCEL_BYPASS:-}"
export ZAP_SELLER_TOKEN="${ZAP_SELLER_TOKEN:-}" ZAP_PARTNER_TOKEN="${ZAP_PARTNER_TOKEN:-}"
PLAN="${ZAP_PLAN:-zap-sprint2.yaml}"
export ZAP_REPORT_NAME="${ZAP_REPORT_NAME:-${PLAN%.yaml}-report}"
mkdir -p "$ZAP_REPORT_DIR"
python3 - "$HERE/$PLAN" "$ZAP_REPORT_DIR/plan.yaml" <<'PY'
import os, sys
text = open(sys.argv[1]).read()
for name in ("ZAP_TARGET", "ZAP_TOKEN", "ZAP_REPORT_DIR", "ZAP_VERCEL_BYPASS", "ZAP_SELLER_TOKEN",
             "ZAP_PARTNER_TOKEN", "ZAP_REPORT_NAME"):
    text = text.replace("${" + name + "}", os.environ[name])
open(sys.argv[2], "w").write(text)
PY
"$ZAP_HOME/zap.sh" -cmd -port "${ZAP_PORT:-8090}" -config start.checkForUpdates=false -autorun "$ZAP_REPORT_DIR/plan.yaml"
