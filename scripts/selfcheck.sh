#!/usr/bin/env bash
# 一键自检：先跑 pytest 语义套件，再用临时 SQLite 启动一个**随机空闲端口**的服务，
# 最后跑 scripts/verify_http.py 的 63 项端到端断言。
# 不依赖 Docker；容器化验收请用 `docker compose up --build` 后运行 scripts/demo.sh。
#
# 注意：端口随机选取，避免与机器上残留的同名旧服务串台；并且会校验
# /api/health 返回的 db_path 正是本次临时库，确保核对跑在“我们刚起的进程”上。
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

echo "--- 2/3  启动临时服务（随机空闲端口，临时数据库）---"
DB_DIR="$(mktemp -d)"
export DB_PATH="${DB_DIR}/errata-selfcheck.db"

# 选一个当前空闲的端口（允许用 SELFCHECK_PORT 显式指定）。
PORT="$("${PY}" - <<'PY'
import socket
s = socket.socket()
s.bind(("127.0.0.1", 0))
print(s.getsockname()[1])
s.close()
PY
)"
if [[ -n "${SELFCHECK_PORT:-}" ]]; then
  PORT="${SELFCHECK_PORT}"
fi
echo "端口：${PORT}  数据库：${DB_PATH}"

LOG="${TMPDIR:-/tmp}/errata-selfcheck.log"
"${PY}" -m uvicorn app.main:app --host 127.0.0.1 --port "${PORT}" >"${LOG}" 2>&1 &
SRV_PID=$!
cleanup() {
  # 只做有界清理：发 TERM 后最多等 2 秒；某些受限环境不允许跨会话发信号，
  # 不能因为 wait 永久挂住自检本身。
  kill "${SRV_PID}" 2>/dev/null || true
  for _ in $(seq 1 20); do
    kill -0 "${SRV_PID}" 2>/dev/null || return 0
    sleep 0.1
  done
  kill -9 "${SRV_PID}" 2>/dev/null || true
  return 0
}
trap cleanup EXIT

# 等自己的进程就绪；同时校验 health 里的 db_path 就是本次临时库，
# 防止端口被残留旧服务占用而误跑。
"${PY}" - "${PORT}" "${DB_PATH}" <<'PY'
import sys, time, urllib.request
port, db_path = sys.argv[1], sys.argv[2]
last = None
for _ in range(80):
    try:
        with urllib.request.urlopen(
            "http://127.0.0.1:%s/api/health" % port, timeout=2
        ) as r:
            body = r.read().decode("utf-8")
            if r.status == 200 and db_path in body:
                print("服务已就绪（health 指向本次临时库）")
                raise SystemExit(0)
            last = body
    except SystemExit:
        raise
    except Exception as exc:  # noqa: BLE001
        last = repr(exc)
        time.sleep(0.5)
raise SystemExit(f"服务启动超时或端口被占用，最后状态：{last}")
PY

echo "--- 3/3  HTTP 端到端核对 ---"
"${PY}" scripts/verify_http.py --base-url "http://127.0.0.1:${PORT}"

echo
echo "SELFCHECK OK"
