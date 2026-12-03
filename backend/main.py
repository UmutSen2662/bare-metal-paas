import os
import shutil
import subprocess
import threading
import traceback
from contextlib import asynccontextmanager
from typing import Any

import database  # pyright: ignore[reportImplicitRelativeImport]
import psutil
import system_ops  # pyright: ignore[reportImplicitRelativeImport]
import uvicorn
from fastapi import BackgroundTasks, FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field
from validation import (  # pyright: ignore[reportImplicitRelativeImport]
    APP_NAME_PATTERN,
    COMMAND_PATTERN,
    DOMAIN_PATTERN,
    LANGUAGE_VERSION_PATTERN,
    REPO_URL_PATTERN,
)


@asynccontextmanager
async def lifespan(app: FastAPI):  # pyright: ignore[reportUnusedParameter]
    # Startup logic
    database.init_db()
    if os.geteuid() != 0:
        print("WARNING: Not running as root. System operations (useradd, systemd) will fail.")
    if not shutil.which("mise") and not os.path.exists("/usr/local/bin/mise"):
        print("WARNING: Mise not found in PATH or at /usr/local/bin/mise. Deployments will fail.")

    # Sync Caddy Config on Startup
    try:
        system_ops.update_caddy_config()
        print("Caddy configuration synced successfully.")
    except Exception as e:
        print(f"WARNING: Failed to sync Caddy on startup (is Caddy running?): {e}")

    yield


app = FastAPI(lifespan=lifespan)

# Config - Initialized from env, but can be overridden by DB
DEFAULT_BASE_DOMAIN = os.getenv("BASE_DOMAIN", "paas.local")
DASHBOARD_DOMAIN = os.getenv("DASHBOARD_DOMAIN")


def get_base_domain():
    return database.get_setting("base_domain", DEFAULT_BASE_DOMAIN)


class DeployRequest(BaseModel):
    name: str = Field(pattern=APP_NAME_PATTERN)
    repo_url: str = Field(pattern=REPO_URL_PATTERN)
    domain: str = Field(pattern=DOMAIN_PATTERN)
    build_command: str = Field(pattern=COMMAND_PATTERN)
    start_command: str = Field(pattern=COMMAND_PATTERN)
    language_version: str = Field(pattern=LANGUAGE_VERSION_PATTERN)


class ConfigUpdate(BaseModel):
    base_domain: str | None = Field(default=None, pattern=DOMAIN_PATTERN)


class ConfigResponse(BaseModel):
    base_domain: str | None


class AppImportData(BaseModel):
    model_config = ConfigDict(extra="ignore")  # Ignore extra fields like id or port during import
    id: int | None = None
    name: str = Field(pattern=APP_NAME_PATTERN)
    repo_url: str = Field(pattern=REPO_URL_PATTERN)
    domain: str = Field(pattern=DOMAIN_PATTERN)
    port: int | None = None
    build_command: str = Field(pattern=COMMAND_PATTERN)
    start_command: str = Field(pattern=COMMAND_PATTERN)
    language_version: str = Field(pattern=LANGUAGE_VERSION_PATTERN)
    deploy_token: str | None = None


class ExportConfig(BaseModel):
    version: str
    base_domain: str | None
    apps: list[dict[str, Any]]  # We allow dict here because model_dump() returns a dict, but we could be stricter


class ValidateResponse(BaseModel):
    message: str
    app_count: int


class ImportRequest(BaseModel):
    version: str
    base_domain: str | None = Field(default=None, pattern=DOMAIN_PATTERN)
    apps: list[AppImportData] = []


class MemoryStats(BaseModel):
    total: int
    available: int
    percent: float


class DiskStats(BaseModel):
    total: int
    free: int
    percent: float


class SystemStatsResponse(BaseModel):
    cpu_percent: float
    memory: MemoryStats
    disk: DiskStats


class StandardResponse(BaseModel):
    message: str


class DeployResponse(BaseModel):
    message: str
    app_url: str
    logs: str


class WebhookResponse(BaseModel):
    message: str
    app: str
    logs: str


class LogsResponse(BaseModel):
    logs: str


