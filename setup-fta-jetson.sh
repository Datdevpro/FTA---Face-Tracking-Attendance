#!/usr/bin/env bash
# Native ARM64 setup for Jetson Orin Nano Super (JetPack 6.x) & legacy Jetson Nano
# Usage: bash setup-fta-jetson.sh [--provider auto|tensorrt|trt|gpu|cuda|cpu] [--start] [--skip-go2rtc] [--enable-audio]
# Optional env: FTA_ONNX_PROVIDER=auto|tensorrt|gpu|cpu, FTA_BUILD_JOBS=2, FTA_ORT_GPU_INDEX_URL=..., FTA_ORT_GPU_WHEEL=...
set -Eeuo pipefail
umask 022

PROJECT_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
cd "$PROJECT_ROOT"

info() { printf '\n[FTA] %s\n' "$*"; }
warn() { printf '\n[WARNING] %s\n' "$*" >&2; }
die() { printf '\n[ERROR] %s\n' "$*" >&2; exit 1; }
trap 'printf "\n[ERROR] Setup stopped at line %s (exit %s). Fix the error and rerun.\n" "$LINENO" "$?" >&2' ERR

usage() {
    cat <<'EOF'
Usage: bash setup-fta-jetson.sh [OPTIONS]

Options:
  --provider <auto|tensorrt|trt|gpu|cuda|cpu>
                                  Inference runtime mode (default: auto)
                                  auto: try JetPack 6 GPU (TensorRT/CUDA), fallback to CPU
                                  tensorrt/trt: configure TensorRT FP16 (prompts if TensorRT missing)
                                  gpu/cuda: install Jetson onnxruntime-gpu (fallback to CPU with warning if unavailable)
                                  cpu: force CPU-only onnxruntime
  --tensorrt, --trt               Shorthand for --provider tensorrt
  --cpu                           Shorthand for --provider cpu
  --gpu                           Shorthand for --provider gpu
  --skip-go2rtc                   Skip downloading go2rtc ARM64 binary
  --enable-audio                  Enable CAMERA_AUDIO_ENABLED=true in .env (default: false for attendance-only phase)
  --start                         Start FTA immediately after setup completes
  -h, --help                      Show this help message

Optional environment variables:
  FTA_ONNX_PROVIDER               Same as --provider (CLI flag takes precedence)
  FTA_BUILD_JOBS                  Parallel jobs for compiling Python/InsightFace
  FTA_ORT_GPU_INDEX_URL           Custom pip index URL for Jetson onnxruntime-gpu wheels
  FTA_ORT_GPU_WHEEL               Local path or URL to a specific onnxruntime-gpu .whl file
  FTA_GO2RTC_VERSION              go2rtc release tag without leading v (default: 1.9.15)
  FTA_GO2RTC_URL                  Custom download URL for go2rtc_linux_arm64
  FTA_TIMEZONE                    Runtime timezone (default: Asia/Ho_Chi_Minh or UTC-7)
EOF
}

START=false
SKIP_GO2RTC=false
ENABLE_AUDIO=false
REQUESTED_PROVIDER="${FTA_ONNX_PROVIDER:-auto}"

while (( $# > 0 )); do
    case "$1" in
        --help|-h) usage; exit 0 ;;
        --start) START=true; shift ;;
        --skip-go2rtc) SKIP_GO2RTC=true; shift ;;
        --enable-audio) ENABLE_AUDIO=true; shift ;;
        --cpu) REQUESTED_PROVIDER="cpu"; shift ;;
        --gpu|--cuda) REQUESTED_PROVIDER="cuda"; shift ;;
        --tensorrt|--trt) REQUESTED_PROVIDER="tensorrt"; shift ;;
        --provider)
            (( $# >= 2 )) || die "--provider requires one of: auto, tensorrt, trt, gpu, cuda, cpu"
            REQUESTED_PROVIDER="$2"
            shift 2
            ;;
        --provider=*)
            REQUESTED_PROVIDER="${1#*=}"
            shift
            ;;
        *) die "Unknown option: $1. Run 'bash setup-fta-jetson.sh --help' for usage." ;;
    esac
done

