import math
import re
from collections import Counter, defaultdict
from contextlib import closing
from uuid import NAMESPACE_URL, uuid5

from .repository import BudgetExceeded, LeaseLost, digest
from .schemas import Evidence


def tokenize(text: str) -> list[str]:
    """English words/symbols and Chinese bigrams; deterministic, no network tokenizer."""
    words = re.findall(r"[a-z0-9_+#.]+|[\u4e00-\u9fff]+", text.lower())
    tokens = []
    for word in words:
        if re.fullmatch(r"[\u4e00-\u9fff]+", word) and len(word) > 1:
            tokens.extend(word[i : i + 2] for i in range(len(word) - 1))
        else:
            tokens.append(word)
    return tokens


def bm25(query: str, evidence: list[Evidence]) -> list[tuple[str, float]]:
    corpus = [Counter(tokenize(e.text)) for e in evidence]
    if not corpus:
        return []
    lengths = [sum(doc.values()) for doc in corpus]
    average = sum(lengths) / len(corpus) or 1
    frequencies = Counter(token for doc in corpus for token in doc)
    scored = []
    for e, doc, length in zip(evidence, corpus, lengths, strict=True):
        score = 0.0
        for token in set(tokenize(query)):
            tf = doc[token]
            df = frequencies[token]
            idf = math.log(1 + (len(corpus) - df + 0.5) / (df + 0.5))
            score += idf * tf * 2.2 / (tf + 1.2 * (0.25 + 0.75 * length / average))
        if score > 0:
            scored.append((e.id, score))
    return sorted(scored, key=lambda x: (-x[1], x[0]))


def rrf(rankings: list[list[str]], k: int) -> list[str]:
    scores = defaultdict(float)
    for ranking in rankings:
        for rank, evidence_id in enumerate(dict.fromkeys(ranking), start=1):
            scores[evidence_id] += 1 / (60 + rank)
    return sorted(scores, key=lambda key: (-scores[key], key))[:k]


class Retriever:
    def __init__(self, settings, provider):
        self.settings, self.provider = settings, provider

    def dense_rank(self, query, evidence):
        from qdrant_client import QdrantClient, models

        s = self.settings
        # Embed raw evidence, not just lossy summaries. Namespace by model, revision and dimension.
        # Initial version re-upserts on each query; persistent vector-build optimization is roadmap.
        if len(evidence) > 256:
            raise ValueError("Dense demo index currently accepts at most 256 spans per video")
        vectors = self.provider.embed([query] + [e.text for e in evidence])
        collection = (
            "evidence_"
            + digest([s.model_base_url, s.embedding_model, s.embedding_revision, len(vectors[0])])[
                :20
            ]
        )
        with closing(QdrantClient(url=s.qdrant_url, timeout=10)) as client:
            if not client.collection_exists(collection):
                client.create_collection(
                    collection,
                    vectors_config=models.VectorParams(
                        size=len(vectors[0]), distance=models.Distance.COSINE
                    ),
                )
            client.upsert(
                collection,
                wait=True,
                points=[
                    models.PointStruct(
                        id=str(uuid5(NAMESPACE_URL, e.id)),
                        vector=v,
                        payload={"evidence_id": e.id, "scope": digest([e.id for e in evidence])},
                    )
                    for e, v in zip(evidence, vectors[1:], strict=True)
                ],
            )
            hits = client.query_points(
                collection,
                query=vectors[0],
                limit=self.settings.retrieval_k,
                score_threshold=0.3,
                query_filter=models.Filter(
                    must=[
                        models.FieldCondition(
                            key="scope",
                            match=models.MatchValue(value=digest([e.id for e in evidence])),
                        )
                    ]
                ),
            ).points
        return [hit.payload["evidence_id"] for hit in hits]

    def search(self, queries, evidence, mode):
        if mode == "global":
            return evidence, {"strategy": "all-chapters", "degraded": False}
        rankings, warnings = [], []
        for query in queries:
            rankings.append([key for key, _ in bm25(query, evidence)])
            if self.settings.dense_enabled and evidence:
                try:
                    rankings.append(self.dense_rank(query, evidence))
                except (BudgetExceeded, LeaseLost):
                    raise
                except Exception as exc:
                    warnings.append(
                        "Dense search unavailable; lexical fallback: " + type(exc).__name__
                    )
        ids = rrf(rankings, self.settings.retrieval_k)
        lookup = {e.id: e for e in evidence}
        return [lookup[key] for key in ids], {
            "strategy": "bm25+rrf" if self.settings.dense_enabled else "bm25",
            "degraded": bool(warnings),
            "warnings": warnings,
        }
