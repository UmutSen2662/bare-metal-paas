import os

import pytest
import system_ops
from system_ops import LockManager, build_caddy_config, build_systemd_unit, build_tool_versions, find_available_port


def test_build_tool_versions_strips_at_and_static_suffix():
    assert build_tool_versions("node@20:static") == "node 20"
    assert build_tool_versions("python@3.14") == "python 3.14"
    assert build_tool_versions("node@lts") == "node lts"


def test_build_systemd_unit_for_standard_app(make_app):
    unit = build_systemd_unit(make_app())

    assert "Description=demo\n" in unit
    assert "User=demo" in unit
    assert "Group=demo" in unit
    assert "WorkingDirectory=/home/demo/www" in unit
    assert "Environment=PORT=8000" in unit
    assert "ExecStart=/usr/local/bin/mise exec node@20 -- npm start" in unit
    assert "Restart=always" in unit
    assert "sleep infinity" not in unit


def test_build_systemd_unit_for_static_app(make_app):
    app = make_app(language_version="node@20:static", start_command="dist")

    unit = build_systemd_unit(app)

    assert "Description=demo (Static)" in unit
    assert "ExecStart=/usr/bin/sleep infinity" in unit
    assert "mise exec" not in unit


def test_build_caddy_config_includes_dashboard_auth_and_apps(make_app):
    config = build_caddy_config(
        [make_app()],
        {"demo": "running"},
        dashboard_domain="dash.example.com",
        admin_user="admin",
        admin_pass_hash="$2a$10$hash",
    )

    assert "dash.example.com {" in config
    assert "not path /api/hooks/*" in config
    assert "basic_auth @secure {" in config
    assert "admin $2a$10$hash" in config
    assert "reverse_proxy localhost:1323" in config
    assert "demo.example.com {" in config
    assert "reverse_proxy localhost:8000" in config


def test_build_caddy_config_handles_static_and_skips_stopped_and_domainless_apps(make_app):
    static_app = make_app(
        name="site",
        domain="site.example.com",
        port=8001,
        language_version="node@20:static",
        start_command="dist",
    )
    stopped_app = make_app(name="old", domain="old.example.com", port=8002)
    domainless_app = make_app(name="nodomain", domain="", port=8003)

    config = build_caddy_config(
        [static_app, stopped_app, domainless_app],
        {"site": "running", "old": "stopped", "nodomain": "running"},
    )

    assert "root * /home/site/www/dist" in config
    assert "file_server" in config
    assert "try_files {path} {path}/ /index.html" in config
    assert "old.example.com" not in config
    assert "nodomain.example.com" not in config


def test_build_caddy_config_ignores_invalid_dashboard_domain(make_app):
    config = build_caddy_config([make_app()], {"demo": "running"}, dashboard_domain="bad\n{")

    assert "bad" not in config
    assert "reverse_proxy localhost:1323" not in config


def test_lock_acquire_release(tmp_path):
    lock = LockManager("demo", lock_dir=str(tmp_path))

    assert not lock.is_locked()
    lock.acquire()
    assert lock.is_locked()
    lock.release()
    assert not lock.is_locked()


def test_lock_is_reentrant_for_the_same_process(tmp_path):
    lock = LockManager("demo", lock_dir=str(tmp_path))

    lock.acquire()
    lock.acquire()  # eager acquire in the route + acquire inside redeploy_app

    assert lock.is_locked()
    lock.release()


def test_lock_blocks_another_live_process(tmp_path, monkeypatch):
    (tmp_path / "bmp_deploy_demo.lock").write_text("12345")
    monkeypatch.setattr(system_ops, "_pid_is_alive", lambda pid: True)

    with pytest.raises(Exception, match="already in progress"):
        LockManager("demo", lock_dir=str(tmp_path)).acquire()


def test_lock_recovers_a_stale_lock(tmp_path, monkeypatch):
    path = tmp_path / "bmp_deploy_demo.lock"
    path.write_text("12345")
    monkeypatch.setattr(system_ops, "_pid_is_alive", lambda pid: False)

    lock = LockManager("demo", lock_dir=str(tmp_path))
    lock.acquire()

    assert path.read_text() == str(os.getpid())
    lock.release()


def test_release_does_not_remove_another_process_lock(tmp_path):
    path = tmp_path / "bmp_deploy_demo.lock"
    path.write_text("12345")

    LockManager("demo", lock_dir=str(tmp_path)).release()

    assert path.exists()


