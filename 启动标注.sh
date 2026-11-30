#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
if [[ ! -x "$ROOT/.venv/bin/datecollect" ]]; then
    printf '尚未安装 datecollect。请在项目目录执行 uv sync --extra dev。\n' >&2
    exit 1
fi
exec "$ROOT/.venv/bin/datecollect" serve --storage "$ROOT/工作数据" "$@"
