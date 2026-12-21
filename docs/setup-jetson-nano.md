# Cài và chạy FTA trực tiếp trên Jetson ARM64 (Orin Nano Super / Jetson Nano)

Quy trình này chạy trực tiếp bằng Python virtualenv trên Jetson ARM64, không dùng Docker.
Script hỗ trợ **Jetson Orin Nano Super Dev Kit (JetPack 6.x / Ubuntu 22.04 / CUDA 12.6)** lẫn các máy Jetson ARM64 chạy Debian/Ubuntu (glibc >= 2.27), cho phép chuyển linh hoạt giữa **TensorRT FP16**, **GPU (CUDA)** và **CPU** trong khi giữ nguyên model `buffalo_l` (tương thích hoàn toàn với dữ liệu khuôn mặt đã đăng ký).

Giai đoạn hiện tại tập trung vào **nhận diện khuôn mặt và chấm công**: mặc định script tắt phát âm thanh qua loa camera (`CAMERA_AUDIO_ENABLED=false`) và bỏ qua VieNeu (`TTS_PROVIDER=edge`), đồng thời cài sẵn `ffmpeg` và thử tải sẵn `go2rtc` ARM64 để thuận tiện bật loa camera ở giai đoạn sau.

## Cài đặt

Khuyến nghị dùng `git clone` trực tiếp trên Jetson để giữ đúng ký tự xuống dòng LF cho các script `.sh`:

```bash
git clone https://github.com/Datdevpro/FTA---Face-Tracking-Attendance.git FTA
cd FTA
bash setup-fta-jetson.sh
```

> Nếu bạn chép thư mục từ Windows qua USB/SCP thay vì `git clone`, không cần chép `venv/`, `.venv-vieneu/` hay `.jetson-build/`. Nếu gặp lỗi `\r`, chạy:
> `sed -i 's/\r$//' setup-fta-jetson.sh start-fta-jetson.sh`

Script sẽ yêu cầu mật khẩu `sudo` khi cài gói hệ thống. Không thêm `sudo` trước `bash setup-fta-jetson.sh`.

### Tùy chọn CPU / GPU khi cài đặt

```bash
# Mặc định (--provider auto): tự thử cài onnxruntime-gpu cho JetPack 6 (CUDA 12.x),
# nếu không tương thích hoặc không tải được sẽ tự động fallback về CPU an toàn.
bash setup-fta-jetson.sh

# Ép dùng chế độ GPU (nếu không cài được sẽ cảnh báo rõ và fallback CPU để không hỏng cài đặt)
bash setup-fta-jetson.sh --provider gpu

# Chỉ cài chế độ CPU
bash setup-fta-jetson.sh --provider cpu

# Cài xong khởi động ngay
bash setup-fta-jetson.sh --start
```

Các tùy chọn bổ sung:

- `--skip-go2rtc`: bỏ qua bước tải binary `go2rtc` ARM64.
- `--enable-audio`: đặt `CAMERA_AUDIO_ENABLED=true` trong `.env` (dùng cho giai đoạn bật loa camera).
- `FTA_ORT_GPU_INDEX_URL=...` hoặc `FTA_ORT_GPU_WHEEL=...`: chỉ định nguồn wheel `onnxruntime-gpu` tùy chỉnh nếu dùng phiên bản JetPack/CUDA khác mặc định (`https://pypi.jetson-ai-lab.io/jp6/cu126` hoặc `cu122`).
- `FTA_BUILD_JOBS=2`: số luồng biên dịch song song (script tự chọn `2` nếu RAM >= 7 GB như Orin Nano Super, hoặc `1` với máy 4 GB).

### Script thực hiện

1. Kiểm tra Linux ARM64 (`aarch64`), Debian/Ubuntu, `glibc >= 2.27` và nhận diện phiên bản JetPack/CUDA (nếu có).
2. Cài compiler, thư viện build Python, `ffmpeg`, `libglib2.0-0` và `v4l-utils`.
3. Tái sử dụng Python 3.10 có sẵn của hệ thống (trên JetPack 6 / Ubuntu 22.04 có sẵn Python 3.10.12 nên không cần build Python). Chỉ tải và build Python 3.10.21 trong `.jetson-python/` khi máy thiếu Python 3.10 (ví dụ JetPack 4 cũ).
4. Tạo `.venv-jetson/`, cài `requirements-jetson.txt` (giữ `numpy==1.26.4` tương thích InsightFace).
5. Tùy theo `--provider`: giữ `onnxruntime` CPU hoặc thay bằng `onnxruntime-gpu` cho JetPack 6, sau đó chạy `pip check` và kiểm tra import thực tế.
6. Thử tải và kiểm tra binary `go2rtc` (`go2rtc_linux_arm64`) vào `camera_test/go2rtc`. **Nếu không thể cài `go2rtc` trên ARM64** (mất mạng, bị chặn GitHub, binary không chạy được), script xuất cảnh báo `[WARNING]` rõ ràng và tiếp tục cài đặt FTA bình thường.
7. Tạo hoặc cập nhật `.env` (tự sao lưu `.env.before-jetson-*` nếu thay đổi): tắt `DEBUG`, thay `JWT_SECRET_KEY` mẫu, đặt `FACE_ONNX_PROVIDER`, chuẩn hóa `CAMERA_AUDIO_FFMPEG_BIN=ffmpeg`, và đặt `CAMERA_AUDIO_ENABLED=false`, `TTS_PROVIDER=edge` cho giai đoạn nhận diện/chấm công.
8. Kiểm tra database, chạy `scripts.init_db`, tải và kiểm tra model nhận diện InsightFace (`buffalo_l`).

