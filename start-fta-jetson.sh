#!/usr/bin/env bash
# Native ARM64 launcher for Jetson Orin Nano Super / Jetson Nano
# Usage: bash start-fta-jetson.sh [--provider auto|tensorrt|trt|cuda|gpu|cpu] [--non-interactive] [--help]
set -Eeuo pipefail

PROJECT_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
cd "$PROJECT_ROOT"

usage() {
    cat <<'EOF'
Usage: bash start-fta-jetson.sh [OPTIONS]

Options:
  --provider <auto|tensorrt|trt|cuda|gpu|cpu>
                                  Override FACE_ONNX_PROVIDER from .env for this run
  --tensorrt, --trt               Shorthand for --provider tensorrt
  --gpu, --cuda                   Shorthand for --provider cuda
  --cpu                           Shorthand for --provider cpu
  --non-interactive               Do not wait for prompt if TensorRT/GPU is missing
  -h, --help                      Show this help message
EOF
}

PROVIDER_OVERRIDE=""
NON_INTERACTIVE=false
while (( $# > 0 )); do
    case "$1" in
        -h|--help) usage; exit 0 ;;
        --cpu) PROVIDER_OVERRIDE="cpu"; shift ;;
        --gpu|--cuda) PROVIDER_OVERRIDE="cuda"; shift ;;
        --tensorrt|--trt) PROVIDER_OVERRIDE="tensorrt"; shift ;;
        --non-interactive) NON_INTERACTIVE=true; shift ;;
        --provider)
            (( $# >= 2 )) || { printf '[ERROR] --provider requires: auto, tensorrt, trt, cuda, gpu, or cpu\n' >&2; exit 1; }
            PROVIDER_OVERRIDE="$2"
            shift 2
            ;;
        --provider=*)
            PROVIDER_OVERRIDE="${1#*=}"
            shift
            ;;
        *)
            printf '[ERROR] Unknown option: %s\n' "$1" >&2
            usage >&2
            exit 1
            ;;
    esac
done

if [[ -n "$PROVIDER_OVERRIDE" ]]; then
    PROVIDER_OVERRIDE="$(printf '%s' "$PROVIDER_OVERRIDE" | tr '[:upper:]' '[:lower:]')"
    case "$PROVIDER_OVERRIDE" in
        auto|tensorrt|trt|cuda|gpu|cpu) export FACE_ONNX_PROVIDER="$PROVIDER_OVERRIDE" ;;
        *) printf '[ERROR] Invalid provider: %s (use auto, tensorrt, trt, cuda, gpu, or cpu)\n' "$PROVIDER_OVERRIDE" >&2; exit 1 ;;
    esac
fi

PY="$PROJECT_ROOT/.venv-jetson/bin/python"
if [[ ! -x "$PY" ]]; then
    printf 'Run bash setup-fta-jetson.sh first.\n' >&2
    exit 1
fi

CPU_CORES="$(nproc 2>/dev/null || echo 4)"
if (( CPU_CORES >= 4 )); then
    DEFAULT_THREADS=4
else
    DEFAULT_THREADS=2
fi

export DEBUG="${FTA_DEBUG:-false}"
export OMP_NUM_THREADS="${OMP_NUM_THREADS:-$DEFAULT_THREADS}"
export OPENBLAS_NUM_THREADS="${OPENBLAS_NUM_THREADS:-$DEFAULT_THREADS}"

if [[ -n "${FTA_TIMEZONE:-}" ]]; then
    export TZ="$FTA_TIMEZONE"
elif [[ -f /usr/share/zoneinfo/Asia/Ho_Chi_Minh ]]; then
    export TZ="Asia/Ho_Chi_Minh"
else
    # POSIX TZ UTC-7 means Vietnam UTC+07:00.
    export TZ="UTC-7"
fi

if [[ -d /usr/local/cuda/lib64 ]]; then
    export LD_LIBRARY_PATH="/usr/local/cuda/lib64${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
fi
if [[ -d /usr/lib/aarch64-linux-gnu ]]; then
    export LD_LIBRARY_PATH="/usr/lib/aarch64-linux-gnu${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
fi

# Check TensorRT / GPU availability and wait for user confirmation if missing.
CHECK_ARGS=()
if [[ -n "$PROVIDER_OVERRIDE" ]]; then
    CHECK_ARGS+=(--provider "$PROVIDER_OVERRIDE")
fi
if [[ "$NON_INTERACTIVE" == true ]]; then
    CHECK_ARGS+=(--non-interactive)
fi

if ! RESOLVED_PROVIDER="$("$PY" -m scripts.check_tensorrt ${CHECK_ARGS[@]+"${CHECK_ARGS[@]}"})"; then
    exit 1
fi
RESOLVED_PROVIDER="$(printf '%s' "$RESOLVED_PROVIDER" | tr -d '\r\n')"
export FACE_ONNX_PROVIDER="$RESOLVED_PROVIDER"

# Start go2rtc only when CAMERA_AUDIO_ENABLED=true in .env; non-fatal if unavailable.
if ! "$PY" -m scripts.start_go2rtc; then
    printf '[WARNING] FTA will still start for face recognition and attendance; camera speaker audio is unavailable.\n' >&2
fi

exec "$PY" - <<'PY'
import uvicorn
from app.config import settings

print(f'FTA: http://localhost:{settings.PORT} (bind {settings.HOST})', flush=True)
print(
    f'Model: {settings.FACE_MODEL_NAME} | '
    f'Inference provider: {settings.FACE_ONNX_PROVIDER} | '
    f'Tracker: {"enabled" if settings.FACE_TRACKER_ENABLED else "disabled"} | '
    f'Camera audio: {"enabled" if settings.CAMERA_AUDIO_ENABLED else "disabled"}',
    flush=True,
)
print('Use the Jetson IP to access from another computer. Ctrl+C stops the server.', flush=True)
uvicorn.run('app.main:app', host=settings.HOST, port=settings.PORT, workers=1, reload=False)
PY
