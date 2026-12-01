#!/usr/bin/env bash
# 一键自检：先跑 pytest 语义套件，再用临时 SQLite 在 8123 端口启动服务，
# 最后跑 scripts/verify_http.py 的 49 项端到端断言。
# 不依赖 Docker；容器化验收请用 `docker compose up --build` 后运行 scripts/demo.sh。
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "${ROOT}"

PY="${PYTHON:-${ROOT}/.venv/bin/python}"
if [[ ! -x "${PY}" ]]; then
  PY="python3"
fi
echo "使用解释器：${PY}"

echo "--- 1/3  pytest 语义套件 ---"
if "${PY}" -m pytest --version >/dev/null 2>&1; then
  "${PY}" -m pytest -q
else
  echo "未安装 pytest，跳过（可先 pip install -r requirements-dev.txt）"
fi

echo "--- 2/3  启动临时服务（端口 8123，临时数据库）---"
export DB_PATH="$(mktemp -d)/errata-selfcheck.db"
export PORT="${SELFCHECK_PORT:-8123}"
"${PY}" -m uvicorn app.main:app --host 127.0.0.1 --port "${PORT}" \
  >"${TMPDIR:-/tmp}/errata-selfcheck.log" 2>&1 &
SRV_PID=$!
cleanup() { kill "${SRV_PID}" 2>/dev/null || true; }
trap cleanup EXIT

"${PY}" - <<'PY'
import time
import urllib.request
for _ in range(60):
    try:
        with urllib.request.urlopen("http://127.0.0.1:%s/api/health" % __import__("os").environ.get("PORT", "8123"), timeout=2) as r:
            if r.status == 200:
                print("服务已就绪")
                break
    except Exception:
        time.sleep(0.5)
else:
    raise SystemExit("服务启动超时，见 errata-selfcheck.log")
PY

echo "--- 3/3  HTTP 端到端核对 ---"
"${PY}" scripts/verify_http.py --base-url "http://127.0.0.1:${PORT}"

echo
echo "SELFCHECK OK"
