# dsh-plugin-videoclue

[DeepSeek Harness (DSH)](https://github.com/xexxw/VideoClue) thin plugin wrapper for **VideoClue · 声迹** — zero-dependency local video/audio transcription (Qwen3-ASR MLX / CUDA / ONNX), SQLite FTS5 timestamped search, Bilibili/YouTube/yt-dlp batch discovery, clickable Markdown export, and keyframe capture.

## Install

```bash
dsh plugin --profile web add dsh-plugin-videoclue
```

## Prerequisites

Install the Python core (`pip install git+https://github.com/xexxw/VideoClue.git` or clone [xexxw/VideoClue](https://github.com/xexxw/VideoClue)):

```bash
# Auto-detect Apple Silicon MLX / NVIDIA CUDA / Windows CPU
python3.12 setup_asr.py auto

# Mainland China mirror acceleration (Tsinghua PyPI + hf-mirror + GitHub proxy)
python3.12 setup_asr.py auto --mirror cn

# Fast Windows NVIDIA CUDA profile for Mainland China (PyPI/HF only)
py -3.12 setup_asr.py windows-cuda-whisper --mirror cn
```

## License

MIT
