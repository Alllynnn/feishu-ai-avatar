#!/usr/bin/env bash
# ==============================================================================
# Feishu AI Avatar — One-Click Local Setup & Verification Script
# Usage:
#   ./scripts/install.sh              # Interactive setup + doctor check
#   ./scripts/install.sh --doctor     # Diagnostics only
#   ./scripts/install.sh --non-interactive --owner-name "Alice"
# ==============================================================================
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PYTHON_BIN="${PYTHON_BIN:-python3}"

echo "============================================================"
echo "  Feishu AI Avatar — Installer & Bootstrap"
echo "  Repo: ${REPO_DIR}"
echo "============================================================"

if ! command -v "${PYTHON_BIN}" >/dev/null 2>&1; then
  echo "[ERROR] python3 not found. Please install Python 3.10+ first." >&2
  exit 1
fi

PY_VER="$("${PYTHON_BIN}" -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")')"
echo "[INFO] Detected Python ${PY_VER} ($(command -v "${PYTHON_BIN}"))"

"${PYTHON_BIN}" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' || {
  echo "[ERROR] Python 3.10+ is required (found ${PY_VER})." >&2
  exit 1
}

chmod +x "${REPO_DIR}"/scripts/*.py "${REPO_DIR}/scripts/install.sh"

# Check optional dependencies
if command -v lark-cli >/dev/null 2>&1; then
  echo "[INFO] Official lark-cli found: $(command -v lark-cli)"
else
  echo "[WARN] Official lark-cli not found (optional; needed for Feishu Bot cards & OpenAPI replies)."
fi

if command -v ffmpeg >/dev/null 2>&1; then
  echo "[INFO] ffmpeg found: $(command -v ffmpeg)"
else
  echo "[WARN] ffmpeg not found (optional; needed only if multimodal audio/video gating is enabled)."
fi

# Run setup wizard (forward all CLI arguments)
"${PYTHON_BIN}" "${REPO_DIR}/scripts/setup.py" "$@"

# Run smoke tests to confirm scripts compile cleanly
echo ""
echo "[INFO] Running Python syntax check..."
"${PYTHON_BIN}" -m py_compile "${REPO_DIR}"/scripts/*.py
echo "[OK]   All scripts compiled cleanly."

if [[ "${1:-}" != "--doctor" ]]; then
  echo ""
  echo "[INFO] Running doctor check..."
  "${PYTHON_BIN}" "${REPO_DIR}/scripts/setup.py" --doctor || true
fi
