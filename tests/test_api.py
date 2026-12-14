from pathlib import Path

from video_evidence.runner import run_job


def test_authentication_and_health(client, headers):
    assert client.get("/health").status_code == 200
    assert client.get("/v1/videos").status_code == 401
    assert client.get("/v1/videos", headers=headers).status_code == 200
    assert client.get("/v1/videos", headers={"Authorization": "Bearer wrong"}).status_code == 401


def test_import_and_analysis_contract(client, repo, course, headers):
    response = client.post("/v1/videos/import", headers=headers, json=course.model_dump())
    assert response.status_code == 200
    video_id = response.json()["id"]
    assert (
        client.post("/v1/videos/import", headers=headers, json=course.model_dump()).json()["id"]
        == video_id
    )
    evidence = client.get(f"/v1/videos/{video_id}/evidence", headers=headers).json()
    assert len(evidence) == 6
    job = client.post(
        f"/v1/videos/{video_id}/analyses", headers=headers, json={"goal": "总结整节课的重点"}
    )
    assert job.status_code == 202
    job_id = job.json()["id"]
    run_job(repo, job_id)
    result = client.get(f"/v1/jobs/{job_id}", headers=headers).json()
    assert result["status"] == "COMPLETED_WITH_WARNINGS"
    assert result["result"]["coverage"]["cited_spans"] == 6
    assert "lease_token" not in result
    assert "local-development-key" not in str(result)
    stream = client.get(f"/v1/jobs/{job_id}/events", headers=headers)
    assert stream.headers["content-type"].startswith("text/event-stream")
    assert "event: status" in stream.text and "COMPLETED_WITH_WARNINGS" in stream.text


def test_validation_missing_and_cancellation(client, video, headers):
    assert client.get("/v1/jobs/unknown", headers=headers).status_code == 404
    assert client.get("/v1/jobs/unknown/events", headers=headers).status_code == 404
    assert (
        client.post(
            f"/v1/videos/{video.id}/analyses", headers=headers, json={"goal": "   "}
        ).status_code
        == 422
    )
    response = client.post(
        f"/v1/videos/{video.id}/analyses", headers=headers, json={"goal": "前序遍历"}
    )
    job_id = response.json()["id"]
    assert client.post(f"/v1/jobs/{job_id}/cancel", headers=headers).json()["status"] == "CANCELLED"
    assert client.post(f"/v1/jobs/{job_id}/retry", headers=headers).status_code == 202
    assert client.post(f"/v1/jobs/{job_id}/retry", headers=headers).status_code == 409


def test_upload_stream_limit_and_dedup(client, settings, headers):
    settings.max_upload_bytes = 16
    assert (
        client.post(
            "/v1/videos/upload", headers=headers, files={"file": ("x.mp4", b"x" * 17)}
        ).status_code
        == 413
    )
    assert (
        client.post(
            "/v1/videos/upload", headers=headers, files={"file": ("x.mp4", b"")}
        ).status_code
        == 400
    )
    first = client.post("/v1/videos/upload", headers=headers, files={"file": ("x.mp4", b"abc")})
    second = client.post("/v1/videos/upload", headers=headers, files={"file": ("y.mp4", b"abc")})
    assert first.status_code == 200
    assert first.json()["id"] == second.json()["id"]
    assert not list((Path(settings.data_dir) / "tmp").iterdir())


def test_invalid_evidence_interval(client, headers):
    response = client.post(
        "/v1/videos/import",
        headers=headers,
        json={
            "title": "bad",
            "spans": [{"start_ms": 5, "end_ms": 2, "source": "ASR", "text": "x"}],
        },
    )
    assert response.status_code == 422
