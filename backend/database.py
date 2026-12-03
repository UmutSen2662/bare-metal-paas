import os
import uuid

from sqlmodel import Field, Session, SQLModel, create_engine, select

DB_PATH = os.getenv("BMP_DB_PATH", os.path.join(os.path.dirname(__file__), "paas.db"))
DATABASE_URL = f"sqlite:///{DB_PATH}"

engine = create_engine(DATABASE_URL, echo=False)


class App(SQLModel, table=True):
    """Database table model for apps."""

    __tablename__ = "apps"  # pyright: ignore[reportAssignmentType]

    id: int | None = Field(default=None, primary_key=True)
    name: str = Field(unique=True, index=True)
    repo_url: str
    domain: str
    port: int | None = None
    build_command: str
    start_command: str
    language_version: str
    deploy_token: str | None = Field(default=None, unique=True)


class AppRead(SQLModel):
    """Response model that includes the runtime status field."""

    id: int | None = None
    name: str
    repo_url: str
    domain: str
    port: int | None = None
    build_command: str
    start_command: str
    language_version: str
    deploy_token: str | None = None
    status: str = "stopped"


class Setting(SQLModel, table=True):
    __tablename__ = "settings"  # pyright: ignore[reportAssignmentType]

    key: str = Field(primary_key=True)
    value: str


def init_db():
    SQLModel.metadata.create_all(engine)


def get_session() -> Session:
    return Session(engine, expire_on_commit=False)


def get_setting(key: str, default: str | None = None) -> str | None:
    with get_session() as session:
        setting = session.get(Setting, key)
        return setting.value if setting else default


def set_setting(key: str, value: str):
    with get_session() as session:
        setting = session.get(Setting, key)
        if setting:
            setting.value = value
        else:
            setting = Setting(key=key, value=value)
            session.add(setting)
        session.commit()


def get_apps() -> list[App]:
    with get_session() as session:
        statement = select(App)
        apps = session.exec(statement).all()
        return [App.model_validate(app) for app in apps]


def get_app_by_name(name: str) -> App | None:
    with get_session() as session:
        statement = select(App).where(App.name == name)
        app = session.exec(statement).first()
        return App.model_validate(app) if app else None


def get_app_by_domain(domain: str) -> App | None:
    with get_session() as session:
        statement = select(App).where(App.domain == domain)
        app = session.exec(statement).first()
        return App.model_validate(app) if app else None


def get_app_by_token(token: str) -> App | None:
    with get_session() as session:
        statement = select(App).where(App.deploy_token == token)
        app = session.exec(statement).first()
        return App.model_validate(app) if app else None


def upsert_app(app: App):
    with get_session() as session:
        statement = select(App).where(App.name == app.name)
        existing = session.exec(statement).first()

        if existing:
            # Update — preserve port and token if not provided
            if app.port is None:
                app.port = existing.port
            if app.deploy_token is None:
                app.deploy_token = existing.deploy_token

            existing.repo_url = app.repo_url
            existing.domain = app.domain
            existing.port = app.port
            existing.build_command = app.build_command
            existing.start_command = app.start_command
            existing.language_version = app.language_version
            existing.deploy_token = app.deploy_token
            session.add(existing)
        else:
            # Insert
            if not app.deploy_token:
                app.deploy_token = uuid.uuid4().hex

            session.add(app)

        session.commit()


def delete_app(name: str):
    with get_session() as session:
        statement = select(App).where(App.name == name)
        app = session.exec(statement).first()
        if app:
            session.delete(app)
            session.commit()
