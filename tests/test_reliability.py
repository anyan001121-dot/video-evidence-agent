from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pytest
from sqlalchemy import event, func, select, update

from video_evidence.db import Checkpoint, Job, Outbox, now
from video_evidence.providers import Provider
from video_evidence.repository import BudgetExceeded, LeaseLost, Retryable
from video_evidence.runner import run_job
from video_evidence.schemas import AnalysisRequest, Claim, ClaimVerdict, Draft, Review


def submit(repo, video):
    return repo.submit(video.id, AnalysisRequest(goal="总结整节课的重点"))


def test_submission_and_outbox_commit_atomically(repo, video):
    def reject(*_):
        raise RuntimeError("Injected outbox failure")

    event.listen(Outbox, "before_insert", reject)
    try:
        with pytest.raises(RuntimeError):
            submit(repo, video)
    finally:
        event.remove(Outbox, "before_insert", reject)
    with repo.sessions() as db:
        assert db.scalar(select(func.count()).select_from(Job)) == 0
        assert db.scalar(select(func.count()).select_from(Outbox)) == 0


def test_concurrent_submission_and_claim_are_idempotent(repo, video):
    with ThreadPoolExecutor(max_workers=4) as pool:
        ids = list(pool.map(lambda _: submit(repo, video).id, range(4)))
    assert len(set(ids)) == 1
    with ThreadPoolExecutor(max_workers=4) as pool:
        tokens = list(pool.map(lambda _: repo.claim(ids[0]), range(4)))
    assert sum(token is not None for token in tokens) == 1
    with repo.sessions() as db:
        assert db.scalar(select(func.count()).select_from(Outbox)) == 1


def test_late_worker_cannot_write_after_takeover(repo, video):
    job = submit(repo, video)
    old = repo.claim(job.id)
    with repo.sessions.begin() as db:
        db.execute(
            update(Job).where(Job.id == job.id).values(lease_until=now() - timedelta(seconds=1))
        )
    new = repo.claim(job.id)
    assert new and new != old
    with pytest.raises(LeaseLost):
        repo.finish(job.id, old, {"claims": []})
    with pytest.raises(LeaseLost):
        repo.save_checkpoint(job.id, old, "bad", {}, 0.5)
    repo.fail(job.id, old, "stale failure")
    assert repo.job(job.id).lease_token == new
    repo.finish(job.id, new, {"claims": [], "warnings": []})
    assert repo.job(job.id).status == "COMPLETED"


def test_cancel_invalidates_inflight_writes(repo, video):
    job = submit(repo, video)
    token = repo.claim(job.id)
    repo.cancel(job.id)
    with pytest.raises(LeaseLost):
        repo.finish(job.id, token, {})
    repo.fail(job.id, token, "cancelled worker")
    assert repo.job(job.id).status == "CANCELLED"


def test_expired_jobs_are_terminal_and_not_redelivered(repo, video):
    job = submit(repo, video)
    with repo.sessions.begin() as db:
        db.execute(
            update(Job).where(Job.id == job.id).values(deadline=now() - timedelta(seconds=1))
        )
    assert repo.due() == []
    assert repo.job(job.id).status == "FAILED"
    assert repo.claim(job.id) is None


def test_delivery_reservation_leaves_durable_recovery_record(repo, video):
    job = submit(repo, video)
    assert repo.reserve_delivery(job.id)
    assert not repo.reserve_delivery(job.id)
    with repo.sessions() as db:
        assert db.get(Outbox, job.id) is not None
    with repo.sessions.begin() as db:
        db.get(Outbox, job.id).next_send = now() - timedelta(seconds=1)
    assert job.id in repo.due()


def test_budget_survives_claims_and_cannot_be_reset_by_retry(repo, video):
    repo.settings.max_model_calls = 1
    job = submit(repo, video)
    token = repo.claim(job.id)
    repo.reserve_call(job.id, token, 100)
    with pytest.raises(BudgetExceeded):
        repo.reserve_call(job.id, token, 100)
    repo.fail(job.id, token, "budget")
    repo.retry(job.id)
    new = repo.claim(job.id)
    with pytest.raises(BudgetExceeded):
        repo.reserve_call(job.id, new, 1)


def test_review_failure_resumes_without_regenerating_draft(repo, video):
    class Flaky(Provider):
        planned = generated = reviewed = 0

        def plan(self, *args):
            type(self).planned += 1
            return super().plan(*args)

        def generate(self, goal, plan, evidence, feedback=None):
            type(self).generated += 1
            return Draft(claims=[Claim(text="本片段讨论数据结构。", evidence_ids=[evidence[0].id])])

        def review(self, claims, evidence):
            type(self).reviewed += 1
            if self.reviewed == 1:
                raise Retryable("Injected provider outage")
            return Review(
                checks=[
                    ClaimVerdict(index=i, verdict="SUPPORTED", reason="Fixed test response")
                    for i, _ in claims
                ]
            )

    job = repo.submit(video.id, AnalysisRequest(goal="二叉树前序遍历", mode="local"))
    run_job(repo, job.id, Flaky)
    assert repo.job(job.id).status == "QUEUED"
    generations_before_resume = Flaky.generated
    assert generations_before_resume > 0
    with repo.sessions.begin() as db:
        db.get(Job, job.id).available_at = now() - timedelta(seconds=1)
    run_job(repo, job.id, Flaky)
    assert repo.job(job.id).status == "COMPLETED"
    assert Flaky.planned == 1
    assert Flaky.generated == generations_before_resume
    assert Flaky.reviewed == 2
    with repo.sessions() as db:
        assert db.scalar(select(func.count()).select_from(Checkpoint)) >= 4


def test_duplicate_completed_delivery_does_no_work(repo, video):
    job = submit(repo, video)
    assert run_job(repo, job.id)
    assert not run_job(repo, job.id)
    assert repo.job(job.id).attempts == 1
