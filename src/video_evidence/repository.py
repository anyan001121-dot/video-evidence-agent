import hashlib
import json
from datetime import timedelta
from uuid import uuid4

from sqlalchemy import and_, delete, or_, select, update
from sqlalchemy.exc import IntegrityError

from .config import Settings
from .db import Checkpoint, EvidenceRow, Job, Outbox, Video, now
from .schemas import AnalysisRequest, Evidence, VideoImport

TERMINAL = {"COMPLETED", "COMPLETED_WITH_WARNINGS", "FAILED", "CANCELLED"}


def digest(value) -> str:
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=False, sort_keys=True).encode()
    ).hexdigest()


class LeaseLost(RuntimeError):
    pass


class BudgetExceeded(RuntimeError):
    pass


class Retryable(RuntimeError):
    pass


class MediaBusy(Retryable):
    pass


class Repository:
    def __init__(self, sessions, settings: Settings):
        self.sessions, self.settings = sessions, settings

    @property
    def media_revision(self):
        s = self.settings
        return digest(
            [s.pipeline_revision, s.model_base_url, s.asr_model, s.ocr_enabled, s.ocr_languages]
        )

    def video(self, video_id: str) -> Video:
        with self.sessions() as db:
            video = db.get(Video, video_id)
            if video is None:
                raise KeyError("Video not found")
            return video

    def import_video(self, data: VideoImport) -> Video:
        fingerprint = digest(data.model_dump())
        with self.sessions() as db:
            old = db.scalar(select(Video).where(Video.content_hash == fingerprint))
            if old:
                return old
            video = Video(
                id=str(uuid4()),
                title=data.title,
                source=data.source,
                content_hash=fingerprint,
                status="READY",
                prepared_revision="imported-v1",
            )
            db.add(video)
            try:
                db.flush()
                for i, span in enumerate(data.spans):
                    self._add_span(db, video.id, "imported-v1", str(i), span)
                db.commit()
            except IntegrityError:
                db.rollback()
                return db.scalar(select(Video).where(Video.content_hash == fingerprint))
            return video

    def register_upload(self, title: str, fingerprint: str, key: str) -> Video:
        with self.sessions() as db:
            old = db.scalar(select(Video).where(Video.content_hash == fingerprint))
            if old:
                return old
            video = Video(
                id=str(uuid4()),
                title=title[:200],
                source="upload://local",
                content_hash=fingerprint,
                storage_key=key,
                status="UPLOADED",
                prepared_revision="",
            )
            db.add(video)
            try:
                db.commit()
            except IntegrityError:
                db.rollback()
                return db.scalar(select(Video).where(Video.content_hash == fingerprint))
            return video

    def evidence(self, video_id: str, revision: str | None = None) -> list[Evidence]:
        revision = revision or self.video(video_id).prepared_revision
        with self.sessions() as db:
            rows = db.scalars(
                select(EvidenceRow)
                .where(EvidenceRow.video_id == video_id, EvidenceRow.revision == revision)
                .order_by(EvidenceRow.start_ms, EvidenceRow.id)
            ).all()
            return [
                Evidence(
                    id=r.id,
                    video_id=r.video_id,
                    start_ms=r.start_ms,
                    end_ms=r.end_ms,
                    source=r.source,
                    text=r.text,
                )
                for r in rows
            ]

    @staticmethod
    def _add_span(db, video_id, revision, key, span):
        evidence_id = digest([video_id, revision, key])
        if db.get(EvidenceRow, evidence_id) is None:
            db.add(
                EvidenceRow(
                    id=evidence_id,
                    video_id=video_id,
                    revision=revision,
                    span_key=key,
                    **span.model_dump(),
                )
            )

    def execution_revision(self, media_revision):
        s = self.settings
        revision = digest(
            [
                s.workflow_revision,
                s.provider,
                s.model_base_url,
                s.model_name,
                s.embedding_model,
                s.embedding_revision,
                s.retrieval_k,
                s.dense_enabled,
            ]
        )
        return digest([revision, media_revision])

    def submit(self, video_id: str, data: AnalysisRequest) -> Job:
        video = self.video(video_id)
        s = self.settings
        media_revision = self.media_revision if video.storage_key else "imported-v1"
        revision = self.execution_revision(media_revision)
        goal_hash = digest([data.goal, data.mode])
        with self.sessions() as db:
            old = db.scalar(
                select(Job).where(
                    Job.video_id == video_id, Job.goal_hash == goal_hash, Job.revision == revision
                )
            )
            if old:
                return old
            job = Job(
                id=str(uuid4()),
                video_id=video_id,
                goal=data.goal,
                goal_hash=goal_hash,
                mode=data.mode,
                revision=revision,
                media_revision=media_revision,
                deadline=now() + timedelta(seconds=s.task_timeout_seconds),
            )
            db.add(job)
            try:
                db.flush()
                db.add(Outbox(job_id=job.id))  # same transaction as the accepted business task
                db.commit()
            except IntegrityError:
                db.rollback()
                return db.scalar(
                    select(Job).where(
                        Job.video_id == video_id,
                        Job.goal_hash == goal_hash,
                        Job.revision == revision,
                    )
                )
            return job

    def job(self, job_id: str) -> Job:
        with self.sessions() as db:
            job = db.get(Job, job_id)
            if job is None:
                raise KeyError("Job not found")
            return job

    def claim(self, job_id: str) -> str | None:
        token = str(uuid4())
        t = now()
        with self.sessions.begin() as db:
            changed = db.execute(
                update(Job)
                .where(
                    Job.id == job_id,
                    Job.deadline > t,
                    Job.attempts < self.settings.max_attempts,
                    or_(
                        and_(Job.status == "QUEUED", Job.available_at <= t),
                        and_(Job.status == "RUNNING", Job.lease_until < t),
                    ),
                )
                .values(
                    status="RUNNING",
                    lease_token=token,
                    lease_until=t + timedelta(seconds=self.settings.lease_seconds),
                    attempts=Job.attempts + 1,
                    updated_at=t,
                    error=None,
                )
            ).rowcount
            return token if changed else None

    @staticmethod
    def _owned(db, job_id, token):
        # A conditional update also holds the row lock until the transaction commits.
        changed = db.execute(
            update(Job)
            .where(
                Job.id == job_id,
                Job.lease_token == token,
                Job.status == "RUNNING",
                Job.lease_until > now(),
                Job.deadline > now(),
            )
            .values(updated_at=now())
        ).rowcount
        if not changed:
            raise LeaseLost("Task expired, cancelled or taken over by another worker")

    def renew(self, job_id, token):
        until = now() + timedelta(seconds=self.settings.lease_seconds)
        with self.sessions.begin() as db:
            self._owned(db, job_id, token)
            db.execute(update(Job).where(Job.id == job_id).values(lease_until=until))
            db.execute(update(Video).where(Video.lease_token == token).values(lease_until=until))

    def checkpoint(self, job_id, node):
        with self.sessions() as db:
            row = db.scalar(
                select(Checkpoint).where(Checkpoint.job_id == job_id, Checkpoint.node == node)
            )
            return row.payload if row else None

    def save_checkpoint(self, job_id, token, node, payload, progress):
        with self.sessions.begin() as db:
            self._owned(db, job_id, token)
            db.add(Checkpoint(id=str(uuid4()), job_id=job_id, node=node, payload=payload))
            db.execute(update(Job).where(Job.id == job_id).values(stage=node, progress=progress))

    def reserve_call(self, job_id, token, estimated_tokens):
        with self.sessions.begin() as db:
            self._owned(db, job_id, token)
            changed = db.execute(
                update(Job)
                .where(
                    Job.id == job_id,
                    Job.model_calls < self.settings.max_model_calls,
                    Job.estimated_tokens + estimated_tokens <= self.settings.max_estimated_tokens,
                )
                .values(
                    model_calls=Job.model_calls + 1,
                    estimated_tokens=Job.estimated_tokens + estimated_tokens,
                )
            ).rowcount
            if not changed:
                raise BudgetExceeded("Model-call or estimated-token budget exhausted")

    def record_usage(self, job_id, token, tokens):
        with self.sessions.begin() as db:
            self._owned(db, job_id, token)
            db.execute(
                update(Job)
                .where(Job.id == job_id)
                .values(reported_tokens=Job.reported_tokens + max(0, tokens))
            )

    def finish(self, job_id, token, result):
        with self.sessions.begin() as db:
            self._owned(db, job_id, token)
            status = "COMPLETED_WITH_WARNINGS" if result.get("warnings") else "COMPLETED"
            db.execute(
                update(Job)
                .where(Job.id == job_id)
                .values(
                    status=status,
                    stage="done",
                    progress=1,
                    result=result,
                    lease_token=None,
                    lease_until=None,
                )
            )
            db.execute(delete(Outbox).where(Outbox.job_id == job_id))

    def fail(self, job_id, token, message, retryable=False):
        with self.sessions.begin() as db:
            row = db.get(Job, job_id)
            if row is None or row.lease_token != token or row.status != "RUNNING":
                return
            retry = retryable and row.attempts < self.settings.max_attempts and row.deadline > now()
            delay = min(60, 2**row.attempts)
            available_at = now() + timedelta(seconds=delay)
            changed = db.execute(
                update(Job)
                .where(
                    Job.id == job_id,
                    Job.lease_token == token,
                    Job.status == "RUNNING",
                    Job.lease_until > now(),
                )
                .values(
                    status="QUEUED" if retry else "FAILED",
                    error=message[:2000],
                    updated_at=now(),
                    available_at=available_at,
                    lease_token=None,
                    lease_until=None,
                )
            ).rowcount
            if not changed:
                return
            if retry:
                db.get(Outbox, job_id).next_send = available_at
            else:
                db.execute(delete(Outbox).where(Outbox.job_id == job_id))

    def cancel(self, job_id):
        with self.sessions.begin() as db:
            job = db.get(Job, job_id)
            if job is None:
                raise KeyError("Job not found")
            changed = db.execute(
                update(Job)
                .where(Job.id == job_id, Job.status.not_in(TERMINAL))
                .values(
                    status="CANCELLED",
                    stage="cancelled",
                    lease_token=None,
                    lease_until=None,
                    updated_at=now(),
                )
            ).rowcount
            if changed:
                db.execute(delete(Outbox).where(Outbox.job_id == job_id))

    def retry(self, job_id):
        with self.sessions.begin() as db:
            job = db.get(Job, job_id)
            if job is None:
                raise KeyError("Job not found")
            changed = db.execute(
                update(Job)
                .where(Job.id == job_id, Job.status.in_(["FAILED", "CANCELLED"]))
                .values(
                    status="QUEUED",
                    stage="queued",
                    error=None,
                    attempts=0,
                    updated_at=now(),
                    available_at=now(),
                    deadline=now() + timedelta(seconds=self.settings.task_timeout_seconds),
                )
            ).rowcount
            if not changed:
                raise ValueError("Only failed or cancelled jobs can be retried")
            db.add(Outbox(job_id=job_id))

    def sweep(self):
        with self.sessions.begin() as db:
            expired = db.scalars(
                select(Job).where(
                    Job.status.in_(["QUEUED", "RUNNING"]),
                    or_(
                        Job.deadline <= now(),
                        and_(
                            Job.attempts >= self.settings.max_attempts,
                            or_(Job.status == "QUEUED", Job.lease_until <= now()),
                        ),
                    ),
                )
            ).all()
            for job in expired:
                job.status, job.error = "FAILED", "Task deadline or retry limit exhausted"
                job.lease_token = job.lease_until = None
                job.updated_at = now()
                db.execute(delete(Outbox).where(Outbox.job_id == job.id))

    def due(self) -> list[str]:
        self.sweep()
        with self.sessions() as db:
            return list(
                db.scalars(
                    select(Outbox.job_id)
                    .join(Job)
                    .where(
                        Outbox.next_send <= now(),
                        Job.available_at <= now(),
                        or_(
                            Job.status == "QUEUED",
                            and_(Job.status == "RUNNING", Job.lease_until <= now()),
                        ),
                    )
                    .limit(20)
                )
            )

    def reserve_delivery(self, job_id):
        with self.sessions.begin() as db:
            return bool(
                db.execute(
                    update(Outbox)
                    .where(Outbox.job_id == job_id, Outbox.next_send <= now())
                    .values(next_send=now() + timedelta(seconds=30))
                ).rowcount
            )

    def claim_video(self, video_id, revision, job_id, token):
        with self.sessions.begin() as db:
            self._owned(db, job_id, token)
            video = db.get(Video, video_id)
            if video.status == "READY" and video.prepared_revision == revision:
                return False
            changed = db.execute(
                update(Video)
                .where(
                    Video.id == video_id,
                    or_(
                        Video.lease_token.is_(None),
                        Video.lease_until < now(),
                        Video.lease_token == token,
                    ),
                )
                .values(
                    lease_token=token,
                    status="PREPARING",
                    lease_until=now() + timedelta(seconds=self.settings.lease_seconds),
                )
            ).rowcount
            if not changed:
                raise MediaBusy("Video preparation is currently owned by another task")
            return True

    def media_part(self, video_id, revision, key, job_id):
        with self.sessions() as db:
            evidence = db.get(EvidenceRow, digest([video_id, revision, key]))
            if evidence:
                return {"text": evidence.text}
            checkpoint = db.scalar(
                select(Checkpoint).where(
                    Checkpoint.job_id == job_id, Checkpoint.node == "media:" + key
                )
            )
            return checkpoint.payload if checkpoint else None

    def defer(self, job_id, token):
        with self.sessions.begin() as db:
            self._owned(db, job_id, token)
            available_at = now() + timedelta(seconds=15)
            db.execute(
                update(Job)
                .where(Job.id == job_id)
                .values(
                    status="QUEUED",
                    attempts=Job.attempts - 1,
                    available_at=available_at,
                    lease_token=None,
                    lease_until=None,
                    error="Waiting for shared video preparation",
                )
            )
            db.get(Outbox, job_id).next_send = available_at

    def save_media_part(self, video_id, revision, key, span, job_id, token):
        with self.sessions.begin() as db:
            self._owned(db, job_id, token)
            if not db.execute(
                update(Video)
                .where(Video.id == video_id, Video.lease_token == token, Video.lease_until > now())
                .values(status="PREPARING")
            ).rowcount:
                raise LeaseLost("Video preparation lease lost")
            if span.text.strip():
                self._add_span(db, video_id, revision, key, span)
            db.add(
                Checkpoint(
                    id=str(uuid4()),
                    job_id=job_id,
                    node="media:" + key,
                    payload={"text": span.text},
                )
            )

    def release_video(self, video_id, token, revision=None):
        with self.sessions.begin() as db:
            values = {"lease_token": None, "lease_until": None}
            if revision:
                values.update(status="READY", prepared_revision=revision)
            db.execute(
                update(Video)
                .where(Video.id == video_id, Video.lease_token == token)
                .values(**values)
            )