class _FakeSocket:
    def __init__(self, busy_ports: set[int]):
        self._busy_ports = busy_ports

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def connect_ex(self, address):
        return 0 if address[1] in self._busy_ports else 1


def test_find_available_port_skips_ports_already_in_the_database(monkeypatch, make_app):
    monkeypatch.setattr(system_ops, "get_apps", lambda: [make_app(port=8000)])
    monkeypatch.setattr(system_ops.socket, "socket", lambda *args, **kwargs: _FakeSocket(set()))

    assert find_available_port(start_port=8000, end_port=8002) == 8001


def test_find_available_port_skips_a_bound_port(monkeypatch):
    monkeypatch.setattr(system_ops, "get_apps", lambda: [])
    monkeypatch.setattr(system_ops.socket, "socket", lambda *args, **kwargs: _FakeSocket({8000}))

    assert find_available_port(start_port=8000, end_port=8002) == 8001


def test_find_available_port_raises_when_exhausted(monkeypatch):
    monkeypatch.setattr(system_ops, "get_apps", lambda: [])
    monkeypatch.setattr(system_ops.socket, "socket", lambda *args, **kwargs: _FakeSocket({8000, 8001}))

    with pytest.raises(Exception, match="No available ports"):
        find_available_port(start_port=8000, end_port=8002)


@pytest.mark.parametrize(
    "name",
    ["Has Space", "UPPER", "1st", "-leading", "bad/name", "bad;name", "a" * 33],
)
def test_create_app_user_rejects_invalid_linux_usernames(name):
    with pytest.raises(ValueError, match="Invalid app name"):
        system_ops.create_app_user(name)


def _raise_key_error(_):
    raise KeyError


def test_create_app_user_creates_user_and_private_permissions(monkeypatch):
    calls = []
    monkeypatch.setattr(system_ops.pwd, "getpwnam", _raise_key_error)
    monkeypatch.setattr(system_ops.grp, "getgrnam", _raise_key_error)
    monkeypatch.setattr(system_ops, "run_command", lambda command, **kwargs: calls.append(command) or "")

    system_ops.create_app_user("demo")

    assert calls == [
        "useradd -m -d /home/demo -s /bin/bash demo",
        "chmod 700 /home/demo",
    ]


def test_create_app_user_grants_caddy_read_access_for_static_apps(monkeypatch):
    calls = []
    monkeypatch.setattr(system_ops.pwd, "getpwnam", _raise_key_error)
    monkeypatch.setattr(system_ops.grp, "getgrnam", _raise_key_error)
    monkeypatch.setattr(system_ops, "run_command", lambda command, **kwargs: calls.append(command) or "")

    system_ops.create_app_user("demo", is_static=True)

    assert calls[0] == "useradd -m -d /home/demo -s /bin/bash demo"
    assert "chmod 750 /home/demo" in calls
    assert "setfacl -m u:caddy:rx /home/demo" in calls


def test_redeploy_runs_steps_in_order(monkeypatch, tmp_path, make_app):
    monkeypatch.setattr(system_ops, "STATE_DIR", str(tmp_path))
    app = make_app()
    calls = []

    def record(step):
        def _step(*args, **kwargs):
            calls.append(step)
            return ""

        return _step

    monkeypatch.setattr(system_ops, "create_app_user", record("user"))
    monkeypatch.setattr(system_ops, "clone_or_pull", record("clone"))
    monkeypatch.setattr(system_ops, "configure_mise", record("mise"))
    monkeypatch.setattr(system_ops, "install_dependencies", record("deps"))
    monkeypatch.setattr(system_ops, "build_app", record("build"))
    monkeypatch.setattr(system_ops, "create_systemd_service", record("service"))

    logs = system_ops.redeploy_app(app)

    assert calls == ["user", "clone", "mise", "deps", "build", "service"]
    assert "Starting redeploy for demo" in logs
    assert not LockManager("demo").is_locked()


def test_redeploy_releases_lock_and_writes_error_on_failure(monkeypatch, tmp_path, make_app):
    monkeypatch.setattr(system_ops, "STATE_DIR", str(tmp_path))
    app = make_app()

    def fail(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(system_ops, "create_app_user", fail)

    with pytest.raises(RuntimeError, match="boom"):
        system_ops.redeploy_app(app)

    assert not LockManager("demo").is_locked()
    assert (tmp_path / "bmp_deploy_error_demo").read_text() == "boom"
    assert "Deployment failed: boom" in (tmp_path / "bmp_deploy_logs_demo.log").read_text()
