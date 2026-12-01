#!/usr/bin/env bash
# 一键演示：等待服务就绪后，运行端到端语义核对脚本。
# 用法：
#   docker compose up --build        # 另开终端
#   bash scripts/demo.sh             # 默认 http://127.0.0.1:8000
#   BASE_URL=http://localhost:8000 bash scripts/demo.sh
set -euo pipefail

BASE_URL="${BASE_URL:-http://127.0.0.1:8000}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

echo "目标服务：${BASE_URL}"
echo "等待 /api/health 就绪 ..."
ready=0
for _ in $(seq 1 60); do
  if curl -fsS "${BASE_URL}/api/health" >/dev/null 2>&1; then
    ready=1
    break
  fi
  sleep 1
done

if [[ "${ready}" != "1" ]]; then
  echo "服务未就绪。请先运行：docker compose up --build" >&2
  exit 1
fi

curl -fsS "${BASE_URL}/api/health"; echo
echo
python3 "${SCRIPT_DIR}/verify_http.py" --base-url "${BASE_URL}"

cat <<EOF

----------------------------------------------------------------
想在浏览器里手动演示？打开 ${BASE_URL}/docs ，按 README「/docs 演示步骤」
依次点击：demo/seed -> clock/advance(2000) -> mask -> clock/advance(12000)
-> recover -> clock/advance(13000) -> corrections(CORR-DEMO-001)。
----------------------------------------------------------------
EOF
