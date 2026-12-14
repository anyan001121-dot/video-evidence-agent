import json
import math
import os
import re
import shutil
import signal
import subprocess
import tempfile
import time
from pathlib import Path

from .providers import ProviderError
from .repository import BudgetExceeded
from .schemas import SpanInput
from .storage import Storage


def command(args, *, timeout=120, guard=lambda: None):
    """Bound a native child process; kill its own process group on timeout/cancellation."""
    with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as errors:
        try:
            process = subprocess.Popen(
                args,
                stdout=output,
                stderr=errors,
                start_new_session=True,
                env={**os.environ, "OMP_THREAD_LIMIT": "1"},
            )
        except FileNotFoundError as exc:
            raise ProviderError(f"Required media executable is missing: {args[0]}") from exc
        started = time.monotonic()
        try:
            while process.poll() is None:
                guard()
                if time.monotonic() - started > timeout:
                    raise TimeoutError("Media process exceeded its execution limit")
                time.sleep(0.2)
            if process.returncode:
                raise ProviderError(
                    f"Media executable failed: {args[0]} (code {process.returncode})"
                )
            output.seek(0)
            errors.seek(0)
            return output.read(1024 * 1024).decode(errors="replace"), errors.read(
                1024 * 1024
            ).decode(errors="replace")
        finally:
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGTERM)
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGKILL)
                    process.wait(timeout=2)


def prepare_video(repo, job_id, token, provider):
    job = repo.job(job_id)
    video = repo.video(job.video_id)
    if not video.storage_key:
        return
    if not repo.claim_video(video.id, job.media_revision, job_id, token):
        return
    settings = repo.settings
    completed = False
    try:
        temp_root = settings.data_dir / "tmp"
        temp_root.mkdir(parents=True, exist_ok=True)
        if shutil.disk_usage(temp_root).free < settings.max_upload_bytes * 2 + 512 * 1024**2:
            raise BudgetExceeded("Not enough temporary disk space for configured maximum upload")
        with tempfile.TemporaryDirectory(dir=temp_root) as directory:
            folder = Path(directory)
            source = folder / "input.media"
            Storage(settings).download(video.storage_key, source)

            def guard():
                repo.renew(job_id, token)

            text, _ = command(
                [
                    "ffprobe",
                    "-v",
                    "error",
                    "-protocol_whitelist",
                    "file,pipe",
                    "-show_format",
                    "-show_streams",
                    "-of",
                    "json",
                    str(source),
                ],
                guard=guard,
            )
            info = json.loads(text)
            formats = set(info["format"]["format_name"].split(","))
            if not formats.intersection({"mov", "mp4", "matroska", "webm", "avi"}):
                raise ProviderError("Only MP4/MOV, Matroska/WebM and AVI containers are supported")
            duration = float(info["format"]["duration"])
            if not math.isfinite(duration) or not 0 < duration <= settings.max_video_seconds:
                raise BudgetExceeded("Video duration is invalid or exceeds MAX_VIDEO_SECONDS")
            streams = info.get("streams", [])
            if any(s.get("codec_type") == "audio" for s in streams):
                command(
                    [
                        "ffmpeg",
                        "-nostdin",
                        "-v",
                        "error",
                        "-protocol_whitelist",
                        "file,pipe",
                        "-i",
                        str(source),
                        "-vn",
                        "-ac",
                        "1",
                        "-ar",
                        "16000",
                        "-threads",
                        "1",
                        "-c:a",
                        "libmp3lame",
                        "-b:a",
                        "64k",
                        "-f",
                        "segment",
                        "-segment_time",
                        "60",
                        "-reset_timestamps",
                        "1",
                        str(folder / "audio_%05d.mp3"),
                    ],
                    timeout=600,
                    guard=guard,
                )
                for index, audio in enumerate(sorted(folder.glob("audio_*.mp3"))):
                    key = f"asr:{index}"
                    if repo.media_part(video.id, job.media_revision, key, job_id) is not None:
                        continue
                    transcript = provider.transcribe(audio)
                    # Preserve a durable completion marker even for a silent segment.
                    span = SpanInput.model_construct(
                        start_ms=index * 60000,
                        end_ms=min(int(duration * 1000), (index + 1) * 60000),
                        source="ASR",
                        text=transcript,
                    )
                    repo.save_media_part(video.id, job.media_revision, key, span, job_id, token)
            elif not settings.ocr_enabled:
                raise ProviderError(
                    "No audio stream; enable OCR_ENABLED for silent screen recordings"
                )

            if settings.ocr_enabled:
                interval = max(30, math.ceil(duration / settings.max_frames))
                _, log = command(
                    [
                        "ffmpeg",
                        "-nostdin",
                        "-v",
                        "info",
                        "-protocol_whitelist",
                        "file,pipe",
                        "-i",
                        str(source),
                        "-an",
                        "-vf",
                        f"select=isnan(prev_selected_t)+gte(t-prev_selected_t\\,{interval}),"
                        "scale=1280:720:force_original_aspect_ratio=decrease,showinfo",
                        "-vsync",
                        "vfr",
                        "-threads",
                        "1",
                        "-frames:v",
                        str(settings.max_frames),
                        str(folder / "frame_%05d.png"),
                    ],
                    timeout=600,
                    guard=guard,
                )
                timestamps = [float(t) for t in re.findall(r"pts_time:([0-9.]+)", log)]
                images = sorted(folder.glob("frame_*.png"))
                if len(timestamps) != len(images):
                    raise ProviderError(
                        "Cannot associate extracted frames with original timestamps"
                    )
                for index, (image, timestamp) in enumerate(zip(images, timestamps, strict=True)):
                    key = f"ocr:{index}"
                    if repo.media_part(video.id, job.media_revision, key, job_id) is not None:
                        continue
                    text, _ = command(
                        ["tesseract", str(image), "stdout", "-l", settings.ocr_languages],
                        timeout=60,
                        guard=guard,
                    )
                    if len(text) > 10000:
                        raise BudgetExceeded("OCR text exceeds per-frame evidence limit")
                    span = SpanInput.model_construct(
                        start_ms=int(timestamp * 1000),
                        end_ms=min(int(duration * 1000), int(timestamp * 1000) + 1),
                        source="OCR",
                        text=text.strip(),
                    )
                    repo.save_media_part(video.id, job.media_revision, key, span, job_id, token)
            completed = True
    finally:
        repo.release_video(video.id, token, job.media_revision if completed else None)