@app.get("/api/apps")
def get_apps() -> list[database.AppRead]:
    try:
        apps = database.get_apps()
        result: list[database.AppRead] = []
        for app in apps:
            app_read = database.AppRead.model_validate(app)
            app_read.status = system_ops.get_service_status(app.name)
            result.append(app_read)
        return result
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/config")
def get_config() -> ConfigResponse:
    return ConfigResponse(base_domain=get_base_domain())


@app.post("/api/config")
def post_config(config: ConfigUpdate) -> StandardResponse:
    if config.base_domain is not None:
        database.set_setting("base_domain", config.base_domain)
        # Update Caddy because base domain changed
        try:
            system_ops.update_caddy_config()
        except Exception as e:
            print(f"Warning: Failed to update Caddy after domain change: {e}")
    return StandardResponse(message="Config updated")


@app.get("/api/export")
def export_config() -> ExportConfig:
    try:
        apps = database.get_apps()
        return ExportConfig(
            version="1.0",
            base_domain=get_base_domain(),
            apps=[app.model_dump() for app in apps],
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/validate-config")
def validate_config(config: ImportRequest) -> ValidateResponse:
    if config.version != "1.0":
        raise HTTPException(status_code=400, detail="Unsupported configuration version")

    return ValidateResponse(
        message="Configuration is valid",
        app_count=len(config.apps),
    )


def redeploy_all_apps(apps_data: list[AppImportData]) -> None:
    print(f"Starting background redeploy for {len(apps_data)} apps...")
    for app_data in apps_data:
        try:
            app_name = app_data.name
            print(f"Redeploying {app_name}...")

            # Get fresh model from DB
            app_model = database.get_app_by_name(app_name)

            if app_model:
                _ = system_ops.redeploy_app(app_model)
                print(f"Successfully redeployed {app_name}")
            else:
                print(f"Skipping {app_name}, not found in DB")

        except Exception as e:
            print(f"Failed to redeploy {app_data.name}: {e}")
            traceback.print_exc()
    print("Background redeployment complete.")


@app.post("/api/import")
def import_config(config: ImportRequest, background_tasks: BackgroundTasks, redeploy: bool = False) -> StandardResponse:
    try:
        if config.version != "1.0":
            raise HTTPException(status_code=400, detail="Unsupported configuration version")

        if config.base_domain is not None:
            database.set_setting("base_domain", config.base_domain)

        apps = config.apps
        for app_data in apps:
            # Create a mutable dictionary from the Pydantic model for easier manipulation
            app_dict = app_data.model_dump()

            # Check if app exists to decide on port strategy
            existing_app = database.get_app_by_name(app_data.name)

            if not existing_app:
                # New App: Must assign a fresh, available port on THIS system
                app_dict["port"] = system_ops.find_available_port()
            # Note: If existing_app is True, we leave app_dict["port"] as its original value (which could be None
            # if not specified in the import data, or the existing port if it was part of the import data).
            # database.upsert_app handles None by preserving the existing DB value if the app exists.

            # 3. Token: We allow the imported token to overwrite (or set) the DB value.
            # This ensures GitHub webhooks linked to this config continue working.

            app_model = database.App(
                name=str(app_dict["name"]),
                repo_url=str(app_dict["repo_url"]),
                domain=str(app_dict["domain"]),
                port=int(str(app_dict["port"])) if app_dict.get("port") is not None else None,
                build_command=str(app_dict["build_command"]),
                start_command=str(app_dict["start_command"]),
                language_version=str(app_dict["language_version"]),
                deploy_token=str(app_dict["deploy_token"]) if app_dict.get("deploy_token") is not None else None,
            )
            database.upsert_app(app_model)

        try:
            system_ops.update_caddy_config()
        except Exception as e:
            print(f"Warning: Failed to update Caddy after import: {e}")

        msg = f"Successfully imported {len(apps)} apps."

        if redeploy and len(apps) > 0:
            background_tasks.add_task(redeploy_all_apps, apps)
            msg += " Redeployment started in background."
        else:
            msg += " Please redeploy them to ensure they are fully set up."

        return StandardResponse(message=msg)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/system-stats")
def get_system_stats() -> SystemStatsResponse:
    try:
        cpu_percent = psutil.cpu_percent(interval=None)
        mem = psutil.virtual_memory()
        disk = psutil.disk_usage("/")

        return SystemStatsResponse(
            cpu_percent=float(cpu_percent),
            memory=MemoryStats(
                total=int(float(mem.total)),  # extra cast to satisfy Pyright
                available=int(float(mem.available)),
                percent=float(mem.percent),
            ),
            disk=DiskStats(total=int(float(disk.total)), free=int(float(disk.free)), percent=float(disk.percent)),
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/apps/{name}")
def get_app(name: str) -> database.AppRead:
    app = database.get_app_by_name(name)
    if not app:
        raise HTTPException(status_code=404, detail="App not found")

    app_read = database.AppRead.model_validate(app)
    app_read.status = system_ops.get_service_status(app.name)
    return app_read


@app.get("/api/apps/{name}/logs")
def get_app_logs(name: str) -> LogsResponse:
    # Security check: ensure app exists to prevent arbitrary service queries
    if not database.get_app_by_name(name):
        raise HTTPException(status_code=404, detail="App not found")

    status = system_ops.get_service_status(name)

    try:
        # If the app is deploying or errored, show the build logs instead of systemd logs
        if status in ("deploying", "error"):
            log_file = system_ops.deploy_log_path(name)
            if os.path.exists(log_file):
                with open(log_file, "r") as f:
                    return LogsResponse(logs=f.read())
            return LogsResponse(logs="Deploying... Logs not yet available.")

        # Fetch last 100 lines of logs from journalctl
        # -u: unit name
        # -n: number of lines
        # --no-pager: raw output
        cmd = ["journalctl", "-u", f"{name}.service", "-n", "100", "--no-pager"]
        result = subprocess.run(cmd, capture_output=True, text=True)
        return LogsResponse(logs=result.stdout + result.stderr)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.delete("/api/apps/{name}")
def delete_app(name: str) -> StandardResponse:
    try:
        # 1. Remove Systemd Service
        try:
            system_ops.remove_systemd_service(name)
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"Failed to remove service: {e}")

        # 2. Remove User
        try:
            system_ops.remove_app_user(name)
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"Failed to remove user: {e}")

        # 3. Remove from DB
        database.delete_app(name)

        # 4. Update Caddy
        try:
            system_ops.update_caddy_config()
        except Exception as e:
            print(f"Warning: Failed to update Caddy after delete: {e}")

        return StandardResponse(message="App deleted successfully")
    except HTTPException:
        raise
    except Exception as e:
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=str(e))


