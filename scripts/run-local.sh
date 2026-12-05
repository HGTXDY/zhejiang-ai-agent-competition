#!/usr/bin/env bash
# Start the CookFlow backend and frontend locally.
# Loads MODEL_* from the untracked .env file so the AI parser/Agent keeps
# working across restarts without re-entering credentials in the UI.
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

if [[ -f .env ]]; then
  set -a
  # shellcheck disable=SC1091
  . ./.env
  set +a
  echo "已加载 .env（MODEL_NAME=${MODEL_NAME:-未设置}）"
else
  echo "未找到 .env，后端将使用规则解析；如需 AI 解析，请从 .env.example 复制并填写 MODEL_*。"
fi

PIDS=()
cleanup() {
  if ((${#PIDS[@]})); then
    kill "${PIDS[@]}" 2>/dev/null || true
  fi
}
trap cleanup INT TERM EXIT

if lsof -ti:8000 -sTCP:LISTEN >/dev/null 2>&1; then
  echo "后端已在 http://127.0.0.1:8000 运行"
else
  echo "启动后端 http://127.0.0.1:8000"
  PYTHONPATH=backend:. .venv/bin/python -m uvicorn app.main:app \
    --app-dir backend --host 127.0.0.1 --port 8000 &
  PIDS+=("$!")
fi

if lsof -ti:5173 -sTCP:LISTEN >/dev/null 2>&1; then
  echo "前端已在 http://127.0.0.1:5173 运行"
else
  echo "启动前端 http://127.0.0.1:5173"
  (
    cd frontend
    exec env VITE_API_MODE=http VITE_API_BASE_URL=http://127.0.0.1:8000 \
      ./node_modules/.bin/vite --host 127.0.0.1 --port 5173
  ) &
  PIDS+=("$!")
fi

if ((${#PIDS[@]})); then
  echo "按 Ctrl-C 停止本次启动的服务。"
  wait
fi
