from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class SpanInput(StrictModel):
    start_ms: int = Field(ge=0)
    end_ms: int = Field(gt=0)
    source: Literal["ASR", "OCR"]
    text: str = Field(min_length=1, max_length=10000)

    @model_validator(mode="after")
    def validate_interval(self):
        if self.end_ms <= self.start_ms:
            raise ValueError("end_ms must be greater than start_ms")
        return self


class VideoImport(StrictModel):
    title: str = Field(min_length=1, max_length=200)
    source: str = Field(default="manual://import", max_length=2000)
    spans: list[SpanInput] = Field(min_length=1, max_length=2000)


class Evidence(SpanInput):
    id: str
    video_id: str


class AnalysisRequest(StrictModel):
    goal: str = Field(min_length=1, max_length=2000)
    mode: Literal["auto", "local", "global", "compare"] = "auto"


class Plan(StrictModel):
    mode: Literal["local", "global", "compare"]
    tasks: list[str] = Field(min_length=1, max_length=5)


class Claim(StrictModel):
    text: str = Field(min_length=1, max_length=3000)
    evidence_ids: list[str] = Field(min_length=1, max_length=20)


class Draft(StrictModel):
    claims: list[Claim] = Field(default_factory=list, max_length=120)
    warnings: list[str] = Field(default_factory=list, max_length=20)


class ClaimVerdict(StrictModel):
    index: int = Field(ge=0)
    verdict: Literal["SUPPORTED", "CONTRADICTED", "INSUFFICIENT"]
    reason: str = Field(min_length=1, max_length=2000)


class Review(StrictModel):
    checks: list[ClaimVerdict] = Field(max_length=120)
