import asyncio
import hashlib
import hmac
import json
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated

import anyio
from fastapi import Depends, FastAPI, File, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select, text

from .config import Settings, get_settings
from .db import Job, Video, make_sessions
from .repository import TERMINAL, Repository
from .schemas import AnalysisRequest, VideoImport
from .storage import Storage


def video_view(video):
    return {
        "id": video.id,
        "title": video.title,
        "status": video.status,
        "created_at": video.created_at.isoformat() + "Z",
    }


def job_view(job: Job):
    return {
        "id": job.id,
        "video_id": job.video_id,
        "goal": job.goal,
        "mode": job.mode,
        "status": job.status,
        "stage": job.stage,
        "progress": job.progress,
        "attempts": job.attempts,
        "result": job.result,
        "error": job.error,
        "usage": {
            "external_calls_reserved": job.model_calls,
            "estimated_tokens_reserved": job.estimated_tokens,
            "reported_tokens": job.reported_tokens,
        },
        "updated_at": job.updated_at.isoformat() + "Z",
    }


def create_app(settings: Settings | None = None):
    settings = settings or get_settings()
    sessions = make_sessions(settings)
    repo = Repository(sessions, settings)

    @asynccontextmanager
    async def lifespan(_):
        yield
        sessions.kw["bind"].dispose()

    app = FastAPI(title="Video Evidence Agent", version="0.1.0", lifespan=lifespan)
    app.state.repo = repo
    auth = HTTPBearer(auto_error=False)

    def authorize(credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(auth)]):
        if credentials is None or not hmac.compare_digest(
            credentials.credentials.encode(), settings.api_key.encode()
        ):
            raise HTTPException(401, "Invalid API key", headers={"WWW-Authenticate": "Bearer"})

    @app.exception_handler(KeyError)
    async def not_found(_, __):
        return JSONResponse({"detail": "Resource not found"}, status_code=404)

    @app.get("/health")
    def health():
        with sessions() as db:
            db.execute(text("SELECT 1"))
        return {
            "status": "ok",
            "provider": settings.provider,
            "execution_mode": settings.execution_mode,
        }

    dependencies = [Depends(authorize)]

    @app.post("/v1/videos/import", dependencies=dependencies)
    def import_video(data: VideoImport):
        return video_view(repo.import_video(data))

    @app.get("/v1/videos", dependencies=dependencies)
    def videos():
        with sessions() as db:
            return [
                video_view(v)
                for v in db.scalars(select(Video).order_by(Video.created_at.desc()).limit(100))
            ]

    @app.post("/v1/videos/upload", dependencies=dependencies)
    async def upload_video(file: Annotated[UploadFile, File()]):
        folder = settings.data_dir / "tmp"
        folder.mkdir(parents=True, exist_ok=True)
        fingerprint, size = hashlib.sha256(), 0
        with tempfile.TemporaryDirectory(dir=folder) as directory:
            path = Path(directory) / "upload.media"
            try:
                with path.open("wb") as stream:
                    while chunk := await file.read(1024 * 1024):
                        size += len(chunk)
                        if size > settings.max_upload_bytes:
                            raise HTTPException(413, "Video exceeds MAX_UPLOAD_BYTES")
                        fingerprint.update(chunk)
                        await anyio.to_thread.run_sync(stream.write, chunk)
                if size == 0:
                    raise HTTPException(400, "Empty upload")
                key = "videos/" + fingerprint.hexdigest()
                await anyio.to_thread.run_sync(Storage(settings).put, path, key)
                video = await anyio.to_thread.run_sync(
                    repo.register_upload,
                    file.filename or "Uploaded video",
                    fingerprint.hexdigest(),
                    key,
                )
                return video_view(video)
            finally:
                await file.close()

    @app.get("/v1/videos/{video_id}/evidence", dependencies=dependencies)
    def evidence(video_id: str):
        return repo.evidence(video_id)

    @app.post("/v1/videos/{video_id}/analyses", status_code=202, dependencies=dependencies)
    def analyze(video_id: str, data: AnalysisRequest):
        return job_view(repo.submit(video_id, data))

    @app.get("/v1/jobs/{job_id}", dependencies=dependencies)
    def get_job(job_id: str):
        return job_view(repo.job(job_id))

    @app.post("/v1/jobs/{job_id}/cancel", dependencies=dependencies)
    def cancel_job(job_id: str):
        repo.cancel(job_id)
        return job_view(repo.job(job_id))

    @app.post("/v1/jobs/{job_id}/retry", status_code=202, dependencies=dependencies)
    def retry_job(job_id: str):
        try:
            repo.retry(job_id)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        return job_view(repo.job(job_id))

    @app.get("/v1/jobs/{job_id}/events", dependencies=dependencies)
    async def events(job_id: str, request: Request):
        await anyio.to_thread.run_sync(repo.job, job_id)  # 404 before opening the stream

        async def stream():
            last = None
            while not await request.is_disconnected():
                job = await anyio.to_thread.run_sync(repo.job, job_id)
                snapshot = json.dumps(job_view(job), ensure_ascii=False)
                if snapshot != last:
                    yield "event: status\ndata: " + snapshot + "\n\n"
                    last = snapshot
                else:
                    yield ": heartbeat\n\n"
                if job.status in TERMINAL:
                    return
                await asyncio.sleep(1)

        return StreamingResponse(
            stream(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
            },
        )

    return app


app = create_app()