REQUESTED_PROVIDER="$(printf '%s' "$REQUESTED_PROVIDER" | tr '[:upper:]' '[:lower:]')"
case "$REQUESTED_PROVIDER" in
    auto|cpu) ;;
    gpu|cuda) REQUESTED_PROVIDER="cuda" ;;
    tensorrt|trt) REQUESTED_PROVIDER="tensorrt" ;;
    *) die "Invalid provider '$REQUESTED_PROVIDER'. Use: auto, tensorrt, trt, gpu, cuda, or cpu." ;;
esac

[[ "$(uname -s)" == Linux && "$(uname -m)" == aarch64 ]] || die "Run on the Jetson itself: Linux ARM64 (aarch64)."
(( EUID != 0 )) || die "Run as your normal user, without sudo. The script requests sudo for apt packages."
command -v sudo >/dev/null || die "sudo is required for system packages."
[[ -r /etc/os-release ]] || die "Cannot identify the operating system."
# shellcheck disable=SC1091
. /etc/os-release
case " ${ID:-} ${ID_LIKE:-} " in
    *ubuntu*|*debian*) ;;
    *) die "A Debian/Ubuntu based ARM64 system is required." ;;
esac

GLIBC_VERSION="$(getconf GNU_LIBC_VERSION | awk '{print $2}')"
dpkg --compare-versions "$GLIBC_VERSION" ge 2.27 || die "glibc 2.27+ is required; found $GLIBC_VERSION."

for required in .env.example requirements-jetson.txt start-fta-jetson.sh \
    app/main.py scripts/init_db.py frontend/index.html; do
    [[ -s "$required" ]] || die "Missing $required. Copy the complete FTA source to this device."
done

# Auto-tune build jobs and CPU threads for Jetson Orin Nano Super (8GB / 6 cores) vs legacy Nano (4GB / 4 cores).
TOTAL_RAM_MB="$(awk '/MemTotal/ {print int($2 / 1024)}' /proc/meminfo 2>/dev/null || echo 4096)"
CPU_CORES="$(nproc 2>/dev/null || echo 4)"
if [[ -z "${FTA_BUILD_JOBS:-}" ]]; then
    if (( TOTAL_RAM_MB >= 7000 )); then
        JOBS=2
    else
        JOBS=1
    fi
else
    JOBS="$FTA_BUILD_JOBS"
fi
[[ "$JOBS" =~ ^[1-9][0-9]*$ ]] || die "FTA_BUILD_JOBS must be a positive integer."

if (( CPU_CORES >= 4 )); then
    DEFAULT_THREADS=4
else
    DEFAULT_THREADS=2
fi
export MAKEFLAGS="-j$JOBS" CMAKE_BUILD_PARALLEL_LEVEL="$JOBS"
export OMP_NUM_THREADS="${OMP_NUM_THREADS:-$DEFAULT_THREADS}"
export OPENBLAS_NUM_THREADS="${OPENBLAS_NUM_THREADS:-$DEFAULT_THREADS}"
export DEBUG=false

if [[ -n "${FTA_TIMEZONE:-}" ]]; then
    export TZ="$FTA_TIMEZONE"
elif [[ -f /usr/share/zoneinfo/Asia/Ho_Chi_Minh ]]; then
    export TZ="Asia/Ho_Chi_Minh"
else
    export TZ="UTC-7"
fi

if [[ -d /usr/local/cuda/lib64 ]]; then
    export LD_LIBRARY_PATH="/usr/local/cuda/lib64${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
fi
if [[ -d /usr/lib/aarch64-linux-gnu ]]; then
    export LD_LIBRARY_PATH="/usr/lib/aarch64-linux-gnu${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
fi

L4T_RELEASE=""
L4T_MAJOR=""
if [[ -r /etc/nv_tegra_release ]]; then
    L4T_RELEASE="$(head -n 1 /etc/nv_tegra_release)"
    L4T_MAJOR="$(printf '%s' "$L4T_RELEASE" | sed -n 's/^# R\([0-9][0-9]*\).*/\1/p')"
fi

CUDA_VERSION=""
if [[ -r /usr/local/cuda/version.json ]]; then
    CUDA_VERSION="$(tr -d '\r\n' < /usr/local/cuda/version.json | sed -n 's/.*"cuda"[[:space:]]*:[[:space:]]*{[^}]*"version"[[:space:]]*:[[:space:]]*"\([0-9][0-9]*\.[0-9][0-9]*\).*/\1/p' | head -n 1 || true)"
