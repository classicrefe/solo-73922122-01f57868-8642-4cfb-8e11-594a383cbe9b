#!/usr/bin/env bash
# 本地（非 Docker）启动：优先使用项目 .venv，否则用当前 python 的 uvicorn。
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "${ROOT}"

if [[ -x "${ROOT}/.venv/bin/uvicorn" ]]; then
  exec "${ROOT}/.venv/bin/uvicorn" app.main:app --host 0.0.0.0 --port "${PORT:-8000}"
fi

exec python3 -m uvicorn app.main:app --host 0.0.0.0 --port "${PORT:-8000}"
