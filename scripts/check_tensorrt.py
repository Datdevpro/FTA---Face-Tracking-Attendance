"""
Interactive TensorRT / GPU provider check before launching FTA on Jetson.

When TensorRT is requested (or `auto` mode is used) and TensorRT is not
available on the device, notifies the user in Vietnamese and waits for their
confirmation before falling back to CUDA / CPU or cancelling startup.
"""

from __future__ import annotations

import argparse
import sys
from typing import Any, Callable, Dict, Optional

from app.config import settings
from app.services.face_recognition import inspect_onnx_providers


def resolve_provider_interactively(
    requested_provider: str,
    provider_info: Dict[str, Any],
    *,
    is_tty: bool = True,
    non_interactive: bool = False,
    input_fn: Callable[[str], str] = input,
    output_stream=None,
) -> Optional[str]:
    """
    Validate runtime provider availability and prompt the user when TensorRT
    (or requested GPU provider) is unavailable.

    Returns:
        Resolved provider string ('tensorrt', 'cuda', or 'cpu'), or None if
        the user chose to cancel startup.
    """
    out = output_stream or sys.stderr
    req = (requested_provider or "auto").strip().lower()
    if req == "trt":
        req = "tensorrt"
    elif req == "gpu":
        req = "cuda"

    has_trt = bool(provider_info.get("has_tensorrt"))
    has_trt_provider = bool(provider_info.get("has_tensorrt_provider"))
    has_trt_lib = bool(provider_info.get("has_tensorrt_library"))
    has_cuda = bool(provider_info.get("has_cuda"))
    available = provider_info.get("available_providers") or []

    # Explicit CPU mode needs no TensorRT/GPU prompt
    if req == "cpu":
        return "cpu"

    # TensorRT or auto mode with TensorRT ready -> use TensorRT directly
    if req in {"tensorrt", "auto"} and has_trt:
        print(
            "[FTA] Đã phát hiện TensorRT (TensorrtExecutionProvider + libnvinfer). "
            "Sẽ chạy suy luận với TensorRT FP16 (buffalo_l).",
            file=out,
            flush=True,
        )
        return "tensorrt"

    # Explicit CUDA mode with CUDA ready -> proceed directly (inform about TensorRT)
    if req == "cuda" and has_cuda:
        if not has_trt:
            print(
                "[FTA] Đang dùng GPU CUDA (CUDAExecutionProvider). "
                "Lưu ý: TensorRT chưa khả dụng trên máy này.",
                file=out,
                flush=True,
            )
        return "cuda"

    # TensorRT missing (in tensorrt/auto mode) OR CUDA missing (in cuda mode)
    print("", file=out)
    print("=" * 68, file=out)
    if req in {"tensorrt", "auto"} and not has_trt:
        print(
            "[CẢNH BÁO] Máy hiện KHÔNG có TensorRT khả dụng cho ONNX Runtime!",
            file=out,
        )
        print(
            f"  - TensorrtExecutionProvider trong onnxruntime: "
            f"{'Có' if has_trt_provider else 'Không'}",
            file=out,
        )
        print(
            f"  - Thư viện hệ thống libnvinfer (TensorRT):    "
            f"{'Có' if has_trt_lib else 'Không'}",
            file=out,
        )
    else:
        print(
            "[CẢNH BÁO] Máy hiện KHÔNG có GPU CUDA (CUDAExecutionProvider) khả dụng!",
            file=out,
        )

    print(f"  - Providers hiện có: {', '.join(available) or 'Không có'}", file=out)
    print(
        "  - Gợi ý Jetson JetPack 6: chạy `sudo apt-get install -y nvidia-jetpack` "
        "rồi chạy lại `bash setup-fta-jetson.sh --provider gpu`.",
        file=out,
    )
    print("=" * 68, file=out)

    if non_interactive or not is_tty:
        print(
            "[FTA] Đang chạy ở chế độ không tương tác nên không thể chờ phản hồi. "
            "Hủy khởi động để tránh chạy sai provider (hãy chỉ định rõ --provider cuda hoặc --provider cpu).",
            file=out,
            flush=True,
        )
        return None

    if has_cuda:
        print("Bạn muốn xử lý thế nào?", file=out)
        print("  [1] Tiếp tục chạy bằng GPU CUDA (CUDAExecutionProvider)", file=out)
        print("  [2] Tiếp tục chạy bằng CPU (CPUExecutionProvider)", file=out)
        print("  [3] Hủy khởi động để cài TensorRT trước", file=out)
        prompt_text = "Nhập lựa chọn của bạn (1/2/3): "
        valid_choices = {"1": "cuda", "2": "cpu", "3": None}
    else:
        print("Bạn muốn xử lý thế nào?", file=out)
        print("  [1] Tiếp tục chạy bằng CPU (CPUExecutionProvider)", file=out)
        print("  [2] Hủy khởi động để cài JetPack / CUDA / TensorRT trước", file=out)
        prompt_text = "Nhập lựa chọn của bạn (1/2): "
        valid_choices = {"1": "cpu", "2": None}

    while True:
        try:
            print(prompt_text, end="", file=out, flush=True)
            answer = input_fn("").strip().lower()
        except (EOFError, KeyboardInterrupt):
            print("\n[FTA] Đã hủy khởi động theo yêu cầu người dùng.", file=out, flush=True)
            return None

        if answer in valid_choices:
            chosen = valid_choices[answer]
            if chosen is None:
                print("[FTA] Đã hủy khởi động. Hãy cài TensorRT rồi chạy lại.", file=out, flush=True)
            else:
                print(
                    f"[FTA] Đã xác nhận tiếp tục chạy bằng provider: {chosen.upper()}",
                    file=out,
                    flush=True,
                )
            return chosen

        if answer in {"cuda", "gpu"} and has_cuda:
            return "cuda"
        if answer == "cpu":
            return "cpu"
        if answer in {"n", "no", "q", "quit", "cancel", "huy"}:
            print("[FTA] Đã hủy khởi động.", file=out, flush=True)
            return None

        print(
            f"Lựa chọn '{answer}' không hợp lệ. Vui lòng nhập một trong: {', '.join(valid_choices)}.",
            file=out,
            flush=True,
        )


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Check TensorRT/GPU provider availability and confirm fallback."
    )
    parser.add_argument(
        "--provider",
        default=None,
        help="Configured provider (tensorrt, trt, auto, cuda, gpu, cpu). Defaults to FACE_ONNX_PROVIDER.",
    )
    parser.add_argument(
        "--non-interactive",
        action="store_true",
        help="Fail instead of prompting when TensorRT/requested GPU provider is missing.",
    )
    args = parser.parse_args(argv)

    requested = args.provider or settings.FACE_ONNX_PROVIDER or "auto"
    provider_info = inspect_onnx_providers()
    chosen = resolve_provider_interactively(
        requested,
        provider_info,
        is_tty=sys.stdin.isatty(),
        non_interactive=args.non_interactive,
    )
    if chosen is None:
        return 2

    # Print only the final resolved provider to stdout so shell scripts can capture it cleanly.
    print(chosen, flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
