import threading

import database
import main
import system_ops


def _app_payload(**overrides):
    data = {
        "name": "demo",
        "repo_url": "https://github.com/example/demo",
        "domain": "demo.example.com",
        "build_command": "npm install",
        "start_command": "npm start",
        "language_version": "node@20",
    }
    data.update(overrides)
    return data


def test_validate_config_rejects_unsupported_version(client):
    response = client.post("/api/validate-config", json={"version": "2.0", "apps": []})

    assert response.status_code == 400


def test_validate_config_counts_apps(client):
    response = client.post(
        "/api/validate-config",
        json={"version": "1.0", "apps": [_app_payload()]},
    )

    assert response.status_code == 200
    assert response.json()["app_count"] == 1


def test_validate_config_rejects_invalid_app_name(client):
    response = client.post(
        "/api/validate-config",
        json={"version": "1.0", "apps": [_app_payload(name="Bad Name")]},
    )

    assert response.status_code == 422


def test_import_rejects_unsupported_version_with_400(client):
    response = client.post("/api/import", json={"version": "2.0", "apps": []})

    assert response.status_code == 400


def test_import_rejects_invalid_app_name(client):
    response = client.post(
        "/api/import",
        json={"version": "1.0", "apps": [_app_payload(name="Bad Name")]},
    )

    assert response.status_code == 422


def test_webhook_rejects_unknown_token(client):
    response = client.post("/api/hooks/not-a-real-token")

    assert response.status_code == 404


def test_webhook_triggers_deploy_for_a_valid_token(client, monkeypatch, make_app):
    database.upsert_app(make_app(deploy_token="tok"))
    deployed = []
    monkeypatch.setattr(main, "background_deploy", lambda name: deployed.append(name))

    response = client.post("/api/hooks/tok")

    assert response.status_code == 200
    assert response.json()["app"] == "demo"
    assert deployed == ["demo"]


def test_deploy_rejects_a_domain_owned_by_another_app(client, make_app):
    database.upsert_app(make_app(name="taken", domain="demo.example.com"))

    response = client.post("/api/deploy", json=_app_payload(name="other"))

    assert response.status_code == 409


def test_redeploy_unknown_app_returns_404(client):
    response = client.post("/api/apps/missing/redeploy")

    assert response.status_code == 404


def test_logs_for_a_deploying_app_return_the_build_log(client, monkeypatch, tmp_path, make_app):
    monkeypatch.setattr(system_ops, "STATE_DIR", str(tmp_path))
    database.upsert_app(make_app())
    monkeypatch.setattr(system_ops, "get_service_status", lambda name: "deploying")
    log_path = system_ops.deploy_log_path("demo")
    with open(log_path, "w") as f:
        f.write("building\n")

    response = client.get("/api/apps/demo/logs")

    assert response.status_code == 200
    assert response.json()["logs"] == "building\n"


def test_background_deploy_ignores_a_duplicate_run(monkeypatch, make_app):
    database.upsert_app(make_app())
    started = threading.Event()
    release = threading.Event()
    calls = []

    def slow_redeploy(app):
        calls.append(app.name)
        started.set()
        release.wait(timeout=5)
        return "ok"

    monkeypatch.setattr(system_ops, "redeploy_app", slow_redeploy)
    monkeypatch.setattr(system_ops, "update_caddy_config", lambda: None)

    worker = threading.Thread(target=main.background_deploy, args=("demo",))
    worker.start()
    try:
        assert started.wait(timeout=5)
        main.background_deploy("demo")
    finally:
        release.set()
        worker.join(timeout=5)

    assert calls == ["demo"]
