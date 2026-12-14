import httpx
import pytest

from video_evidence.providers import Provider, ProviderError
from video_evidence.repository import Retryable
from video_evidence.schemas import AnalysisRequest, Plan


def prepared_provider(repo, video, monkeypatch, response):
    job = repo.submit(video.id, AnalysisRequest(goal="前序遍历"))
    token = repo.claim(job.id)
    provider = Provider(repo.settings, repo, job.id, token)
    original = httpx.Client
    transport = httpx.MockTransport(lambda request: response)
    monkeypatch.setattr(httpx, "Client", lambda **kw: original(transport=transport, **kw))
    return provider


def test_chat_schema_and_usage_accounting(repo, video, monkeypatch):
    provider = prepared_provider(
        repo,
        video,
        monkeypatch,
        httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": '{"mode":"local","tasks":["查找前序遍历"]}'}}],
                "usage": {"total_tokens": 30},
            },
        ),
    )
    result = provider.chat("plan", {"goal": "前序遍历"}, Plan)
    assert result.tasks == ["查找前序遍历"]
    job = repo.job(provider.job_id)
    assert job.reported_tokens == 30
    assert job.model_calls == 1
    assert job.estimated_tokens > 0


@pytest.mark.parametrize(
    ("status", "error"),
    [(429, Retryable), (503, Retryable), (401, ProviderError), (400, ProviderError)],
)
def test_status_classification_does_not_leak_response(repo, video, monkeypatch, status, error):
    provider = prepared_provider(
        repo, video, monkeypatch, httpx.Response(status, text="private-key-and-user-text")
    )
    with pytest.raises(error) as failure:
        provider.request("/chat/completions", payload={})
    assert "private-key" not in str(failure.value)


def test_invalid_model_output_is_permanent_failure(repo, video, monkeypatch):
    provider = prepared_provider(
        repo,
        video,
        monkeypatch,
        httpx.Response(200, json={"choices": [{"message": {"content": '{"wrong":"schema"}'}}]}),
    )
    with pytest.raises(ProviderError):
        provider.chat("plan", {}, Plan)
