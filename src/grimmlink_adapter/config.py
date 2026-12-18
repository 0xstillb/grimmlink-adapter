"""Configuration and environment settings for GrimmLink Adapter."""

from pathlib import Path

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Runtime configuration loaded from environment or .env file."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Server binding
    ADAPTER_HOST: str = Field(default="0.0.0.0", description="Host to bind the adapter server")
    ADAPTER_PORT: int = Field(default=8085, description="Port to bind the adapter server")

    # Optional trusted reader endpoints advertised at pairing, subject to device confirmation.
    READER_LAN_URL: str = ""
    READER_TAILSCALE_URL: str = ""

    # Upstream Official Grimmory
    GRIMMORY_BASE_URL: str = Field(
        default="http://localhost:6060",
        description="Base URL of unmodified Official Grimmory server",
    )
    GRIMMLINK_NATIVE_PROXY: bool = Field(
        default=False,
        description="Proxy MD5 GrimmLink book lookup directly to Official's native route",
    )
    GRIMMLINK_NATIVE_PROGRESS_PROXY: bool = Field(
        default=False,
        description="Return Official KOReader progress response without DTO translation",
    )
    GRIMMLINK_MINIMAL_IDENTITY_RESPONSE: bool = Field(
        default=False,
        description="Return only the identity field consumed by GrimmLink hash matching",
    )

    # Local SQLite Cache / Outbox DB
    SQLITE_DB_PATH: str = Field(
        default="data/grimmlink_adapter.db",
        description="Path to SQLite cache/outbox database file",
    )

    # Optional read-only Grimmory MariaDB identity lookup. The account must be
    # provisioned with SELECT-only grants outside this application.
    GRIMMORY_DB_ENABLED: bool = Field(
        default=False, description="Enable exact-hash lookup against Grimmory MariaDB"
    )
    GRIMMORY_DB_HOST: str | None = Field(default=None, description="MariaDB host on a restricted network")
    GRIMMORY_DB_PORT: int = Field(default=3306, description="MariaDB TCP port")
    GRIMMORY_DB_NAME: str = Field(default="grimmory", description="Grimmory MariaDB schema")
    GRIMMORY_DB_USER: str | None = Field(default=None, description="Dedicated SELECT-only account")
    GRIMMORY_DB_PASSWORD: SecretStr | None = Field(
        default=None, description="Password for the dedicated SELECT-only account"
    )
    GRIMMORY_DB_SSL_CA: str | None = Field(
        default=None, description="CA bundle to verify MariaDB TLS when using a remote network"
    )
    GRIMMORY_DB_CONNECT_TIMEOUT: float = Field(
        default=5.0, description="MariaDB connection timeout in seconds"
    )
    GRIMMORY_DB_QUERY_TIMEOUT: float = Field(
        default=15.0, description="MariaDB identity query timeout in seconds"
    )

    # Logging
    LOG_LEVEL: str = Field(default="INFO", description="Log level (DEBUG, INFO, WARNING, ERROR)")

    # Upstream HTTP Client options
    OFFICIAL_CLIENT_TOTAL_TIMEOUT: float = Field(
        default=25.0, gt=0, description="Shared upstream budget per API request, including retries (seconds)"
    )
    OFFICIAL_CLIENT_MAX_CONNECTIONS: int = Field(
        default=20, ge=1, description="Maximum shared upstream connections per server/TLS configuration"
    )
    SLOW_REQUEST_MS: float = Field(
        default=1000.0, ge=0, description="Log request timings at INFO above this threshold; otherwise DEBUG"
    )
    OFFICIAL_CLIENT_TIMEOUT: float = Field(
        default=15.0, description="HTTP client request timeout in seconds"
    )
    OFFICIAL_CLIENT_CONNECT_TIMEOUT: float = Field(
        default=5.0, description="HTTP client connect timeout in seconds"
    )
    OFFICIAL_CLIENT_MAX_RETRIES: int = Field(
        default=3, description="Maximum retry count for idempotent upstream requests"
    )
    OFFICIAL_CLIENT_BACKOFF_FACTOR: float = Field(
        default=0.5, description="Initial backoff multiplier in seconds for retryable errors"
    )
    OFFICIAL_CLIENT_VERIFY_SSL: bool = Field(
        default=True, description="Enforce SSL/TLS certificate verification"
    )
    OFFICIAL_CLIENT_CA_BUNDLE: str | None = Field(
        default=None,
        description="Path to custom CA certificate bundle for self-signed certificates",
    )

    # Shelf mutation and local cleanup safety
    SHELF_CLEANUP_ENABLED: bool = Field(
        default=False,
        description="Allow deletion of adapter-managed local files after verified shelf removal",
    )
    SHELF_MANAGED_FILE_ROOT: str | None = Field(
        default=None,
        description="Optional root directory that managed-file cleanup must remain inside",
    )

    # OPF Ingestion & Fallback options (Session 03A)
    METADATA_INGESTION_MODE: str = Field(
        default="api_preferred",
        description="Metadata ingestion mode: api_only, api_preferred, sidecar_only",
    )
    METADATA_FALLBACK: str = Field(
        default="sidecar",
        description="Metadata fallback strategy: sidecar or none",
    )
    METADATA_IMPORT_ROOTS: list[str] = Field(
        default_factory=list,
        description="JSON list of local directories the authenticated metadata UI may scan",
    )
    LOCAL_METADATA_MAX_SOURCE_BYTES: int = Field(
        default=2_097_152,
        description="Maximum size of an OPF or metadata sidecar accepted by the local UI",
    )
    METADATA_KEY_FILE: str | None = Field(default=None, description="Encryption key file; defaults beside SQLite. Persist and back up with the database.")
    METADATA_WORKER_ENABLED: bool = True
    METADATA_BATCH_SIZE: int = Field(default=20, ge=1, le=50)
    METADATA_BATCH_SECONDS: float = Field(default=5, ge=0.25, le=60)
    METADATA_CPU_TARGET_PERCENT: int = Field(default=50, ge=10, le=100)
    METADATA_MAX_BOOKS_PER_RUN: int = Field(default=50000, ge=1, le=1000000)

    # LAN service discovery for the local metadata UI.
    MDNS_ENABLED: bool = Field(default=True, description="Advertise the local UI over mDNS")
    MDNS_HOSTNAME: str = Field(default="grimmlink.local", description="Local UI mDNS host name")
    MDNS_SERVICE_NAME: str = Field(default="GrimmLink Adapter", description="Human-readable mDNS service name")
    MDNS_IPV4: str | None = Field(
        default=None,
        description="LAN IPv4 address to publish in mDNS; set this when running in a container",
    )

    # Migrations directory
    MIGRATIONS_DIR: str = Field(
        default="migrations",
        description="Path to SQL migrations directory",
    )

    @property
    def sqlite_db_path_resolved(self) -> Path:
        """Return resolved Path to the SQLite DB, ensuring parent directory exists."""
        p = Path(self.SQLITE_DB_PATH).resolve()
        p.parent.mkdir(parents=True, exist_ok=True)
        return p

    @property
    def migrations_dir_resolved(self) -> Path:
        """Resolve the migrations directory path reliably across local dev and containerized runs."""
        candidates = [
            Path(self.MIGRATIONS_DIR).resolve(),
            Path.cwd() / self.MIGRATIONS_DIR,
            Path("/app/migrations"),
            Path(__file__).resolve().parent.parent.parent.parent / "migrations",
            Path(__file__).resolve().parent.parent.parent / "migrations",
        ]
        if self.MIGRATIONS_DIR == "migrations":
            candidates.append(Path(__file__).resolve().parent / "migrations")
        for candidate in candidates:
            if candidate.exists() and candidate.is_dir():
                return candidate
        return Path(self.MIGRATIONS_DIR).resolve()


settings = Settings()
