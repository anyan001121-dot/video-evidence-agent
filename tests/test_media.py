import hashlib
import shutil
import sys

import pytest

from video_evidence.media import command
from video_evidence.providers import Provider
from video_evidence.repository import LeaseLost
from video_evidence.runner import run_job
from video_evidence.schemas import AnalysisRequest
from video_evidence.storage import Storage


def test_native_process_timeout_and_cancellation():
    with pytest.raises(TimeoutError):
        command([sys.executable, "-c", "import time; time.sleep(10)"], timeout=0.1)

    def cancelled():
        raise LeaseLost("cancelled")

    with pytest.raises(LeaseLost):
        command([sys.executable, "-c", "import time; time.sleep(10)"], guard=cancelled)


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="Native FFmpeg is not installed")
@pytest.mark.parametrize("with_ocr", [False, True])
def test_real_media_extraction_with_fixed_asr(repo, tmp_path, with_ocr):
    if with_ocr and not shutil.which("tesseract"):
        pytest.skip("Native Tesseract is not installed")
    repo.settings.ocr_enabled = with_ocr
    repo.settings.ocr_languages = "eng"
    path = tmp_path / "sample.mp4"
    command(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=c=white:s=320x240:r=10",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=16000",
            "-t",
            "2",
            "-c:v",
            "mpeg4",
            "-c:a",
            "aac",
            "-y",
            str(path),
        ]
    )
    fingerprint = hashlib.sha256(path.read_bytes()).hexdigest()
    Storage(repo.settings).put(path, fingerprint)
    video = repo.register_upload("Native smoke", fingerprint, fingerprint)

    class FixedAsr(Provider):
        def transcribe(self, audio):
            assert audio.stat().st_size > 0
            return "合成媒体测试音频，固定 ASR 响应。"

    job = repo.submit(video.id, AnalysisRequest(goal="总结整段视频"))
    run_job(repo, job.id, FixedAsr)
    assert repo.job(job.id).status == "COMPLETED_WITH_WARNINGS"
    evidence = repo.evidence(video.id)
    assert len(evidence) == 1 and 1900 <= evidence[0].end_ms <= 2100
    if with_ocr:
        assert repo.checkpoint(job.id, "media:ocr:0") is not None
    assert not list((repo.settings.data_dir / "tmp").iterdir())


def test_storage_key_cannot_escape_private_root(settings, tmp_path):
    with pytest.raises(ValueError):
        Storage(settings).download("../../secret", tmp_path / "result")
