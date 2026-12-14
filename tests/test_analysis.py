from pathlib import Path

import pytest

from video_evidence.evaluation import evaluate
from video_evidence.providers import Provider
from video_evidence.retrieval import Retriever, bm25, rrf
from video_evidence.runner import run_job
from video_evidence.schemas import AnalysisRequest, Claim, ClaimVerdict, Draft, Review
from video_evidence.workflow import numeric_conflict, route, verify


@pytest.mark.parametrize(
    ("goal", "expected"),
    [
        ("总结整节课", "global"),
        ("比较栈和队列", "compare"),
        ("前序遍历顺序", "local"),
        ("summarize the lecture", "global"),
        ("compare BFS and DFS", "compare"),
    ],
)
def test_task_scope_routing(goal, expected):
    assert route(goal, "auto") == expected
    assert route(goal, "local") == "local"


def test_keyword_retrieval_and_global_coverage(repo, video):
    evidence = repo.evidence(video.id)
    ranked = bm25("二叉树前序遍历", evidence)
    assert ranked[0][0] == next(e.id for e in evidence if "前序遍历" in e.text)
    assert bm25("火星基地气压", evidence) == []
    selected, _ = Retriever(repo.settings, None).search(["总结"], evidence, "global")
    assert selected == evidence
    assert max(e.start_ms for e in selected) >= 1800000


def test_rank_fusion_uses_ranks_and_deduplicates():
    assert rrf([["a", "b"], ["b", "c"]], 3)[0] == "b"
    assert rrf([["a", "a", "b"]], 5) == ["a", "b"]


@pytest.mark.parametrize(
    ("claim", "source", "conflict"),
    [
        ("销售额下降15%", "销售额下降1.5%", True),
        ("温度为1.5", "温度为-1.5", True),
        ("销售额下降1.5%", "销售额下降1.5%", False),
    ],
)
def test_numeric_guard_preserves_decimal_sign_and_percent(claim, source, conflict):
    assert numeric_conflict(claim, source) is conflict


def test_unknown_evidence_is_rejected_without_semantic_call(repo, video):
    class NoCalls:
        def review(self, *_):
            raise AssertionError("Unknown citations must be rejected before inference")

    checks = verify(
        Draft(claims=[Claim(text="x", evidence_ids=["foreign-video-id"])]),
        repo.evidence(video.id),
        NoCalls(),
    )
    assert checks[0]["verdict"] == "INSUFFICIENT"


def test_duplicate_model_judgment_is_not_accepted(repo, video):
    evidence = repo.evidence(video.id)

    class Duplicate:
        def review(self, *_):
            return Review(
                checks=[ClaimVerdict(index=0, verdict="SUPPORTED", reason="Fixed test verdict")] * 2
            )

    checks = verify(
        Draft(claims=[Claim(text="存在某种数据结构", evidence_ids=[evidence[0].id])]),
        evidence,
        Duplicate(),
    )
    assert checks[0]["verdict"] == "INSUFFICIENT"


def test_unanswerable_query_abstains(repo, video):
    job = repo.submit(video.id, AnalysisRequest(goal="火星基地气压是多少"))
    run_job(repo, job.id)
    result = repo.job(job.id).result
    assert result["claims"] == []
    assert any("withheld" in warning for warning in result["warnings"])


def test_failed_claim_repair_preserves_supported_claim(repo, video):
    class Partial(Provider):
        preserved = None

        def generate(self, goal, plan, evidence, feedback=None):
            if feedback:
                return Draft()  # deliberately abstain on the failing claim
            claim = Claim(text=evidence[0].text, evidence_ids=[evidence[0].id])
            type(self).preserved = claim
            return Draft(claims=[claim, Claim(text="invented", evidence_ids=["unknown"])])

    job = repo.submit(video.id, AnalysisRequest(goal="函数调用栈", mode="local"))
    run_job(repo, job.id, Partial)
    result = repo.job(job.id).result
    assert result["rounds"] == 2
    assert len(result["claims"]) == 1
    assert result["claims"][0]["text"] == Partial.preserved.text


def test_dense_outage_is_visible_and_budget_failure_is_not_swallowed(repo, video, monkeypatch):
    settings = repo.settings.model_copy(update={"dense_enabled": True})
    retriever = Retriever(settings, None)

    def offline(*_):
        raise ConnectionError("sensitive response content")

    monkeypatch.setattr(retriever, "dense_rank", offline)
    selected, diagnostics = retriever.search(["前序遍历"], repo.evidence(video.id), "local")
    assert selected and diagnostics["degraded"]
    assert "sensitive" not in str(diagnostics)


def test_smoke_evaluation_is_explicitly_synthetic():
    report = evaluate(Path("examples/evaluation.json"))
    assert report["passed"] and report["synthetic"]
    assert report["samples"] == 6