fi
if [[ -z "$CUDA_VERSION" ]] && command -v nvcc >/dev/null 2>&1; then
    CUDA_VERSION="$(nvcc --version 2>/dev/null | sed -n 's/.*release \([0-9][0-9]*\.[0-9][0-9]*\).*/\1/p' | head -n 1 || true)"
elif [[ -z "$CUDA_VERSION" && -x /usr/local/cuda/bin/nvcc ]]; then
    CUDA_VERSION="$(/usr/local/cuda/bin/nvcc --version 2>/dev/null | sed -n 's/.*release \([0-9][0-9]*\.[0-9][0-9]*\).*/\1/p' | head -n 1 || true)"
fi
if [[ -z "$CUDA_VERSION" && -L /usr/local/cuda ]]; then
    CUDA_TARGET="$(readlink -f /usr/local/cuda 2>/dev/null || true)"
    CUDA_VERSION="$(printf '%s' "$CUDA_TARGET" | sed -n 's/.*cuda-\([0-9][0-9]*\.[0-9][0-9]*\).*/\1/p' | head -n 1 || true)"
fi
if [[ -z "$CUDA_VERSION" ]]; then
    for cuda_dir in /usr/local/cuda-[0-9]*; do
        if [[ -d "$cuda_dir" ]]; then
            CUDA_VERSION="$(printf '%s' "$cuda_dir" | sed -n 's/.*cuda-\([0-9][0-9]*\.[0-9][0-9]*\).*/\1/p')"
        fi
    done
fi

info "Native ARM64 installation on ${PRETTY_NAME:-Linux}, glibc $GLIBC_VERSION (requested provider: $REQUESTED_PROVIDER)."
if [[ -n "$L4T_RELEASE" ]]; then
    printf 'Jetson L4T: %s\n' "$L4T_RELEASE"
fi
if [[ -n "$CUDA_VERSION" ]]; then
    printf 'Detected CUDA: %s\n' "$CUDA_VERSION"
fi
free -h
df -h "$PROJECT_ROOT"

info "Installing compiler, Python build prerequisites, FFmpeg and camera tools..."
sudo apt-get update
sudo apt-get install -y build-essential pkg-config ca-certificates curl xz-utils \
    ffmpeg libglib2.0-0 \
    python3 python3-venv python3-dev libssl-dev zlib1g-dev libbz2-dev \
    libreadline-dev libsqlite3-dev libffi-dev liblzma-dev libncursesw5-dev \
    libgdbm-dev uuid-dev libjpeg-dev libopenblas-dev liblapack-dev libgomp1 v4l-utils

# Keep JetPack's system Python unchanged. Reuse Ubuntu 22.04's Python 3.10 when available.
PYTHON_VERSION=3.10.21
PREFIX="$PROJECT_ROOT/.jetson-python/$PYTHON_VERSION"
PYTHON_BIN=""
for candidate in "$PREFIX/bin/python3.10" python3.10 python3; do
    if command -v "$candidate" >/dev/null 2>&1 && "$candidate" -c \
        'import sys, ssl, sqlite3, bz2, lzma, ctypes, venv; assert sys.version_info[:2] == (3, 10); assert ssl.OPENSSL_VERSION_INFO >= (1, 1, 1)' >/dev/null 2>&1; then
        PYTHON_BIN="$(command -v "$candidate")"
        break
    fi
done
if [[ -z "$PYTHON_BIN" ]]; then
    info "Building private Python $PYTHON_VERSION (no system Python 3.10 found). This may take a while..."
    BUILD_ROOT="$PROJECT_ROOT/.jetson-build"
    mkdir -p "$BUILD_ROOT" "$PREFIX"
    ARCHIVE="$BUILD_ROOT/Python-$PYTHON_VERSION.tar.xz"
    curl --fail --location --retry 3 --proto '=https' --tlsv1.2 \
        "https://www.python.org/ftp/python/$PYTHON_VERSION/Python-$PYTHON_VERSION.tar.xz" -o "$ARCHIVE"
    tar -xJf "$ARCHIVE" -C "$BUILD_ROOT"
    (
        cd "$BUILD_ROOT/Python-$PYTHON_VERSION"
        ./configure --prefix="$PREFIX" --with-ensurepip=install
        make -j "$JOBS"
        make altinstall
    )
    PYTHON_BIN="$PREFIX/bin/python3.10"
fi
"$PYTHON_BIN" -c 'import sys, ssl, sqlite3, bz2, lzma, ctypes; assert sys.version_info[:2] == (3, 10); print(sys.version); print(ssl.OPENSSL_VERSION)'

