from datetime import timedelta

import pytest
from sqlalchemy import update

from video_evidence.db import Job, now
from video_evidence.repository import MediaBusy
from video_evidence.retrieval import Retriever
from video_evidence.runner import run_job
from video_evidence.schemas import AnalysisRequest


def test_qdrant_adapter_with_real_in_memory_engine(repo, video, monkeypatch):
    import qdrant_client

    original = qdrant_client.QdrantClient
    monkeypatch.setattr(qdrant_client, "QdrantClient", lambda **_: original(":memory:"))

    class FixedEmbedding:
        def embed(self, texts):
            return [[1.0, 0.0] if "前序" in text else [0.0, 1.0] for text in texts]

    evidence = repo.evidence(video.id)
    ranked = Retriever(repo.settings, FixedEmbedding()).dense_rank("前序遍历", evidence)
    assert ranked == [next(e.id for e in evidence if "前序" in e.text)]


def test_waiting_for_shared_media_does_not_exhaust_execution_attempts(repo):
    video = repo.register_upload("Shared video", "a" * 64, "test-key")
    first = repo.submit(video.id, AnalysisRequest(goal="Goal A"))
    second = repo.submit(video.id, AnalysisRequest(goal="Goal B"))
    first_token, second_token = repo.claim(first.id), repo.claim(second.id)
    assert repo.claim_video(video.id, first.media_revision, first.id, first_token)
    with pytest.raises(MediaBusy):
        repo.claim_video(video.id, second.media_revision, second.id, second_token)
    repo.defer(second.id, second_token)
    assert repo.job(second.id).attempts == 0
    assert repo.job(second.id).status == "QUEUED"


def test_expired_worker_failure_cannot_finalize_job(repo, video):
    job = repo.submit(video.id, AnalysisRequest(goal="前序遍历"))
    token = repo.claim(job.id)
    with repo.sessions.begin() as db:
        db.execute(
            update(Job).where(Job.id == job.id).values(lease_until=now() - timedelta(seconds=1))
        )
    repo.fail(job.id, token, "Late failure")
    assert repo.job(job.id).status == "RUNNING"
    assert repo.claim(job.id) is not None


def test_worker_rejects_configuration_drift(repo, video):
    job = repo.submit(video.id, AnalysisRequest(goal="前序遍历"))
    repo.settings.workflow_revision = "different-prompt-version"
    run_job(repo, job.id)
    result = repo.job(job.id)
    assert result.status == "FAILED" and "configuration differs" in result.error
