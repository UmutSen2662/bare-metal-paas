import grp
import os
import pwd
import shlex
import shutil
import socket
import subprocess
import time

import requests
from database import App, get_apps  # pyright: ignore[reportImplicitRelativeImport]
from validation import DOMAIN_RE, validate_app_name  # pyright: ignore[reportImplicitRelativeImport]

MISE_PATH = shutil.which("mise") or "/usr/local/bin/mise"

# Runtime state (locks, deploy logs, error flags). Overridable so tests do not
# touch /tmp.
STATE_DIR = os.getenv("BMP_STATE_DIR", "/tmp")


def lock_path(app_name: str) -> str:
    return os.path.join(STATE_DIR, f"bmp_deploy_{app_name}.lock")


def deploy_log_path(app_name: str) -> str:
    return os.path.join(STATE_DIR, f"bmp_deploy_logs_{app_name}.log")


def deploy_error_path(app_name: str) -> str:
    return os.path.join(STATE_DIR, f"bmp_deploy_error_{app_name}")


def _pid_is_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except (ProcessLookupError, OverflowError):
        return False
    except PermissionError:
        return True
    return True


class LockManager:
    lock_file: str

    def __init__(self, app_name: str, lock_dir: str | None = None):
        validate_app_name(app_name)
        if lock_dir is None:
            self.lock_file = lock_path(app_name)
        else:
            self.lock_file = os.path.join(lock_dir, f"bmp_deploy_{app_name}.lock")

    def _read_owner(self) -> str | None:
        try:
            with open(self.lock_file, "r") as f:
                return f.read().strip()
        except FileNotFoundError:
            return None

    def acquire(self):
        pid_str = str(os.getpid())
        owner = self._read_owner()

        if owner is not None:
            if owner == pid_str:
                return  # Re-entrant for this process (eager acquire + redeploy)
            if not owner.isdigit() or not _pid_is_alive(int(owner)):
                # Stale lock left behind by a crashed deploy: clean it up.
                try:
                    os.remove(self.lock_file)
                except FileNotFoundError:
                    pass
            else:
                raise Exception("Deployment already in progress for this app")

        try:
            with open(self.lock_file, "x") as f:
                f.write(pid_str)
        except FileExistsError:
            raise Exception("Deployment already in progress for this app")

    def release(self):
        # Only the owner may remove the lock; a background task that exits
        # early must not release another process's deployment.
        if self._read_owner() == str(os.getpid()):
            try:
                os.remove(self.lock_file)
            except FileNotFoundError:
                pass

    def is_locked(self):
        return os.path.exists(self.lock_file)