VENV_DIR="$PROJECT_ROOT/.venv-jetson"
if [[ -e "$VENV_DIR" ]]; then
    [[ -x "$VENV_DIR/bin/python" ]] || die "Existing .venv-jetson is invalid. Rename it and rerun; it will not be deleted automatically."
    "$VENV_DIR/bin/python" -c 'import sys, platform; assert sys.version_info[:2] == (3, 10); assert platform.machine() == "aarch64"' \
        || die "Existing .venv-jetson needs Linux ARM64 Python 3.10. Rename it and rerun."
else
    "$PYTHON_BIN" -m venv "$VENV_DIR"
fi
PY="$VENV_DIR/bin/python"

info "Installing base ARM64 dependencies into .venv-jetson..."
"$PY" -m pip install --upgrade pip==24.3.1 setuptools==75.3.0 wheel==0.45.1 Cython==0.29.36 numpy==1.26.4
# Require wheels for native libraries; InsightFace and pure-Python srt build from source.
"$PY" -m pip install --no-build-isolation --only-binary=:all: --no-binary=insightface,srt \
    -r requirements-jetson.txt

# ---------------------------------------------------------------------------
# Flexible CPU / GPU ONNX Runtime selection
# ---------------------------------------------------------------------------
RESOLVED_PROVIDER="cpu"
GPU_RUNTIME_INSTALLED=false

install_cpu_ort() {
    if "$PY" -m pip show onnxruntime-gpu >/dev/null 2>&1; then
        "$PY" -m pip uninstall -y onnxruntime-gpu >/dev/null 2>&1 || true
        "$PY" -m pip install --force-reinstall --no-deps --only-binary=:all: onnxruntime==1.22.0
    elif ! "$PY" -m pip show onnxruntime >/dev/null 2>&1; then
        "$PY" -m pip install --no-deps --only-binary=:all: onnxruntime==1.22.0
    fi
}

try_install_jetson_gpu_ort() {
    local index_url="${FTA_ORT_GPU_INDEX_URL:-}"
    local wheel_spec="${FTA_ORT_GPU_WHEEL:-}"
    if [[ -z "$wheel_spec" && -z "$index_url" ]]; then
        if [[ "$L4T_MAJOR" == "36" && -n "$CUDA_VERSION" ]]; then
            local cuda_tag="cu${CUDA_VERSION/./}"
            index_url="https://pypi.jetson-ai-lab.io/jp6/${cuda_tag}"
        fi
    fi

    if [[ -z "$wheel_spec" && -z "$index_url" ]]; then
        warn "Không phát hiện môi trường JetPack 6 (L4T R36) + CUDA 12.x phù hợp để tự động cài onnxruntime-gpu."
        warn "Để dùng GPU với cấu hình khác, đặt FTA_ORT_GPU_INDEX_URL hoặc FTA_ORT_GPU_WHEEL rồi chạy lại. Tiếp tục với CPU."
        return 1
    fi

    local tmp_ort_dir
    tmp_ort_dir="$(mktemp -d)"
    local downloaded=false
    if [[ -n "$wheel_spec" ]]; then
        info "Attempting Jetson GPU runtime install from wheel: $wheel_spec"
        if [[ -f "$wheel_spec" ]]; then
            cp "$wheel_spec" "$tmp_ort_dir/" && downloaded=true
        elif "$PY" -m pip download --no-deps --only-binary=:all: -d "$tmp_ort_dir" "$wheel_spec"; then
            downloaded=true
        fi
    else
        info "Attempting Jetson GPU runtime install (onnxruntime-gpu) from: $index_url"
        if "$PY" -m pip download --no-deps --only-binary=:all: --index-url "$index_url" -d "$tmp_ort_dir" onnxruntime-gpu; then
            downloaded=true
        fi
    fi

    if [[ "$downloaded" != true ]]; then
        rm -rf "$tmp_ort_dir"
        warn "Không thể tải wheel onnxruntime-gpu cho ARM64 (kiểm tra mạng hoặc phiên bản JetPack/CUDA). Chuyển sang chế độ CPU."
        return 1
    fi

    local wheel_file
    wheel_file="$(find "$tmp_ort_dir" -maxdepth 1 -name 'onnxruntime_gpu-*.whl' | head -n 1 || true)"
    if [[ -z "$wheel_file" ]]; then
        rm -rf "$tmp_ort_dir"
        warn "Không tìm thấy file wheel onnxruntime_gpu-*.whl sau khi tải. Chuyển sang chế độ CPU."
        return 1
    fi

    "$PY" -m pip uninstall -y onnxruntime onnxruntime-gpu >/dev/null 2>&1 || true
    if "$PY" -m pip install --no-deps "$wheel_file" \
        && "$PY" -m pip check \
        && "$PY" -c 'import numpy, cv2, faiss, insightface, onnxruntime as ort; providers = ort.get_available_providers(); print("GPU check providers:", providers); assert "CUDAExecutionProvider" in providers and "CPUExecutionProvider" in providers'; then
        rm -rf "$tmp_ort_dir"
        GPU_RUNTIME_INSTALLED=true
        return 0
    fi

    rm -rf "$tmp_ort_dir"
    warn "onnxruntime-gpu cài đặt hoặc kiểm tra CUDAExecutionProvider thất bại (có thể thiếu CUDA/cuDNN hoặc sai bản JetPack). Khôi phục onnxruntime CPU..."
    install_cpu_ort
    return 1
}

