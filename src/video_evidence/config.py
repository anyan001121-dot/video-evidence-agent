from functools import lru_cache
from pathlib import Path

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    environment: str = "development"
    api_key: str = "local-development-key"
    database_url: str = "sqlite:///data/app.db"
    redis_url: str = "redis://localhost:6379/0"
    execution_mode: str = "local"  # local: explicit CLI worker; celery: durable outbox dispatcher
    provider: str = "extractive"  # extractive is an offline demonstration, never fake inference
    model_base_url: str = "https://api.openai.com/v1"
    model_api_key: str = ""
    model_name: str = ""
    asr_model: str = "whisper-1"
    embedding_model: str = ""
    model_timeout_seconds: int = Field(default=60, ge=1, le=300)
    data_dir: Path = Path("data")
    storage_backend: str = "local"
    s3_endpoint: str = "http://localhost:9000"
    s3_access_key: str = "minio-local"
    s3_secret_key: str = "minio-local-password"
    s3_bucket: str = "video-evidence"
    qdrant_url: str = "http://localhost:6333"
    dense_enabled: bool = False
    embedding_revision: str = "v1"
    pipeline_revision: str = "v1"
    workflow_revision: str = "v1"
    ocr_enabled: bool = False
    ocr_languages: str = "chi_sim+eng"
    max_upload_bytes: int = Field(default=1024**3, ge=1)
    max_video_seconds: int = Field(default=7200, ge=1, le=21600)
    max_frames: int = Field(default=240, ge=1, le=1000)
    task_timeout_seconds: int = Field(default=3600, ge=30)
    lease_seconds: int = Field(default=600, ge=10)
    max_attempts: int = Field(default=3, ge=1, le=10)
    max_model_calls: int = Field(default=256, ge=1)
    max_estimated_tokens: int = Field(default=120000, ge=1)
    retrieval_k: int = Field(default=8, ge=1, le=40)

    @model_validator(mode="after")
    def validate_modes(self):
        for value, options in [
            (self.execution_mode, {"local", "celery"}),
            (self.provider, {"extractive", "openai"}),
            (self.storage_backend, {"local", "s3"}),
        ]:
            if value not in options:
                raise ValueError(f"Unsupported mode: {value}")
        if self.environment == "production" and (
            len(self.api_key) < 32 or self.api_key == "local-development-key"
        ):
            raise ValueError("Production requires a random API_KEY of at least 32 characters")
        if self.provider == "openai" and not (self.model_api_key and self.model_name):
            raise ValueError("OpenAI-compatible mode requires MODEL_API_KEY and MODEL_NAME")
        if self.dense_enabled and not (self.embedding_model and self.model_api_key):
            raise ValueError("Dense retrieval requires EMBEDDING_MODEL and MODEL_API_KEY")
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
