"""Run inside the API container; uses real DB, Redis/Celery and S3, offline model."""

import hashlib
import json
import tempfile
import time
from pathlib import Path

import httpx

from video_evidence.config import get_settings
from video_evidence.storage import Storage

settings = get_settings()
with httpx.Client(
    base_url="http://127.0.0.1:8000",
    timeout=10,
    headers={"Authorization": "Bearer " + settings.api_key},
) as client:
    video = client.post(
        "/v1/videos/import", json=json.loads(Path("examples/course.json").read_text())
    )
    video.raise_for_status()
    submitted = client.post(
        f"/v1/videos/{video.json()['id']}/analyses", json={"goal": "总结整节课的重点"}
    )
    submitted.raise_for_status()
    job_id = submitted.json()["id"]
    for _ in range(90):
        status = client.get(f"/v1/jobs/{job_id}")
        status.raise_for_status()
        job = status.json()
        if job["status"] in {"COMPLETED", "COMPLETED_WITH_WARNINGS", "FAILED"}:
            assert job["status"] == "COMPLETED_WITH_WARNINGS", job
            assert job["result"]["coverage"]["cited_spans"] == 6, job
            break
        time.sleep(1)
    else:
        raise AssertionError("Celery analysis did not reach its terminal state")
    assert (
        client.get(f"/v1/jobs/{job_id}/events")
        .headers["content-type"]
        .startswith("text/event-stream")
    )

with tempfile.TemporaryDirectory() as directory:
    source, target = Path(directory) / "source", Path(directory) / "target"
    source.write_bytes(b"video-evidence-storage-smoke")
    key = "smoke/" + hashlib.sha256(source.read_bytes()).hexdigest()
    storage = Storage(settings)
    storage.put(source, key)
    storage.download(key, target)
    assert source.read_bytes() == target.read_bytes()
    storage._client().delete_object(Bucket=settings.s3_bucket, Key=key)
print("PASS: PostgreSQL migrations, durable outbox, Redis/Celery, API/SSE and MinIO roundtrip")