TENSORRT_READY=false
if [[ "$REQUESTED_PROVIDER" == "cpu" ]]; then
    info "Configuring CPU-only ONNX Runtime as requested (--provider cpu)."
    install_cpu_ort
    RESOLVED_PROVIDER="cpu"
else
    if try_install_jetson_gpu_ort; then
        if "$PY" -c 'from app.services.face_recognition import inspect_onnx_providers; info = inspect_onnx_providers(); assert info["has_tensorrt"]' >/dev/null 2>&1; then
            TENSORRT_READY=true
        fi

        if [[ "$REQUESTED_PROVIDER" == "tensorrt" ]]; then
            if [[ "$TENSORRT_READY" == true ]]; then
                RESOLVED_PROVIDER="tensorrt"
                info "Jetson TensorRT FP16 + CUDA ONNX Runtime ready."
            else
                if ! RESOLVED_PROVIDER="$("$PY" -m scripts.check_tensorrt --provider tensorrt)"; then
                    die "Đã hủy cài đặt vì máy chưa có TensorRT."
                fi
                RESOLVED_PROVIDER="$(printf '%s' "$RESOLVED_PROVIDER" | tr -d '\r\n')"
            fi
        elif [[ "$REQUESTED_PROVIDER" == "cuda" ]]; then
            RESOLVED_PROVIDER="cuda"
            info "Jetson GPU ONNX Runtime ready (CUDAExecutionProvider + CPUExecutionProvider)."
        else
            if [[ "$TENSORRT_READY" == true ]]; then
                RESOLVED_PROVIDER="tensorrt"
                info "Jetson TensorRT FP16 + CUDA ONNX Runtime ready."
            else
                RESOLVED_PROVIDER="auto"
                warn "CUDA GPU sẵn sàng nhưng máy chưa có TensorRT (TensorrtExecutionProvider / libnvinfer). Khi chạy 'bash start-fta-jetson.sh', hệ thống sẽ thông báo và chờ bạn xác nhận."
            fi
        fi
    else
        if [[ "$REQUESTED_PROVIDER" == "tensorrt" ]]; then
            if ! RESOLVED_PROVIDER="$("$PY" -m scripts.check_tensorrt --provider tensorrt)"; then
                die "Đã hủy cài đặt vì máy chưa có TensorRT."
            fi
            RESOLVED_PROVIDER="$(printf '%s' "$RESOLVED_PROVIDER" | tr -d '\r\n')"
        else
            RESOLVED_PROVIDER="cpu"
            if [[ "$REQUESTED_PROVIDER" == "cuda" ]]; then
                warn "Yêu cầu --provider gpu/cuda nhưng không cài được onnxruntime-gpu; FTA đã fallback về CPU để vẫn chạy ổn định."
            fi
        fi
    fi
fi

"$PY" -m pip check
"$PY" -c 'import cv2, faiss, insightface, onnxruntime as ort; providers = ort.get_available_providers(); assert "CPUExecutionProvider" in providers; print("Imports OK; providers:", providers)'

