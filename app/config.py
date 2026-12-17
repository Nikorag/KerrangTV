"""Process-level configuration from environment variables.

Everything that can change at runtime lives in the database (see settings.py);
this module only holds deployment plumbing.
"""
from __future__ import annotations

import json
import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path


def _bool(name: str, default: bool) -> bool:
    v = os.environ.get(name)
    if v is None:
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


def _secret(name: str) -> str:
    """A secret from NAME, or from the file named by NAME_FILE (Docker / Kubernetes secrets)."""
    f = os.environ.get(name + "_FILE", "").strip()
    if f:
        return Path(f).read_text(encoding="utf-8").strip()
    return os.environ.get(name, "")


@dataclass
class Config:
    host: str = "0.0.0.0"
    port: int = 8080
    data_dir: Path = Path("./data")
    media_dir: Path | None = None
    public_url: str = ""          # e.g. http://192.168.1.10:8080 ; empty = derive from request
    audience_public_url: str = ""  # base URL put in QR codes (https://tv.example.com); falls back to PUBLIC_URL
    database_url: str = ""         # postgresql://user:pass@host/db ; empty (and no DB_HOST) = the SQLite file in DATA_DIR
    db_host: str = ""
    db_port: int = 5432
    db_name: str = "kerrang"
    db_user: str = "kerrang"
    db_password: str = ""
    db_sslmode: str = ""
    db_schema: str = ""            # optional PostgreSQL schema (search_path) to keep the tables in
    oidc_issuer: str = ""          # OpenID Connect provider (its discovery document is {issuer}/.well-known/openid-configuration)
    oidc_client_id: str = ""
    oidc_client_secret: str = ""
    oidc_scopes: str = "openid profile email"
    oidc_redirect_url: str = ""    # https://tv.example.com/auth/oidc/callback ; empty = derived from PUBLIC_URL or the request
    oidc_name: str = "Single sign-on"
    oidc_allowed_emails: str = ""  # who may sign in (any one rule is enough); with none set OIDC stays off
    oidc_allowed_domains: str = ""
    oidc_allowed_subjects: str = ""
    oidc_allowed_groups: str = ""
    oidc_groups_claim: str = "groups"
    oidc_require_verified_email: bool = True
    oidc_only: bool = False        # no username/password sign-in at all
    oidc_allow_http: bool = False  # allow a non-loopback http:// issuer (testing only)
    oidc_client_auth: str = "auto"   # auto | basic | post
    openai_api_key: str = ""       # optional AI curation: with no key, or no model, the feature is off and nothing else changes
    openai_model: str = ""         # the model to ask (no default: name the one you have access to; editable in the UI)
    openai_base_url: str = "https://api.openai.com/v1"   # or any OpenAI-compatible server
    openai_timeout: float = 60.0   # seconds per request to the provider
    jellyfin_url: str = ""         # http://jellyfin:8096 ; with the key below it switches on Jellyfin channels
    jellyfin_api_key: str = ""     # an API key made in Jellyfin: Dashboard -> API Keys
    mcp_token: str = ""           # bearer token for the /mcp endpoint (agents); empty = the endpoint is off
    api_key: str = ""             # required as ?apikey= on the playlist, guide and streams; empty = generated on first run
    admin_user: str = ""
    admin_password: str = ""
    log_level: str = "INFO"
    ffmpeg: str = "ffmpeg"
    ffprobe: str = "ffprobe"
    seed: bool = True
    builtin_ident: bool = True     # render and register the built-in station ident on first start
    cookies_file: str = ""
    ytdlp_opts: dict = field(default_factory=dict)
    background_tasks: bool = True  # scheduler tick + availability checker (tests turn off)
    secret_key: str = ""           # HMAC key for viewer hashes; empty = generated once and kept in the database
    trust_proxy: str = "auto"      # honour X-Forwarded-For / CF-Connecting-IP: auto (private peers only) | true | false
    cookie_secure: str = "auto"    # Secure flag on cookies: auto (when the request is https) | true | false
    session_hours: float = 12.0    # administrator sessions expire this long after login
    login_max_attempts: int = 8    # failed logins per client / per account within login_window_minutes
    login_window_minutes: float = 15.0
    password_min_length: int = 10
    pixel_font: str = ""           # path to a .ttf for the ticker / vote card; empty = bundled Press Start 2P

    @classmethod
    def from_env(cls) -> Config:
        data = Path(os.environ.get("DATA_DIR", "./data"))
        opts = {}
        if os.environ.get("YTDLP_OPTS"):
            opts = json.loads(os.environ["YTDLP_OPTS"])
        return cls(
            host=os.environ.get("HOST", "0.0.0.0"),
            port=int(os.environ.get("PORT", "8080")),
            data_dir=data,
            media_dir=Path(os.environ["MEDIA_DIR"]) if os.environ.get("MEDIA_DIR") else None,
            public_url=os.environ.get("PUBLIC_URL", "").rstrip("/"),
            audience_public_url=os.environ.get("AUDIENCE_PUBLIC_URL", "").rstrip("/"),
            database_url=os.environ.get("DATABASE_URL", "").strip(),
            db_host=os.environ.get("DB_HOST", "").strip(),
            db_port=int(os.environ.get("DB_PORT", "5432")),
            db_name=os.environ.get("DB_NAME", "kerrang").strip(),
            db_user=os.environ.get("DB_USER", "kerrang").strip(),
            db_password=_secret("DB_PASSWORD"),
            db_sslmode=os.environ.get("DB_SSLMODE", "").strip(),
            db_schema=os.environ.get("DB_SCHEMA", "").strip(),
            oidc_issuer=os.environ.get("OIDC_ISSUER", "").strip().rstrip("/"),
            oidc_client_id=os.environ.get("OIDC_CLIENT_ID", "").strip(),
            oidc_client_secret=_secret("OIDC_CLIENT_SECRET"),
            oidc_scopes=os.environ.get("OIDC_SCOPES", "openid profile email").strip() or "openid profile email",
            oidc_redirect_url=os.environ.get("OIDC_REDIRECT_URL", "").strip(),
            oidc_name=os.environ.get("OIDC_NAME", "Single sign-on").strip() or "Single sign-on",
            oidc_allowed_emails=os.environ.get("OIDC_ALLOWED_EMAILS", ""),
            oidc_allowed_domains=os.environ.get("OIDC_ALLOWED_DOMAINS", ""),
            oidc_allowed_subjects=os.environ.get("OIDC_ALLOWED_SUBJECTS", ""),
            oidc_allowed_groups=os.environ.get("OIDC_ALLOWED_GROUPS", ""),
            oidc_groups_claim=os.environ.get("OIDC_GROUPS_CLAIM", "groups").strip() or "groups",
            oidc_require_verified_email=_bool("OIDC_REQUIRE_VERIFIED_EMAIL", True),
            oidc_only=_bool("OIDC_ONLY", False),
            oidc_allow_http=_bool("OIDC_ALLOW_HTTP", False),
            oidc_client_auth=os.environ.get("OIDC_CLIENT_AUTH", "auto").strip().lower() or "auto",
            openai_api_key=_secret("OPENAI_API_KEY").strip(),
            openai_model=os.environ.get("OPENAI_MODEL", "").strip(),
            openai_base_url=os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1").strip().rstrip("/")
            or "https://api.openai.com/v1",
            openai_timeout=float(os.environ.get("OPENAI_TIMEOUT", "60")),
            jellyfin_url=os.environ.get("JELLYFIN_URL", "").strip().rstrip("/"),
            jellyfin_api_key=_secret("JELLYFIN_API_KEY").strip(),
            mcp_token=_secret("MCP_TOKEN").strip(),
            api_key=os.environ.get("API_KEY", "").strip(),
            admin_user=os.environ.get("ADMIN_USER", ""),
            admin_password=os.environ.get("ADMIN_PASSWORD", ""),
            log_level=os.environ.get("LOG_LEVEL", "INFO").upper(),
            ffmpeg=os.environ.get("FFMPEG_PATH", "ffmpeg"),
            ffprobe=os.environ.get("FFPROBE_PATH", "ffprobe"),
            seed=_bool("SEED_LIBRARY", True),
            builtin_ident=_bool("BUILTIN_IDENT", True),
            cookies_file=os.environ.get("YTDLP_COOKIES", ""),
            ytdlp_opts=opts,
            secret_key=os.environ.get("SECRET_KEY", ""),
            trust_proxy=os.environ.get("TRUST_PROXY", "auto").strip().lower(),
            cookie_secure=os.environ.get("COOKIE_SECURE", "auto").strip().lower(),
            session_hours=float(os.environ.get("SESSION_HOURS", "12")),
            login_max_attempts=int(os.environ.get("LOGIN_MAX_ATTEMPTS", "8")),
            login_window_minutes=float(os.environ.get("LOGIN_WINDOW_MINUTES", "15")),
            password_min_length=int(os.environ.get("PASSWORD_MIN_LENGTH", "10")),
            pixel_font=os.environ.get("PIXEL_FONT", ""),
        )

    def __post_init__(self) -> None:
        self.data_dir = Path(self.data_dir)
        if self.media_dir is None:
            self.media_dir = self.data_dir / "media"
        self.media_dir = Path(self.media_dir)

    def postgres_dsn(self) -> str:
        """The PostgreSQL connection string, or "" when SQLite is in use. DATABASE_URL wins; otherwise it is built
        from DB_HOST, DB_PORT, DB_NAME, DB_USER, DB_PASSWORD (or DB_PASSWORD_FILE) and DB_SSLMODE."""
        if self.database_url:
            return self.database_url
        if not self.db_host:
            return ""
        from psycopg.conninfo import make_conninfo
        extra = {"sslmode": self.db_sslmode} if self.db_sslmode else {}
        return make_conninfo(host=self.db_host, port=self.db_port, dbname=self.db_name, user=self.db_user,
                             password=self.db_password or None, **extra)

    def db_label(self) -> str:
        """Where the data lives, for logs and the control room: never includes a password."""
        dsn = self.postgres_dsn()
        if not dsn:
            return f"sqlite:{self.db_path}"
        from psycopg.conninfo import conninfo_to_dict
        d = conninfo_to_dict(dsn)
        return f"postgresql://{d.get('user', '')}@{d.get('host', 'localhost')}:{d.get('port', 5432)}/{d.get('dbname', '')}"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "kerrang.db"

    def ensure_dirs(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.media_dir.mkdir(parents=True, exist_ok=True)

    def have_ffmpeg(self) -> bool:
        return shutil.which(self.ffmpeg) is not None