_inflight: set[str] = set()
_inflight_lock = threading.Lock()


def background_deploy(app_name: str):
    # Deploys run as background tasks inside this process, so the PID lock in
    # system_ops is re-entrant and cannot serialise them. Guard duplicates here.
    with _inflight_lock:
        if app_name in _inflight:
            print(f"Deployment already running for {app_name}; ignoring duplicate")
            return
        _inflight.add(app_name)

    try:
        app_model = database.get_app_by_name(app_name)
        if not app_model:
            # The endpoint may have acquired the lock eagerly before queueing us.
            system_ops.LockManager(app_name).release()
            print(f"App {app_name} not found in DB for background deploy")
            return

        logs = system_ops.redeploy_app(app_model)
        system_ops.update_caddy_config()
        print(f"Background deploy success for {app_name}:\n{logs}")
    except Exception as deploy_error:
        traceback.print_exc()
        print(f"Deployment failed in background for {app_name}: {deploy_error}")
        # Note: redeploy_app natively creates the error flag file now.
        # We no longer delete the app, so the user can see the error status and read the build logs.
    finally:
        with _inflight_lock:
            _inflight.discard(app_name)


@app.post("/api/deploy")
def deploy(req: DeployRequest, background_tasks: BackgroundTasks) -> DeployResponse:
    # 0. Domain Conflict Check
    existing_domain_owner = database.get_app_by_domain(req.domain)
    if existing_domain_owner and existing_domain_owner.name != req.name:
        raise HTTPException(
            status_code=409,
            detail=f"Domain '{req.domain}' is already in use by application '{existing_domain_owner.name}'",
        )

    try:
        # 1. DB: Save or Update app
        existing_app = database.get_app_by_name(req.name)

        if existing_app:
            app_model = existing_app

            # Check if language version changed
            if app_model.language_version != req.language_version:
                print(
                    f"Language version changed from {app_model.language_version} to {req.language_version}. Wiping directory for clean slate..."
                )
                try:
                    system_ops.run_command(f"rm -rf /home/{app_model.name}/www")
                except Exception as e:
                    print(f"Warning: Failed to wipe directory: {e}")

            app_model.repo_url = req.repo_url
            app_model.domain = req.domain
            app_model.build_command = req.build_command
            app_model.start_command = req.start_command
            app_model.language_version = req.language_version
            # Port remains same
        else:
            port = system_ops.find_available_port()
            app_model = database.App(
                name=req.name,
                repo_url=req.repo_url,
                domain=req.domain,
                port=port,
                build_command=req.build_command,
                start_command=req.start_command,
                language_version=req.language_version,
            )

        database.upsert_app(app_model)

        # Acquire lock eagerly so the frontend instantly sees "deploying" status
        system_ops.LockManager(app_model.name).acquire()

        # Add background task for deployment (includes clone, build, service config)
        background_tasks.add_task(background_deploy, app_model.name)

        return DeployResponse(
            message="Deployment started in background",
            app_url=f"http://{app_model.domain}",
            logs="Deployment logs will be available shortly via the logs endpoint.",
        )

    except Exception as e:
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/apps/{name}/redeploy")
def redeploy_app_endpoint(name: str, background_tasks: BackgroundTasks) -> DeployResponse:
    app_model = database.get_app_by_name(name)
    if not app_model:
        raise HTTPException(status_code=404, detail="App not found")

    try:
        system_ops.LockManager(app_model.name).acquire()
        background_tasks.add_task(background_deploy, app_model.name)
        return DeployResponse(
            message="Redeploy started in background",
            app_url=f"http://{app_model.domain}",
            logs="Redeployment logs will be available shortly via the logs endpoint.",
        )
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/apps/{name}/start")
def start_app_endpoint(name: str) -> StandardResponse:
    if not database.get_app_by_name(name):
        raise HTTPException(status_code=404, detail="App not found")

    try:
        system_ops.start_service(name)
        system_ops.update_caddy_config()
        return StandardResponse(message="Service started")
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/apps/{name}/stop")
def stop_app_endpoint(name: str) -> StandardResponse:
    if not database.get_app_by_name(name):
        raise HTTPException(status_code=404, detail="App not found")

    try:
        system_ops.stop_service(name)
        system_ops.update_caddy_config()
        return StandardResponse(message="Service stopped")
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/hooks/{token}")
def webhook_deploy(token: str, background_tasks: BackgroundTasks) -> WebhookResponse:
    app_model = database.get_app_by_token(token)
    if not app_model:
        raise HTTPException(status_code=404, detail="Invalid token")

    background_tasks.add_task(background_deploy, app_model.name)
    return WebhookResponse(
        message="Redeployment started in background",
        app=app_model.name,
        logs="Redeployment logs will be available shortly via the logs endpoint.",
    )


# --- Frontend Serving (Must be last) ---
frontend_path = os.path.join(os.path.dirname(__file__), "../frontend/dist")

if os.path.exists(frontend_path):
    # Mount assets (JS/CSS)
    app.mount(
        "/assets",
        StaticFiles(directory=os.path.join(frontend_path, "assets")),
        name="assets",
    )

    # Serve index.html for all other routes (SPA support)
    @app.get("/{full_path:path}")
    async def serve_frontend(full_path: str):
        # Allow API routes to pass through if they weren't caught above
        if full_path.startswith("api/"):
            raise HTTPException(status_code=404, detail="API endpoint not found")

        # Check if the requested file exists in the frontend_path
        file_path = os.path.join(frontend_path, full_path)
        if os.path.isfile(file_path):
            return FileResponse(file_path)

        return FileResponse(os.path.join(frontend_path, "index.html"))


if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=1323)