# ---------------------------------------------------------------------------
# Optional go2rtc ARM64 installation (non-fatal if unavailable)
# ---------------------------------------------------------------------------
GO2RTC_STATUS="skipped"
GO2RTC_DIR="$PROJECT_ROOT/camera_test"
GO2RTC_BIN="$GO2RTC_DIR/go2rtc"
GO2RTC_VERSION="${FTA_GO2RTC_VERSION:-1.9.15}"
GO2RTC_URL="${FTA_GO2RTC_URL:-https://github.com/AlexxIT/go2rtc/releases/download/v${GO2RTC_VERSION}/go2rtc_linux_arm64}"

if [[ "$SKIP_GO2RTC" == false ]]; then
    info "Checking/installing go2rtc (Linux ARM64) for future camera speaker audio..."
    mkdir -p "$GO2RTC_DIR"
    if [[ -x "$GO2RTC_BIN" ]] && "$GO2RTC_BIN" --version >/dev/null 2>&1; then
        GO2RTC_VER_OUT="$("$GO2RTC_BIN" --version 2>&1 | head -n 1 || true)"
        info "Reusing existing go2rtc ARM64 binary: $GO2RTC_VER_OUT"
        GO2RTC_STATUS="ready ($GO2RTC_VER_OUT)"
    else
        TMP_GO2RTC="$(mktemp "$GO2RTC_DIR/.go2rtc.tmp.XXXXXX")"
        if curl --fail --location --retry 3 --connect-timeout 15 --max-time 120 \
            --proto '=https' --tlsv1.2 "$GO2RTC_URL" -o "$TMP_GO2RTC" \
            && chmod +x "$TMP_GO2RTC" \
            && "$TMP_GO2RTC" --version >/dev/null 2>&1; then
            mv -f "$TMP_GO2RTC" "$GO2RTC_BIN"
            GO2RTC_VER_OUT="$("$GO2RTC_BIN" --version 2>&1 | head -n 1 || true)"
            info "Installed go2rtc ARM64: $GO2RTC_VER_OUT"
            GO2RTC_STATUS="ready ($GO2RTC_VER_OUT)"
        else
            rm -f "$TMP_GO2RTC"
            GO2RTC_STATUS="failed"
            warn "Không thể cài đặt go2rtc trên ARM64 (URL: $GO2RTC_URL)."
            warn "Nguyên nhân có thể do mất mạng, bị chặn tải từ GitHub Releases hoặc binary không tương thích."
            warn "Hệ thống nhận diện và chấm công vẫn tiếp tục bình thường; sau này bạn có thể tải thủ công go2rtc_linux_arm64 vào camera_test/go2rtc."
        fi
    fi

    if [[ ! -f "$GO2RTC_DIR/go2rtc.yaml" && ! -f "$GO2RTC_DIR/go2rtc.yaml.example" ]]; then
        cat > "$GO2RTC_DIR/go2rtc.yaml.example" <<'YAML'
api:
  listen: "127.0.0.1:1984"

rtsp:
  listen: "127.0.0.1:8554"

ffmpeg:
  bin: "ffmpeg"

streams:
  imou:
    - "rtsp://USER:PASSWORD@IP_CAMERA:554/cam/realmonitor?channel=1&subtype=0&unicast=true&proto=Onvif"
YAML
    fi
fi

# ---------------------------------------------------------------------------
# Prepare root .env (preserve existing cameras/DB; disable speaker audio by default)
# ---------------------------------------------------------------------------
info "Preparing root .env; backing up existing configuration before changes..."
CREATED_ENV=false
if [[ ! -f .env ]]; then
    cp .env.example .env
    CREATED_ENV=true
fi

FTA_SETUP_CREATED_ENV="$CREATED_ENV" \
FTA_SETUP_PROVIDER="$RESOLVED_PROVIDER" \
FTA_SETUP_ENABLE_AUDIO="$ENABLE_AUDIO" \
"$PY" - <<'PY'
import os
import re
import secrets
import tempfile
from pathlib import Path
from dotenv import dotenv_values

path = Path('.env')
original = path.read_text(encoding='utf-8-sig')
text = original
values = dotenv_values(path)

created_env = os.environ.get('FTA_SETUP_CREATED_ENV') == 'true'
provider = os.environ.get('FTA_SETUP_PROVIDER', 'cpu')
enable_audio = os.environ.get('FTA_SETUP_ENABLE_AUDIO') == 'true'

updates = {
    'FACE_ONNX_PROVIDER': provider,
    'DEBUG': 'false',
}

