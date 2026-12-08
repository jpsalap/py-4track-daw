#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
OUT_WASM="${SCRIPT_DIR}/minidaw_dsp.wasm"

if ! command -v emcc >/dev/null 2>&1; then
  echo "error: emcc (Emscripten) not found. Install via 'brew install emscripten' or emsdk." >&2
  exit 1
fi

emcc "${SCRIPT_DIR}/wasm_engine.c" \
  -O3 \
  -Wall -Wextra \
  -s STANDALONE_WASM=1 \
  -s INITIAL_MEMORY=16777216 \
  -s ALLOW_MEMORY_GROWTH=0 \
  --no-entry \
  -o "${OUT_WASM}"

echo "Built ${OUT_WASM} ($(wc -c < "${OUT_WASM}") bytes)"
