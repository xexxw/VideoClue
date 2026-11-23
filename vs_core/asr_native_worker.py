"""Optional native ASR runtime. Stdout carries only the worker result."""
from __future__ import annotations

import argparse
import contextlib
import json
import math
import wave
import sys
from pathlib import Path

# A directly executed worker must not shadow urllib's standard-library http.
_HERE = Path(__file__).resolve().parent
sys.path[:] = [entry for entry in sys.path if Path(entry).resolve() != _HERE]


def speech_ranges(samples, np):
    """Split on long, very quiet gaps, keeping a short margin around speech."""
    frame = 1600  # 100 ms at 16 kHz
    frames = samples[:len(samples) // frame * frame].reshape(-1, frame)
    if not len(frames):
        return [(0, len(samples))]
    peaks = np.maximum(frames.max(axis=1).astype("int32"), -frames.min(axis=1).astype("int32"))
    threshold = min(120, max(2, int(peaks.max() * 0.015)))
    quiet = peaks <= threshold
    boundaries = np.flatnonzero(np.diff(np.r_[False, quiet, False]))
    ranges = []
    position = 0
    padding = 4000
    for start, end in boundaries.reshape(-1, 2):
        if end - start < 15:
            continue
        stop = int(start) * frame
        if stop > position:
            ranges.append((position, min(stop + padding, len(samples))))
        position = max(0, int(end) * frame - padding) if end < len(frames) else int(end) * frame
    trailing = samples[position:]
    if len(trailing) and (len(trailing) >= frame or np.any(trailing)):
        ranges.append((position, len(samples)))
    return ranges


_RATE = 16000
_QWEN_LANGUAGES = dict(zip(
    "zh en yue ar de fr es pt id it ko ru th vi ja tr hi ms nl sv da fi pl cs fil fa el ro hu mk".split(),
    ("Chinese English Cantonese Arabic German French Spanish Portuguese Indonesian Italian Korean Russian "
     "Thai Vietnamese Japanese Turkish Hindi Malay Dutch Swedish Danish Finnish Polish Czech Filipino "
     "Persian Greek Romanian Hungarian Macedonian").split(),
))


def qwen_windows(samples, np):
    """Cap model input and prefer a quiet boundary in the last three seconds."""
    cap, step = 30 * _RATE, _RATE // 10
    for start, end in speech_ranges(samples, np):
        while end - start > cap:
            lo, hi = start + cap - 3 * _RATE, start + cap
            windows = samples[lo:hi].reshape(-1, step).astype(np.float32)
            cut = lo + int(np.argmin((windows * windows).mean(axis=1))) * step + step // 2
            yield start, cut
            start = cut
        if end > start:
            yield start, end


def aligned_cues(text, words, offset, duration):
    """Group aligned words into readable cues while preserving original punctuation."""
    items = []
    cursor = 0
    folded_text = text.lower()
    for word in words:
        token = word.text.strip()
        if not token:
            continue
        pos = folded_text.find(token.lower(), cursor)
        start, end = float(word.start_time), float(word.end_time)
        if pos < 0 or not math.isfinite(start) or not math.isfinite(end):
            return [{"start": offset, "end": offset + duration, "text": text}]
        cursor = pos + len(token)
        items.append((pos, cursor, max(0.0, min(start, duration)), max(0.0, min(end, duration))))
    if not items:
        return [{"start": offset, "end": offset + duration, "text": text}]
    result = []
    begin_text = 0
    begin_time = items[0][2]
    for index, (_, token_end, _, end) in enumerate(items):
        last = index + 1 == len(items)
        next_pos, _, next_start, _ = items[index + 1] if not last else (len(text), 0, duration, duration)
        gap = text[token_end:next_pos]
        boundary = last or any(char in "。！？!?；;\n" for char in gap)
        boundary = boundary or (next_start - end) >= 0.75 or next_pos - begin_text >= 48
        boundary = boundary or end - begin_time >= 8
        if boundary:
            body = text[begin_text:next_pos].strip()
            if body:
                stop = min(duration, max(end, begin_time + 0.04))
                result.append({"start": offset + min(begin_time, stop), "end": offset + stop, "text": body})
            begin_text, begin_time = next_pos, next_start
    return result


def transcribe_qwen(args) -> list[dict]:
    import numpy as np

    language = _QWEN_LANGUAGES.get(args.language)
    with wave.open(args.wav, "rb") as audio:
        if (audio.getframerate(), audio.getnchannels(), audio.getsampwidth()) != (_RATE, 1, 2):
            raise ValueError("Qwen worker requires 16 kHz mono PCM16 WAV")
        samples = np.frombuffer(audio.readframes(audio.getnframes()), dtype="<i2")
    ranges = list(qwen_windows(samples, np))
    if not ranges:
        return []
    segments = []
    if args.engine == "qwen-mlx":
        from mlx_audio.stt import load

        model = load(args.model)
        aligner = load(args.aligner)
        for left, right in ranges:
            waveform = samples[left:right].astype(np.float32) / 32768
            result = model.generate(waveform, language=language, max_tokens=1024)
            text = result.text.strip()
            if text:
                detected = language or next((seg.get("language") for seg in result.segments or []
                                             if seg.get("language")), None)
                align_language = detected or "Chinese"
                if align_language.lower() == "cantonese":
                    align_language = "Chinese"
                words = aligner.generate(audio=waveform, text=text, language=align_language)
                segments.extend(aligned_cues(text, words, left / _RATE, (right-left) / _RATE))
        return segments

    import sherpa_onnx

    model_path = Path(args.model)
    model = sherpa_onnx.OfflineRecognizer.from_qwen3_asr(
        conv_frontend=str(model_path / "conv_frontend.onnx"),
        encoder=str(model_path / "encoder.int8.onnx"),
        decoder=str(model_path / "decoder.int8.onnx"),
        tokenizer=str(model_path / "tokenizer"),
        provider="cpu", num_threads=args.threads, max_total_len=512, max_new_tokens=256,
        temperature=1e-6,
    )
    for left, right in ranges:
        stream = model.create_stream()
        if language:
            stream.set_option("language", language)
        stream.accept_waveform(_RATE, samples[left:right].astype(np.float32) / 32768)
        model.decode_stream(stream)
        text = stream.result.text.strip()
        if text:
            segments.append({"start": left / _RATE, "end": right / _RATE, "text": text})
    return segments


def _probe(args) -> None:
    if args.engine in {"qwen-mlx", "mlx-whisper"}:
        import mlx.core as mx
        if not mx.metal.is_available():
            raise RuntimeError("Apple Metal is unavailable")
    if args.engine == "qwen-mlx":
        from mlx_audio.stt import load  # noqa: F401
        for folder in (Path(args.model), Path(args.aligner)):
            if not (folder / "config.json").is_file() or not any(folder.glob("*.safetensors")):
                raise RuntimeError(f"MLX weights are missing from {folder}")
    elif args.engine == "qwen-onnx":
        import sherpa_onnx
        if not hasattr(sherpa_onnx.OfflineRecognizer, "from_qwen3_asr"):
            raise RuntimeError("sherpa-onnx has no Qwen3-ASR runtime")
        model = Path(args.model)
        for filename in ("conv_frontend.onnx", "encoder.int8.onnx", "decoder.int8.onnx",
                         "tokenizer/vocab.json"):
            if not (model / filename).is_file():
                raise RuntimeError(f"Qwen3-ASR ONNX weights are missing: {model / filename}")
    elif args.engine == "mlx-whisper":
        import mlx_whisper  # noqa: F401
    else:
        import ctranslate2
        import faster_whisper  # noqa: F401
        compute = "int8_float16" if args.device == "cuda" else "int8"
        if compute not in ctranslate2.get_supported_compute_types(args.device):
            raise RuntimeError(f"{args.device} does not support {compute}")


def transcribe(args: argparse.Namespace) -> list[dict]:
    language = None if args.language == "auto" else args.language
    if args.engine == "mlx-whisper":
        import mlx_whisper
        import numpy as np
        from huggingface_hub import snapshot_download
        from huggingface_hub.errors import LocalEntryNotFoundError

        model = args.model
        if not Path(model).is_dir():
            try:
                model = snapshot_download(model, local_files_only=True)
            except LocalEntryNotFoundError:
                model = snapshot_download(model)
        with wave.open(args.wav, "rb") as audio:
            samples = np.frombuffer(audio.readframes(audio.getnframes()), dtype="<i2")
        result = []
        for left, right in speech_ranges(samples, np):
            waveform = samples[left:right].astype(np.float32)
            waveform *= 1 / 32768
            decoded = mlx_whisper.transcribe(
                waveform, path_or_hf_repo=model, language=language,
                fp16=True,
            )
            offset = left / 16000
            duration = (right - left) / 16000
            for segment in decoded["segments"]:
                start = max(0, segment["start"])
                end = min(duration, segment["end"])
                if start < end and segment["text"].strip():
                    result.append({"start": offset + start, "end": offset + end, "text": segment["text"]})
        return result

    from faster_whisper import WhisperModel

    compute = "int8_float16" if args.device == "cuda" else "int8"
    options = dict(device=args.device, compute_type=compute, cpu_threads=args.threads)
    from huggingface_hub.errors import LocalEntryNotFoundError

    try:
        model = WhisperModel(args.model, local_files_only=True, **options)
    except LocalEntryNotFoundError:
        model = WhisperModel(args.model, **options)
    segments, _ = model.transcribe(
        args.wav, beam_size=3, vad_filter=True, language=language,
        condition_on_previous_text=False,
    )
    return [{"start": s.start, "end": s.end, "text": s.text} for s in segments]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("engine", choices=["mlx-whisper", "faster-whisper", "qwen-mlx", "qwen-onnx"])
    parser.add_argument("--probe", action="store_true")
    parser.add_argument("--wav")
    parser.add_argument("--model", default="")
    parser.add_argument("--aligner", default="")
    parser.add_argument("--language", default="auto")
    parser.add_argument("--device", default="cpu")
    parser.add_argument("--threads", type=int, default=4)
    args = parser.parse_args()
    try:
        with contextlib.redirect_stdout(sys.stderr):
            if args.probe:
                _probe(args)
                result = {"ok": True}
            else:
                decode = transcribe_qwen if args.engine.startswith("qwen-") else transcribe
                result = {"segments": decode(args)}
    except Exception as exc:
        print(json.dumps({"error": f"{type(exc).__name__}: {exc}"}), flush=True)
        return 1
    print(json.dumps(result), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
