import logging
from contextlib import contextmanager
from threading import Event, Thread

from .media import prepare_video
from .providers import Provider, ProviderError
from .repository import BudgetExceeded, LeaseLost, MediaBusy, Retryable
from .workflow import AnalysisWorkflow

logger = logging.getLogger(__name__)


@contextmanager
def heartbeat(repo, job_id, token):
    stopped = Event()

    def pulse():
        while not stopped.wait(max(1, repo.settings.lease_seconds / 3)):
            try:
                repo.renew(job_id, token)
            except Exception:
                return  # subsequent node writes must still pass the transactional ownership gate

    thread = Thread(target=pulse, daemon=True)
    thread.start()
    try:
        yield
    finally:
        stopped.set()
        thread.join(timeout=3)


def run_job(repo, job_id, provider_factory=Provider):
    repo.sweep()
    token = repo.claim(job_id)
    if not token:
        return False
    try:
        with heartbeat(repo, job_id, token):
            job = repo.job(job_id)
            video = repo.video(job.video_id)
            media_revision = repo.media_revision if video.storage_key else "imported-v1"
            if job.revision != repo.execution_revision(media_revision):
                raise ProviderError("Worker configuration differs from the submitted task revision")
            provider = provider_factory(repo.settings, repo, job_id, token)
            prepare_video(repo, job_id, token, provider)
            result = AnalysisWorkflow(repo, job_id, token, provider).run()
            repo.finish(job_id, token, result)
    except LeaseLost:
        logger.info("job_lease_lost job=%s", job_id)
    except MediaBusy:
        try:
            repo.defer(job_id, token)
        except LeaseLost:
            pass
    except Retryable as exc:
        repo.fail(job_id, token, str(exc), retryable=True)
    except (ProviderError, BudgetExceeded) as exc:
        repo.fail(job_id, token, str(exc))
    except Exception as exc:
        # Exception messages from dependencies can contain URLs/credentials. Persist only the class.
        logger.warning("job_failed job=%s kind=%s", job_id, type(exc).__name__)
        repo.fail(job_id, token, "Task failed: " + type(exc).__name__)
    return True