## Khởi động, chuyển đổi CPU / GPU và dừng

```bash
# Chạy theo FACE_ONNX_PROVIDER đã lưu trong .env
bash start-fta-jetson.sh

# Ghi đè nhanh chế độ suy luận cho lần chạy hiện tại mà không cần sửa .env
bash start-fta-jetson.sh --provider tensorrt  # hoặc --trt (FP16 + engine cache trên đĩa)
bash start-fta-jetson.sh --provider cuda      # hoặc --gpu
bash start-fta-jetson.sh --provider cpu       # hoặc --cpu
bash start-fta-jetson.sh --provider auto
```

> **Kiểm tra TensorRT tương tác:** Khi chạy chế độ `tensorrt` hoặc `auto` mà máy chưa có TensorRT (`TensorrtExecutionProvider` / `libnvinfer`), `start-fta-jetson.sh` sẽ hiển thị thông báo chi tiết và **dừng chờ bạn chọn** tiếp tục bằng GPU CUDA, CPU hay hủy để cài TensorRT trước. Khi chạy dạng dịch vụ nền không có terminal, dùng thêm `--non-interactive` cùng `--provider cuda` hoặc `--provider cpu`.

> Lưu ý: Để chạy chế độ `tensorrt` hoặc `cuda`/`gpu`, môi trường `.venv-jetson` cần đã cài `onnxruntime-gpu` (bằng `bash setup-fta-jetson.sh --provider auto` hoặc `--provider gpu`). Khi đã cài `onnxruntime-gpu`, cả `CUDAExecutionProvider` và `CPUExecutionProvider` (và `TensorrtExecutionProvider` nếu đã cài JetPack TensorRT) đều có sẵn nên bạn có thể chuyển đổi ngay lúc khởi động.

Truy cập `http://IP_JETSON:1900` từ máy cùng mạng (`hostname -I` để xem IP). Tài khoản mặc định khi database mới là `admin` / `admin123`. Nhấn `Ctrl+C` để dừng server.

Launcher dùng 1 Uvicorn worker, tắt reload, tự động thêm `/usr/local/cuda/lib64` vào `LD_LIBRARY_PATH` (nếu có), tự điều chỉnh `OMP_NUM_THREADS` / `OPENBLAS_NUM_THREADS` (mặc định 4 luồng trên máy >= 4 nhân như Orin Nano Super), và đặt múi giờ `Asia/Ho_Chi_Minh` (có thể đổi bằng `FTA_TIMEZONE=...`).

## Camera và cấu hình

Sửa `.env` ở thư mục gốc của repository rồi khởi động lại FTA:

```dotenv
HOST=0.0.0.0
PORT=1900
DATABASE_URL=sqlite:///./data/fta.db

# Camera Feed dropdown: Webcam = 0; điền URL RTSP nếu dùng camera IMOU
CAMERA_SOURCE=0
CAMERA_IMOU_ROTATE_RTSP=""
CAMERA_IMOU_FIXED_RTSP=""

CAMERA_WIDTH=640
CAMERA_HEIGHT=480
CAMERA_FPS=15
STREAM_PREVIEW_FPS=10
RECOGNITION_INTERVAL_FRAMES=5
RECOGNITION_MAX_STALE_MS=1500

FACE_MODEL_NAME=buffalo_l
# Linh hoạt: tensorrt (FP16), cuda (GPU), auto hoặc cpu
FACE_ONNX_PROVIDER=auto
FACE_DET_SIZE=320
FACE_TRT_FP16=true
FACE_TRT_CACHE_DIR=./data/models/trt_cache

# Theo dõi khuôn mặt nhẹ (bỏ qua ArcFace lặp lại với track đã nhận diện)
FACE_TRACKER_ENABLED=true
FACE_TRACKER_REVERIFY_SECONDS=3.0
FACE_TRACKER_UNKNOWN_RETRY_SECONDS=0.75
STREAM_PREVIEW_MAX_WIDTH=720

# Giai đoạn 1: chỉ nhận diện & chấm công (tắt loa camera và VieNeu)
CAMERA_AUDIO_ENABLED=false
CAMERA_AUDIO_FFMPEG_BIN=ffmpeg
TTS_PROVIDER=edge
```