def run_command(command: str, cwd: str | None = None, env: dict[str, str] | None = None) -> str:
    try:
        result = subprocess.run(
            command,
            cwd=cwd,
            env=env,
            shell=True,
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        return result.stdout
    except subprocess.CalledProcessError as e:
        raise Exception(f"Command failed: {e.cmd}\nOutput: {e.output}")


def run_as_user(username: str, command: str, cwd: str) -> str:
    try:
        # Retrieve user to ensure they exist
        pwd.getpwnam(username)
    except KeyError:
        raise Exception(f"User {username} not found")

    # Using 'runuser' is robust.
    # We rely on shlex.quote to safely wrap the inner command.
    quoted_cmd = shlex.quote(command)
    full_cmd = f"runuser -u {username} -- /bin/bash -c {quoted_cmd}"

    return run_command(full_cmd, cwd=cwd)


def create_app_user(name: str, is_static: bool = False):
    validate_app_name(name)
    try:
        pwd.getpwnam(name)
        # User exists, ensure perms
    except KeyError:
        try:
            grp.getgrnam(name)
            # Group exists, use it
            run_command(f"useradd -m -d /home/{name} -s /bin/bash -g {name} {name}")
        except KeyError:
            # Group doesn't exist, create it (default behavior)
            run_command(f"useradd -m -d /home/{name} -s /bin/bash {name}")

    home_dir = f"/home/{name}"

    if is_static:
        run_command(f"chmod 750 {home_dir}")
        # Allow caddy to read files using ACLs (no restart required)
        try:
            # Grant caddy user rx permissions on the home directory
            run_command(f"setfacl -m u:caddy:rx {home_dir}")
            # Also ensure future files get these permissions (default ACL) if needed,
            # but for now just setting on the dir is the critical part for access.
            # We might need to run this recursively on 'www' later or ensure it propagates.
            # But the critical part is likely the home dir itself blocking access.
        except Exception as e:
            print(f"Warning: Failed to set ACLs for caddy: {e}")
    else:
        run_command(f"chmod 700 {home_dir}")


def remove_app_user(name: str):
    validate_app_name(name)
    try:
        pwd.getpwnam(name)
        run_command(f"userdel -f -r {name}")
    except KeyError:
        pass  # User doesn't exist


def find_available_port(start_port: int = 8000, end_port: int = 9000) -> int:
    # Get ports currently used by apps in DB
    used_ports = {app.port for app in get_apps() if app.port}

    for port in range(start_port, end_port):
        if port in used_ports:
            continue

        # Check if port is actually free on system
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            if s.connect_ex(("localhost", port)) != 0:
                return port
    raise Exception("No available ports found")


def clone_or_pull(app: App) -> str:
    home_dir = f"/home/{app.name}"
    www_path = os.path.join(home_dir, "www")

    if not os.path.exists(www_path):
        return run_as_user(app.name, f"git clone {app.repo_url} www", home_dir)
    else:
        # Check if repo URL has changed
        try:
            current_remote = run_as_user(app.name, "git remote get-url origin", www_path).strip()
            if current_remote != app.repo_url:
                # Remove existing repo and re-clone
                run_command(f"rm -rf {www_path}")
                return run_as_user(app.name, f"git clone {app.repo_url} www", home_dir)
        except Exception as e:
            # If checking remote fails (e.g. not a git repo), wipe and clone
            print(f"Warning: Could not check remote url ({e}), re-cloning...")
            run_command(f"rm -rf {www_path}")
            return run_as_user(app.name, f"git clone {app.repo_url} www", home_dir)

        # Ensure ACLs are correct after pull/clone if static
        if ":static" in (app.language_version or ""):
            try:
                run_command(f"setfacl -R -m u:caddy:rx {www_path}")
            except Exception as e:
                print(f"Warning: Failed to set initial ACLs for caddy: {e}")

        # Force reset tracked files to avoid merge conflicts from local modifications (e.g., package-lock.json)
        return run_as_user(app.name, "git reset --hard HEAD && git pull", www_path)


def build_tool_versions(language_version: str) -> str:
    # mise expects "node 18" not "node@18" in .tool-versions.
    # Strip the :static suffix if present.
    clean_version = language_version.split(":")[0]
    return clean_version.replace("@", " ")


def configure_mise(app: App) -> str:
    www_path = f"/home/{app.name}/www"
    version_line = build_tool_versions(app.language_version)
    cmd = f"echo {shlex.quote(version_line)} > .tool-versions"
    return run_as_user(app.name, cmd, www_path)


def install_dependencies(app: App) -> str:
    www_path = f"/home/{app.name}/www"
    # mise install uses .tool-versions we just wrote.
    # We must activate mise so that shims/paths are set up, otherwise 'npm' (which calls 'node') fails.
    cmd = f'eval "$({MISE_PATH} activate bash)" && {MISE_PATH} install'
    out = run_as_user(app.name, cmd, www_path)

    # Debug ls
    ls_out = run_as_user(app.name, f"{MISE_PATH} ls", www_path)
    return out + "\nInstalled: " + ls_out


def build_app(app: App) -> str:
    www_path = f"/home/{app.name}/www"
    # We wrap the build command in bash -c so chained commands (&&) run inside the mise environment
    # shlex.quote() is used on the inner command to prevent it from being split incorrectly
    quoted_build = shlex.quote(app.build_command)
    clean_version = app.language_version.split(":")[0]
    cmd = f"{MISE_PATH} exec {clean_version} -- bash -c {quoted_build}"
    return run_as_user(app.name, cmd, www_path)


def build_systemd_unit(app: App) -> str:
    clean_version = app.language_version.split(":")[0]

    if ":static" in app.language_version:
        # Static App: Just keep the service alive for status checks.
        exec_start = "/usr/bin/sleep infinity"
        description = f"{app.name} (Static)"
    else:
        # Standard App: Run the server via Mise.
        exec_start = f"{MISE_PATH} exec {clean_version} -- {app.start_command}"
        description = app.name

    # FUTURE HARDENING: To prevent apps from consuming all system resources, add limits here.
    # e.g., MemoryMax=512M and CPUQuota=50%
    return f"""[Unit]
Description={description}

[Service]
User={app.name}
Group={app.name}
WorkingDirectory=/home/{app.name}/www
Environment=PORT={app.port}
ExecStart={exec_start}
Restart=always

[Install]
WantedBy=multi-user.target
"""


def create_systemd_service(app: App) -> str:
    service_path = f"/etc/systemd/system/{app.name}.service"
    content = build_systemd_unit(app)

    with open(service_path, "w") as f:
        f.write(content)

    cmds = [
        "systemctl daemon-reload",
        f"systemctl enable {app.name}.service",
        f"systemctl restart {app.name}.service",
    ]

    logs = ""
    for cmd in cmds:
        out = run_command(cmd)
        logs += f"Running {cmd}: {out}\n"

    return logs


def remove_systemd_service(name: str):
    validate_app_name(name)
    service_name = f"{name}.service"
    try:
        run_command(f"systemctl stop {service_name}")
        run_command(f"systemctl disable {service_name}")
    except Exception:
        pass  # Ignore errors if not running

    service_path = f"/etc/systemd/system/{service_name}"
    if os.path.exists(service_path):
        os.remove(service_path)

    run_command("systemctl daemon-reload")


def get_service_status(name: str) -> str:
    """
    Returns 'running' if the systemd service is active, 'stopped' otherwise.
    Returns 'deploying' if the lock file exists.
    Returns 'error' if the deployment failed.
    """
    if LockManager(name).is_locked():
        return "deploying"

    if os.path.exists(deploy_error_path(name)):
        return "error"

    service_name = f"{name}.service"
    try:
        # systemctl is-active returns 0 if active, non-zero otherwise.
        # We use a list and shell=False (default) to prevent shell injection.
        result = subprocess.run(
            ["systemctl", "is-active", service_name],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        if result.returncode == 0:
            return "running"
        return "stopped"
    except Exception:
        return "stopped"


def build_caddy_config(
    apps: list[App],
    statuses: dict[str, str],
    dashboard_domain: str | None = None,
    admin_user: str | None = None,
    admin_pass_hash: str | None = None,
) -> str:
    # Start with global options
    caddyfile_lines = ["{", "    debug", "}"]

    # 1. Add Dashboard Route (if configured)
    if dashboard_domain and DOMAIN_RE.fullmatch(dashboard_domain):
        caddyfile_lines.append(f"{dashboard_domain} {{")

        # Add Basic Auth if configured
        if admin_user and admin_pass_hash:
            caddyfile_lines.append("    @secure {")
            caddyfile_lines.append("        not path /api/hooks/*")
            caddyfile_lines.append("    }")
            caddyfile_lines.append("    basic_auth @secure {")
            caddyfile_lines.append(f"        {admin_user} {admin_pass_hash}")
            caddyfile_lines.append("    }")

        caddyfile_lines.append("    reverse_proxy localhost:1323")
        caddyfile_lines.append("}")

    # 2. Add App Routes
    for app in apps:
        if not app.domain or not DOMAIN_RE.fullmatch(app.domain):
            continue

        # Check status: Only serve if running or deploying (to keep old config during deploy)
        if statuses.get(app.name, "stopped") == "stopped":
            continue

        caddyfile_lines.append(f"{app.domain} {{")

        if app.language_version and ":static" in app.language_version:
            # Static Site Config
            # app.start_command acts as the relative path to dist/build folder
            web_root = f"/home/{app.name}/www/{app.start_command}"
            caddyfile_lines.append(f"    root * {web_root}")
            caddyfile_lines.append("    file_server")
            # SPA Fallback: try file, try directory, fall back to index.html
            caddyfile_lines.append("    try_files {path} {path}/ /index.html")
        elif app.port:
            # Standard Reverse Proxy
            caddyfile_lines.append(f"    reverse_proxy localhost:{app.port}")

        caddyfile_lines.append("}")

    return "\n".join(caddyfile_lines)


def update_caddy_config():
    apps = get_apps()
    statuses = {app.name: get_service_status(app.name) for app in apps if app.domain}
    caddyfile_content = build_caddy_config(
        apps,
        statuses,
        dashboard_domain=os.getenv("DASHBOARD_DOMAIN"),
        admin_user=os.getenv("ADMIN_USER"),
        admin_pass_hash=os.getenv("ADMIN_PASSWORD_HASH"),
    )

    max_retries = 5
    for attempt in range(max_retries):
        try:
            resp = requests.post(
                "http://localhost:2019/load",
                headers={"Content-Type": "text/caddyfile"},
                data=caddyfile_content,
            )
            resp.raise_for_status()
            return  # Success!
        except Exception as e:
            if attempt < max_retries - 1:
                print(f"Failed to update Caddy (attempt {attempt + 1}/{max_retries}): {e}. Retrying in 1s...")
                time.sleep(1)
            else:
                raise Exception(f"Failed to update Caddy after {max_retries} attempts: {e}")


def redeploy_app(app: App) -> str:
    """
    Orchestrates a full redeploy: Pull -> Config -> Install -> Build -> Restart Service
    """
    lock = LockManager(app.name)
    lock.acquire()

    log_file = deploy_log_path(app.name)
    error_file = deploy_error_path(app.name)

    # Clear previous logs and errors
    with open(log_file, "w") as f:
        f.write(f"Starting redeploy for {app.name}...\n")
    if os.path.exists(error_file):
        os.remove(error_file)

    def log(msg: str):
        with open(log_file, "a") as f:
            # Ensure msg ends with a newline if it's a command output
            if not msg.endswith("\n"):
                msg += "\n"
            f.write(msg)

    try:
        # 0. Ensure User & Permissions (Self-healing)
        is_static = ":static" in (app.language_version or "")
        create_app_user(app.name, is_static)
        log(f"User {app.name} ensured.\n")

        # 1. Clone/Pull
        log(clone_or_pull(app))

        # 2. Mise Config
        log(configure_mise(app))

        # 3. Install Dependencies
        log(install_dependencies(app))

        # 4. Build
        log(build_app(app))

        # 5. Ensure permissions for static files (so Caddy can read them)
        if is_static:
            log("Setting permissions for static files...\n")
            try:
                # Grant caddy user rx permissions recursively on the www directory
                run_command(f"setfacl -R -m u:caddy:rx /home/{app.name}/www")
            except Exception as e:
                log(f"Warning: Failed to set ACLs for caddy: {e}\n")

        # 6. Service (Systemd) - this restarts the service
        log(create_systemd_service(app))

        with open(log_file, "r") as f:
            return f.read()
    except Exception as e:
        with open(error_file, "w") as f:
            f.write(str(e))
        log(f"\nDeployment failed: {e}\n")
        raise
    finally:
        lock.release()


def start_service(name: str):
    """
    Starts the systemd service for the app.
    """
    validate_app_name(name)
    service_name = f"{name}.service"
    run_command(f"systemctl start {service_name}")


def stop_service(name: str):
    """
    Stops the systemd service for the app.
    """
    validate_app_name(name)
    service_name = f"{name}.service"
    run_command(f"systemctl stop {service_name}")
