#!/usr/bin/env bash
# Run this in the AMD hackathon notebook terminal (same ROCm base as the graded container).
# It runs the exact two-phase flow the harness uses, on the real model and the GPU, and prints
# score, per-question latency and peak VRAM.
#
#   git clone https://github.com/amirshahzadhashmi7145/amd-match4-web-retrieval && cd amd-match4-web-retrieval
#   bash amd/notebook_check.sh
set -u
cd "$(dirname "$0")/.."
STORE=/workspace; [ -d /persistent ] && STORE=/persistent; [ -d "$STORE" ] || STORE="$PWD/.store"
MODEL_ID=${MODEL_ID:-Qwen/Qwen3-4B-Instruct-2507}
export M4_MODEL_DIR="$STORE/m4/models/llm" M4_SITE="$STORE/m4/site"
export M4_INDEX_DIR=/tmp/m4_index M4_OUTPUT_DIR=/tmp/m4_output M4_SOCK=/tmp/m4_check.sock
mkdir -p "$M4_MODEL_DIR" "$M4_SITE"; rm -rf "$M4_INDEX_DIR" "$M4_OUTPUT_DIR"; pkill -f "[m]4/daemon.py" 2>/dev/null

echo "== GPU"; python3 -c "import torch; print('torch', torch.__version__, 'gpu:', torch.cuda.is_available(), torch.cuda.get_device_name(0) if torch.cuda.is_available() else '')"
echo "== packages"; python3 -c "import sys; sys.path.insert(0, '$M4_SITE'); import transformers" 2>/dev/null \
  || pip install -q --no-cache-dir --target "$M4_SITE" -r app/requirements.txt
rm -rf "$M4_SITE"/numpy* "$M4_SITE"/torch* 2>/dev/null
echo "== weights"; [ -f "$M4_MODEL_DIR/config.json" ] || python3 - <<PY
import sys; sys.path.insert(0, "$M4_SITE")
from huggingface_hub import snapshot_download
snapshot_download("$MODEL_ID", local_dir="$M4_MODEL_DIR", allow_patterns=["*.json", "*.safetensors", "*.txt"])
PY
python3 tests/make_site.py >/dev/null
echo "== index pass (startup budget is 600 s)"
( time python3 app/app.py --index tests/site ) 2>&1 | grep -E "indexed|model service|real"
echo "== questions (budget is 30 s each)"
python3 tests/run_eval.py tests/site tests/site_questions.json --cli 2>&1 | grep -vE "^indexed|^model service|^index pass"
echo "== model service log"; grep -E "model loaded|model state" "$M4_INDEX_DIR/daemon.log"
echo "== VRAM now"; (amd-smi metric --mem 2>/dev/null | grep -i -m3 vram) || (rocm-smi --showmeminfo vram 2>/dev/null | grep -i used) || echo "run amd-smi manually"
pkill -f "[m]4/daemon.py" 2>/dev/null; echo "== done"