ffmpeg_val = (values.get('CAMERA_AUDIO_FFMPEG_BIN') or '').strip()
is_windows_env = (
    ffmpeg_val.lower().endswith('.exe')
    or '\\' in ffmpeg_val
    or 'camera_test/ffmpeg' in ffmpeg_val.lower()
)
if not ffmpeg_val or is_windows_env:
    updates['CAMERA_AUDIO_FFMPEG_BIN'] = 'ffmpeg'

if enable_audio:
    updates['CAMERA_AUDIO_ENABLED'] = 'true'
elif created_env or is_windows_env:
    # Phase 1 on Jetson focuses on face recognition & attendance; speaker audio/VieNeu is enabled later.
    updates['CAMERA_AUDIO_ENABLED'] = 'false'
    updates['TTS_PROVIDER'] = 'edge'

samples = {
    '',
    'replace-me-with-a-random-secret',
    'your-super-secret-key-change-this-in-production',
    'fta-dev-secret-key-change-in-production',
}
if (values.get('JWT_SECRET_KEY') or '') in samples:
    updates['JWT_SECRET_KEY'] = secrets.token_hex(32)

for key, value in updates.items():
    pattern = r'(?m)^(?:export\s+)?' + re.escape(key) + r'\s*=.*$'
    replacement = key + '=' + value
    if re.search(pattern, text):
        text = re.sub(pattern, replacement, text)
    else:
        text = text.rstrip() + '\n' + replacement + '\n'

if text != original:
    with tempfile.NamedTemporaryFile(prefix='.env.before-jetson-', dir='.', delete=False) as backup:
        backup.write(path.read_bytes())
        print('Config backup:', backup.name)
    path.write_text(text, encoding='utf-8')
PY
chmod 600 .env

info "Checking settings and database connection..."
"$PY" -c 'from app.config import settings; settings.ensure_directories(); from app.core.database import engine; connection=engine.connect(); connection.close(); print("Database connection OK")'
"$PY" -m scripts.init_db

info "Preparing InsightFace model (buffalo_l, detection + recognition only; first run needs Internet)..."
"$PY" - <<'PY'
from app.config import settings
from app.services.face_recognition import FaceRecognitionService

service = FaceRecognitionService(
    model_name=settings.FACE_MODEL_NAME,
    models_dir=settings.MODELS_DIR,
    det_size=settings.FACE_DET_SIZE,
    onnx_provider=settings.FACE_ONNX_PROVIDER,
    trt_fp16=settings.FACE_TRT_FP16,
    trt_cache_dir=settings.FACE_TRT_CACHE_DIR,
    intra_threads=settings.FACE_ORT_INTRA_THREADS,
)
service.initialize()
assert service.is_initialized, "FaceRecognitionService failed to initialize"
mode = "GPU TensorRT" if service.is_using_tensorrt else ("GPU CUDA" if service.is_using_gpu else "CPU")
print(
    f"Face model ready on {mode} "
    f"(model={service.model_name}, modules={service.loaded_modules}, "
    f"configured={settings.FACE_ONNX_PROVIDER}, active={service.active_provider})"
)
PY

chmod +x start-fta-jetson.sh setup-fta-jetson.sh

info "Setup complete. Models loaded successfully; camera and attendance still need a live test."
printf 'Start:              bash start-fta-jetson.sh\n'
printf 'Switch runtime:     bash start-fta-jetson.sh --provider tensorrt|cuda|cpu|auto\n'
printf 'Configured ONNX:    FACE_ONNX_PROVIDER=%s (GPU runtime: %s, TensorRT ready: %s)\n' "$RESOLVED_PROVIDER" "$GPU_RUNTIME_INSTALLED" "$TENSORRT_READY"
printf 'go2rtc ARM64:       %s\n' "$GO2RTC_STATUS"
printf 'Config:             %s/.env\n' "$PROJECT_ROOT"
printf 'Default login:      admin / admin123 (change password on a new database)\n'
printf 'USB cameras:        v4l2-ctl --list-devices (run: sudo usermod -aG video "$USER")\n'
printf 'RTSP / IMOU:        set CAMERA_IMOU_ROTATE_RTSP / CAMERA_IMOU_FIXED_RTSP or CAMERA_SOURCE in .env\n'
printf 'Runtime time zone:  %s; verify the host clock is correct.\n' "$TZ"

if [[ "$START" == true ]]; then
    exec bash "$PROJECT_ROOT/start-fta-jetson.sh"
fi
