import re
from collections import defaultdict
from typing import TypedDict

from langgraph.graph import END, START, StateGraph

from .repository import BudgetExceeded, digest
from .retrieval import Retriever
from .schemas import Draft


class State(TypedDict, total=False):
    plan: dict
    selected: list[str]
    retrieval: dict
    draft: dict
    checks: list[dict]
    round: int


def route(goal: str, requested: str) -> str:
    if requested != "auto":
        return requested
    if re.search(r"比较|对比|区别|异同|compare|versus|\bvs\b", goal, re.I):
        return "compare"
    if re.search(r"整[节门段个]|全[部文局]|所有|总结|大纲|summari|overview|outline", goal, re.I):
        return "global"
    return "local"


def batches(evidence):
    chapters = defaultdict(list)
    for item in evidence:
        chapters[item.start_ms // 300000].append(item)
    for chapter in sorted(chapters):
        batch, size = [], 0
        for item in chapters[chapter]:
            if batch and size + len(item.text) > 6000:
                yield batch
                batch, size = [], 0
            batch.append(item)
            size += len(item.text)
        if batch:
            yield batch


def normalize(text):
    return re.sub(r"\s+|[，。！？、；：]", "", text).lower()


def numeric_conflict(claim, evidence):
    numbers = r"(?<![0-9.])[+-]?\d+(?:\.\d+)?(?:%|万|亿|ms|gb|mb)?"
    return not set(re.findall(numbers, claim.lower())).issubset(
        set(re.findall(numbers, evidence.lower()))
    )


def verify(draft: Draft, evidence, provider):
    lookup = {e.id: e for e in evidence}
    checks, semantic = {}, []
    for i, claim in enumerate(draft.claims):
        if any(key not in lookup for key in claim.evidence_ids):
            checks[i] = {"index": i, "verdict": "INSUFFICIENT", "reason": "Unknown evidence ID"}
            continue
        cited = [lookup[key] for key in claim.evidence_ids]
        if any(normalize(claim.text) == normalize(e.text) for e in cited):
            checks[i] = {"index": i, "verdict": "SUPPORTED", "reason": "Exact source passage"}
        elif numeric_conflict(claim.text, " ".join(e.text for e in cited)):
            checks[i] = {
                "index": i,
                "verdict": "INSUFFICIENT",
                "reason": "Numeric detail absent from sources",
            }
        else:
            semantic.append((i, claim))
    for start in range(0, len(semantic), 8):
        group = semantic[start : start + 8]
        ids = {key for _, claim in group for key in claim.evidence_ids}
        review = provider.review(group, [lookup[key] for key in ids])
        for index, _ in group:
            matches = [check for check in review.checks if check.index == index]
            if len(matches) == 1:
                checks[index] = matches[0].model_dump()
            else:
                checks[index] = {
                    "index": index,
                    "verdict": "INSUFFICIENT",
                    "reason": "Missing or duplicate model verdict",
                }
    return [checks[i] for i in range(len(draft.claims))]


class AnalysisWorkflow:
    """LangGraph routes nodes; SQL node-output checkpoints own durable recovery."""

    def __init__(self, repo, job_id, token, provider):
        self.repo, self.job_id, self.token, self.provider = repo, job_id, token, provider
        self.job = repo.job(job_id)
        self.evidence = repo.evidence(self.job.video_id, self.job.media_revision)
        self.lookup = {e.id: e for e in self.evidence}
        self.retriever = Retriever(repo.settings, provider)

    def node(self, name, function, progress):
        def execute(state):
            self.repo.renew(self.job_id, self.token)
            saved = self.repo.checkpoint(self.job_id, name)
            if saved is not None:
                return saved
            output = function(state)
            self.repo.save_checkpoint(self.job_id, self.token, name, output, progress)
            return output

        return execute

    def plan(self, _):
        mode = route(self.job.goal, self.job.mode)
        plan = self.provider.plan(self.job.goal, mode)
        plan.mode = mode  # execution scope is controlled by the server, not model output
        return {"plan": plan.model_dump()}

    def retrieve(self, state):
        plan = state["plan"]
        queries = plan["tasks"] + [self.job.goal]
        if plan["mode"] == "compare":
            queries += [
                q.strip()
                for q in re.split(r"比较|对比|与|和| versus | vs ", self.job.goal)
                if len(q.strip()) > 1
            ]
        selected, diagnostics = self.retriever.search(queries, self.evidence, plan["mode"])
        return {"selected": [e.id for e in selected], "retrieval": diagnostics}

    def generate(self, state):
        selected = [self.lookup[key] for key in state["selected"]]
        claims, warnings = [], []
        if not selected:
            return {
                "draft": Draft(
                    warnings=["No relevant evidence found; answer withheld."]
                ).model_dump(),
                "round": 1,
            }
        for index, batch in enumerate(batches(selected)):
            key = f"generate-part:{index}"
            cached = self.repo.checkpoint(self.job_id, key)
            if cached is not None:
                output = Draft.model_validate(cached)
            else:
                output = self.provider.generate(self.job.goal, state["plan"], batch)
                self.repo.save_checkpoint(self.job_id, self.token, key, output.model_dump(), 0.6)
            allowed = {e.id for e in batch}
            if any(not set(c.evidence_ids).issubset(allowed) for c in output.claims):
                warnings.append(
                    "Generated claims contain unknown citations; review will reject them."
                )
            claims.extend(output.claims)
            warnings.extend(output.warnings)
            if len(claims) > 120:
                raise BudgetExceeded("More than 120 atomic claims; narrow the analysis scope")
        unique = {digest(c.model_dump()): c for c in claims}
        return {
            "draft": Draft(
                claims=list(unique.values()), warnings=list(dict.fromkeys(warnings))
            ).model_dump(),
            "round": 1,
        }

    def review(self, state):
        return {
            "checks": verify(Draft.model_validate(state["draft"]), self.evidence, self.provider)
        }

    def repair(self, state):
        draft = Draft.model_validate(state["draft"])
        good = [draft.claims[c["index"]] for c in state["checks"] if c["verdict"] == "SUPPORTED"]
        warnings = list(draft.warnings)
        for check in state["checks"]:
            if check["verdict"] == "SUPPORTED":
                continue
            claim = draft.claims[check["index"]]
            evidence, _ = self.retriever.search([self.job.goal, claim.text], self.evidence, "local")
            # Repair failing claims individually, retaining supported claims.
            if evidence:
                corrected = self.provider.generate(
                    self.job.goal,
                    state["plan"],
                    evidence,
                    {
                        "failed_claim": claim.text,
                        "reason": check["reason"],
                        "instruction": "Repair only this claim, or abstain. Preserve other claims.",
                    },
                )
                good.extend(corrected.claims)
                warnings.extend(corrected.warnings)
                if not corrected.claims:
                    warnings.append("Could not substantiate a failed claim; it was removed.")
            else:
                warnings.append("Removed unsupported claim: " + claim.text[:150])
        if len(good) > 120:
            raise BudgetExceeded("Repair exceeded the 120-claim limit")
        return {
            "draft": Draft(claims=good, warnings=list(dict.fromkeys(warnings))).model_dump(),
            "round": 2,
        }

    def run(self):
        graph = StateGraph(State)
        for name, function, progress in [
            ("plan", self.plan, 0.3),
            ("retrieve", self.retrieve, 0.45),
            ("generate", self.generate, 0.65),
            ("review", self.review, 0.8),
            ("repair", self.repair, 0.85),
            ("review_after_repair", self.review, 0.95),
        ]:
            graph.add_node(name, self.node(name, function, progress))
        graph.add_edge(START, "plan")
        graph.add_edge("plan", "retrieve")
        graph.add_edge("retrieve", "generate")
        graph.add_edge("generate", "review")
        graph.add_conditional_edges(
            "review",
            lambda s: "repair" if any(c["verdict"] != "SUPPORTED" for c in s["checks"]) else END,
        )
        graph.add_edge("repair", "review_after_repair")
        graph.add_edge("review_after_repair", END)
        state = graph.compile().invoke({})
        draft = Draft.model_validate(state["draft"])
        accepted, rejected = [], []
        for check in state["checks"]:
            claim = draft.claims[check["index"]]
            item = {
                "id": digest(claim.model_dump())[:20],
                **claim.model_dump(),
                "verification": check["verdict"],
                "reason": check["reason"],
            }
            (accepted if check["verdict"] == "SUPPORTED" else rejected).append(item)
        cited = {key for claim in accepted for key in claim["evidence_ids"]}
        warnings = draft.warnings + state["retrieval"].get("warnings", [])
        if rejected:
            warnings.append(
                "Some claims remain unverified and are excluded from accepted conclusions."
            )
        if not accepted:
            warnings.append("No supported answer is available for this goal.")
        return {
            "goal": self.job.goal,
            "plan": state["plan"],
            "provider": self.repo.settings.provider,
            "claims": accepted,
            "unverified_claims": rejected,
            "evidence": [e.model_dump() for e in self.evidence if e.id in cited],
            "warnings": list(dict.fromkeys(warnings)),
            "rounds": state["round"],
            "retrieval": state["retrieval"],
            "coverage": {
                "available_spans": len(self.evidence),
                "selected_spans": len(state["selected"]),
                "cited_spans": len(cited),
            },
        }
