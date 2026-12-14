import argparse
import json
import time
from pathlib import Path

from alembic.config import Config

from alembic import command

from .config import get_settings
from .db import make_sessions
from .repository import Repository
from .runner import run_job
from .schemas import AnalysisRequest, VideoImport


def init_db():
    config = Config("alembic.ini")
    command.upgrade(config, "head")


def main():
    parser = argparse.ArgumentParser(description="Video Evidence Agent developer commands")
    parser.add_argument("command", choices=["init-db", "worker", "demo", "evaluate"])
    parser.add_argument("--once", action="store_true", help="Process at most one outbox batch")
    parser.add_argument("--file")
    args = parser.parse_args()
    if args.command == "init-db":
        init_db()
        return
    settings = get_settings()
    repo = Repository(make_sessions(settings), settings)
    try:
        if args.command == "demo":
            init_db()
            video = repo.import_video(
                VideoImport.model_validate_json(
                    Path(args.file or "examples/course.json").read_text()
                )
            )
            job = repo.submit(video.id, AnalysisRequest(goal="总结整节课的重点"))
            run_job(repo, job.id)
            result = repo.job(job.id)
            print(
                json.dumps(
                    {
                        "video_id": video.id,
                        "job_id": job.id,
                        "status": result.status,
                        "result": result.result,
                        "error": result.error,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            if result.result is None:
                raise SystemExit(1)
        elif args.command == "evaluate":
            from .evaluation import evaluate

            report = evaluate(Path(args.file or "examples/evaluation.json"))
            print(json.dumps(report, ensure_ascii=False, indent=2))
            if not report["passed"]:
                raise SystemExit(1)
        else:
            while True:
                for job_id in repo.due():
                    run_job(repo, job_id)
                if args.once:
                    return
                time.sleep(2)
    finally:
        repo.sessions.kw["bind"].dispose()


if __name__ == "__main__":
    main()
