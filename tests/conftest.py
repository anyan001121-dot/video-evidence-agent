import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from video_evidence.api import create_app
from video_evidence.config import Settings
from video_evidence.db import Base, make_sessions
from video_evidence.repository import Repository
from video_evidence.schemas import VideoImport


@pytest.fixture
def settings(tmp_path):
    return Settings(
        _env_file=None,
        data_dir=tmp_path,
        database_url=f"sqlite:///{tmp_path}/test.db",
        api_key="test-key",
        provider="extractive",
        dense_enabled=False,
        execution_mode="local",
        storage_backend="local",
    )


@pytest.fixture
def repo(settings):
    sessions = make_sessions(settings)
    Base.metadata.create_all(sessions.kw["bind"])
    yield Repository(sessions, settings)
    sessions.kw["bind"].dispose()


@pytest.fixture
def course():
    return VideoImport.model_validate(json.loads(Path("examples/course.json").read_text()))


@pytest.fixture
def video(repo, course):
    return repo.import_video(course)


@pytest.fixture
def client(repo, settings):
    with TestClient(create_app(settings)) as client:
        yield client


@pytest.fixture
def headers():
    return {"Authorization": "Bearer test-key"}