- **USB Webcam**: chạy `v4l2-ctl --list-devices` để xem thiết bị (`/dev/video0` tương ứng `CAMERA_SOURCE=0`). Nếu thiếu quyền thiết bị, chạy:
  ```bash
  sudo usermod -aG video "$USER"
  ```
  Sau đó đăng xuất và đăng nhập lại.
- **Camera IP RTSP (IMOU)**: điền `CAMERA_IMOU_ROTATE_RTSP` và/hoặc `CAMERA_IMOU_FIXED_RTSP` trong `.env` để chọn ngay từ dropdown trên trang Camera Feed.
- **Camera cáp dẹt CSI (MIPI CSI-2)**: bản `opencv-python-headless` từ PyPI không hỗ trợ trực tiếp Argus/GStreamer của Jetson.

## Kiểm tra hoạt động sau khi chạy

Mở terminal thứ hai trên Jetson:

```bash
curl -fsS http://127.0.0.1:1900/api/health
curl -fsS -X POST http://127.0.0.1:1900/api/camera/start
sleep 3
curl -fsS http://127.0.0.1:1900/api/camera/status
```

Kiểm tra trong JSON trả về từ `/api/health`:

- `face_model_loaded`: phải là `true`
- `face_provider_active`: `CUDAExecutionProvider` (khi chạy GPU) hoặc `CPUExecutionProvider` (khi chạy CPU)
- `face_using_gpu`: `true` (GPU) hoặc `false` (CPU)

Sau đó mở giao diện web, tạo nhân viên, đăng ký ảnh khuôn mặt, bật Camera Feed và kiểm tra bản ghi chấm công cùng báo cáo.

## Bật loa camera với `go2rtc` cho giai đoạn sau

Khi đã nghiệm thu xong giai đoạn nhận diện & chấm công và muốn bật giọng đọc qua loa camera IMOU:

1. Kiểm tra `camera_test/go2rtc --version` (đã được `setup-fta-jetson.sh` tải sẵn nếu mạng cho phép; nếu chưa có, tải `go2rtc_linux_arm64` từ [AlexxIT/go2rtc Releases](https://github.com/AlexxIT/go2rtc/releases) vào `camera_test/go2rtc` và `chmod +x camera_test/go2rtc`).
2. Tạo `camera_test/go2rtc.yaml` từ file mẫu `camera_test/go2rtc.yaml.example`, điền đúng URL RTSP ONVIF của camera IMOU (`ffmpeg: bin: "ffmpeg"`).
3. Trong `.env`, đặt `CAMERA_AUDIO_ENABLED=true` và `CAMERA_AUDIO_FFMPEG_BIN=ffmpeg`.
4. Khởi động lại bằng `bash start-fta-jetson.sh` — script sẽ tự gọi `scripts.start_go2rtc` để bật `camera_test/go2rtc` ở chế độ nền.

## Sao lưu dữ liệu và xử lý lỗi

Dừng FTA trước khi sao lưu `data/`:

```bash
mkdir -p backups
tar -czf "backups/fta-data-$(date +%Y%m%d-%H%M%S).tar.gz" data
```

| Lỗi | Cách xử lý |
| --- | --- |
| `bad interpreter` hoặc ký tự `\r` | Chuyển script sang LF: `sed -i 's/\r$//' setup-fta-jetson.sh start-fta-jetson.sh` |
| Không cài được `onnxruntime-gpu` | Script tự fallback về CPU. Kiểm tra JetPack (`cat /etc/nv_tegra_release`), CUDA (`nvcc --version`), hoặc truyền `FTA_ORT_GPU_INDEX_URL` / `FTA_ORT_GPU_WHEEL` |
| Cảnh báo không cài được `go2rtc` trên ARM64 | Không ảnh hưởng nhận diện/chấm công. Khi cần loa camera, tải thủ công `go2rtc_linux_arm64` vào `camera_test/go2rtc` và `chmod +x` |
| Không mở được USB webcam | Chạy `sudo usermod -aG video "$USER"`, đăng xuất rồi đăng nhập lại; kiểm tra `v4l2-ctl --list-devices` |
| Model tải lỗi | Kiểm tra kết nối Internet, dung lượng trống (`df -h`) và thư mục `data/models/models/buffalo_l/` |
| Chạy chậm hoặc thiếu RAM | Thử chuyển sang GPU (`--provider cuda`), giảm `STREAM_PREVIEW_FPS` hoặc tăng `RECOGNITION_INTERVAL_FRAMES` |
