"""The application imports, starts and answers its health check."""


def test_health_check(client):
    response = client.get("/api/health")
    assert response.status_code == 200
    assert response.json()["status"] == "healthy"


def test_api_docs_are_not_served_outside_debug(client):
    from app.core.config import settings

    response = client.get("/openapi.json")
    assert response.status_code == (200 if settings.DEBUG else 404)


def test_s3_check_lists_only_this_environments_prefix(monkeypatch):
    # Each environment's IAM user may list only under its own S3_KEY_PREFIX
    # (docs/AWS_IAM_POLICY.md). HeadBucket needs listing on the whole bucket, so a
    # health check built on it reports S3 down in an environment that works.
    from app.services.s3_service import s3_service

    calls = []

    class FakeClient:
        def list_objects_v2(self, **params):
            calls.append(params)
            return {"KeyCount": 0}

        def head_bucket(self, **params):  # pragma: no cover - must not be called
            raise AssertionError("health checks must not call HeadBucket")

    monkeypatch.setattr(s3_service, "_get_sync_client", lambda: FakeClient())
    monkeypatch.setattr(s3_service, "key_prefix", "prod/")

    s3_service.check_access()

    assert calls == [{"Bucket": s3_service.bucket_name, "Prefix": "prod/", "MaxKeys": 1}]
