import json
from pathlib import Path

from .retrieval import bm25, rrf
from .schemas import Evidence, VideoImport
from .workflow import route


def evaluate(path: Path):
    data = json.loads(path.read_text())
    samples = data["samples"]
    if not samples:
        raise ValueError("An evaluation set must contain samples")
    video = VideoImport.model_validate(data["video"])
    evidence = [
        Evidence(id=str(i), video_id="fixture", **s.model_dump()) for i, s in enumerate(video.spans)
    ]
    rows = []
    for sample in samples:
        mode = route(sample["goal"], sample.get("mode", "auto"))
        selected = (
            [e.id for e in evidence]
            if mode == "global"
            else rrf([[key for key, _ in bm25(sample["goal"], evidence)]], data.get("k", 3))
        )
        relevant = set(map(str, sample["relevant_span_indices"]))
        recall = len(relevant.intersection(selected)) / len(relevant) if relevant else None
        passed = recall == 1 if relevant else not selected
        passed = passed and mode == sample["expected_mode"]
        rows.append(
            {
                "goal": sample["goal"],
                "mode": mode,
                "selected": selected,
                "recall": recall,
                "passed": passed,
            }
        )
    recalls = [row["recall"] for row in rows if row["recall"] is not None]
    return {
        "dataset": data["name"],
        "synthetic": data.get("synthetic", True),
        "scope": "retrieval-and-routing-only; no answer-quality or real-video claim",
        "samples": len(rows),
        "mean_recall": sum(recalls) / len(recalls) if recalls else None,
        "passed": all(row["passed"] for row in rows),
        "details": rows,
    }
