import logging

from celery import Celery

from .config import get_settings
from .db import make_sessions
from .repository import Repository
from .runner import run_job

settings = get_settings()
celery_app = Celery("video_evidence", broker=settings.redis_url)
celery_app.conf.update(
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    worker_prefetch_multiplier=1,
    task_ignore_result=True,
    broker_transport_options={"visibility_timeout": settings.task_timeout_seconds + 600},
    task_time_limit=settings.task_timeout_seconds + 30,
    beat_schedule={
        "dispatch-durable-outbox": {
            "task": "video_evidence.dispatch",
            "schedule": 10.0,
        }
    },
)


def repository():
    return Repository(make_sessions(settings), settings)


@celery_app.task(name="video_evidence.analyze")
def analyze(job_id):
    repo = repository()
    try:
        return run_job(repo, job_id)
    finally:
        repo.sessions.kw["bind"].dispose()


@celery_app.task(name="video_evidence.dispatch")
def dispatch():
    repo = repository()
    try:
        for job_id in repo.due():
            if repo.reserve_delivery(job_id):
                try:
                    analyze.delay(job_id)
                except Exception as exc:
                    logging.getLogger(__name__).warning(
                        "dispatch_failed kind=%s", type(exc).__name__
                    )
                    # Durable row remains; the next scan can redeliver after expiry.
    finally:
        repo.sessions.kw["bind"].dispose()
