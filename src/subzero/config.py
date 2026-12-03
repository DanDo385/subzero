"""Runtime configuration.

Everything is environment-driven; nothing secret is ever read from a file
inside the repository. See `.env.example` for the full annotated list.
"""

from __future__ import annotations

import json
import os
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import parse_qs, urlsplit

from pydantic import AnyHttpUrl, Field, SecretStr, field_validator
from pydantic_settings import (
    BaseSettings,
    NoDecode,
    SettingsConfigDict,
)

#: Settings are read as SUBZERO_<NAME>. They were PC_<NAME> before the rename,
#: and that prefix is no longer honoured: a variable the process silently
#: ignores is how a server comes up with the wrong configuration. Anything still
#: set under the old name is reported by `subzero check` and refused at startup,
#: so the cutover fails loudly on a machine nobody is watching.
ENV_PREFIX = "SUBZERO_"
LEGACY_ENV_PREFIX = "PC_"
ENV_FILES = (".env", ".env.local")


def legacy_env_names() -> list[str]:
    """PC_ variables still set in the environment, which are no longer read."""
    return sorted(name for name in os.environ if name.startswith(LEGACY_ENV_PREFIX))


AuthMode = Literal["google", "github", "jwt", "static", "none"]
StorageBackend = Literal["supabase", "local"]
EmbeddingProvider = Literal["none", "openai", "gemini"]

#: Fixed by the `VECTOR(1536)` columns in migration 0002. Changing this
#: requires a migration; the value is exported so code can assert on it.
EMBEDDING_DIM = 1536


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        # .env.local is where your own settings go; it overrides .env.
        env_file=ENV_FILES,
        env_file_encoding="utf-8",
        extra="ignore",
        env_prefix=ENV_PREFIX,
    )

    # ----------------------------------------------------------- deployment
    environment: Literal["dev", "staging", "prod"] = "dev"
    log_level: str = "INFO"
    host: str = "0.0.0.0"  # noqa: S104 - container binds all interfaces by design
    port: int = 8080

    #: Public origin of this service, e.g. https://context.example.com.
    #: Used for OAuth metadata, the RFC 8707 resource identifier and audience
    #: validation, so it MUST match what clients actually dial.
    base_url: AnyHttpUrl = Field(default=AnyHttpUrl("http://localhost:8080"))

    #: Optional high-entropy path segment, e.g. "a7f3...". The MCP endpoint
    #: becomes /mcp/<server_id>. This is defence in depth ONLY - it is not
    #: authentication and the server behaves identically without it.
    server_id: str = ""

    #: Hostnames the server will answer on (DNS-rebinding protection).
    allowed_hosts: Annotated[list[str], NoDecode] = Field(default_factory=list)
    #: Behind Tailscale Funnel (a Mac made public), internet requests reach
    #: only the MCP endpoint, OAuth sign-in and /healthz. The browser
    #: extension, agent, bridge and worker APIs answer only on the tailnet.
    #: Funnel marks each internet request, so this has no effect elsewhere.
    funnel_mcp_only: bool = True

    #: Optional read-only source for shared agent guidance. Local edits are
    #: visible on the next read. The cloud source reads a published Git ref.
    dotfiles_root: Path | None = None
    dotfiles_github_repo: str = Field(
        default="", pattern=r"^(?:[A-Za-z0-9-]+/[A-Za-z0-9_][A-Za-z0-9_.-]*)?$"
    )
    dotfiles_github_ref: str = "main"
    dotfiles_github_token: SecretStr = SecretStr("")
    #: How long a GitHub read is reused. Local checkouts are always read fresh.
    dotfiles_cache_seconds: int = Field(default=60, ge=0)

    # ------------------------------------------------------------- database
    database_url: SecretStr = SecretStr("")
    db_pool_min_size: int = 1
    db_pool_max_size: int = 10
    db_statement_timeout_ms: int = 15_000

    # ------------------------------------------------------------------ auth
    auth_mode: AuthMode = "google"

    #: The only identities allowed in. Matched against the token's email and
    #: subject claims. An empty list in a non-dev environment is refused at
    #: startup rather than silently letting the world in.
    allowed_subjects: Annotated[list[str], NoDecode] = Field(default_factory=list)

    oauth_client_id: str = ""
    oauth_client_secret: SecretStr = SecretStr("")
    #: Secret used to sign the tokens this server hands to MCP clients.
    oauth_signing_key: SecretStr = SecretStr("")

    #: External-IdP mode (auth_mode="jwt"): tokens are verified against this
    #: JWKS and their `scope` claim is authoritative for capability scopes.
    jwt_jwks_uri: str = ""
    jwt_issuer: str = ""
    jwt_audience: str = ""

    #: auth_mode="static": dev/test only. Maps bearer token -> principal.
    static_tokens: Annotated[dict[str, str], NoDecode] = Field(default_factory=dict)

    #: Capability scopes granted per OAuth client: by exact client id, by app
    #: (chatgpt, claude, gemini or grok, recognised from the client's redirect
    #: URIs), or "*" for everything else.
    #: e.g. {"chatgpt": ["context:read", "memory:read"], "*": ["*"]}
    #: See subzero/auth/scopes.py for the vocabulary.
    client_scope_policy: Annotated[dict[str, list[str]], NoDecode] = Field(default_factory=dict)

    #: Extra redirect URI patterns an OAuth client may register, on top of the
    #: built-in ChatGPT, Claude, Gemini and Grok callbacks and loopback (see
    #: subzero/auth/clients.py). e.g. https://vscode.dev/redirect
    allowed_redirect_uris: Annotated[list[str], NoDecode] = Field(default_factory=list)

    #: Shared secret the local Obsidian worker uses on /worker/*. Separate
    #: from MCP auth: the worker is our own code, not a model.
    worker_api_key: SecretStr = SecretStr("")

    #: Capability token used only by the CLI coding harness to create bridge
    #: sessions and append messages. It is deliberately separate from both
    #: browser device tokens and the local worker key.
    harness_api_key: SecretStr = SecretStr("")

    rate_limit_per_minute: int = 120
    rate_limit_burst: int = 40

    # --------------------------------------------------------------- storage
    storage_backend: StorageBackend = "supabase"
    supabase_url: str = ""
    supabase_service_key: SecretStr = SecretStr("")
    supabase_bucket: str = "subzero"
    #: Cold-storage bucket for original provider export archives. Never served.
    supabase_archive_bucket: str = "subzero-archives"
    local_storage_root: str = ".data/storage"

    signed_url_ttl_seconds: int = 900
    signed_url_ttl_sensitive_seconds: int = 120
    max_artifact_file_bytes: int = 100 * 1024 * 1024
    max_bundle_files: int = 500
    max_bundle_bytes: int = 200 * 1024 * 1024
    #: Archive-bomb guards for provider export ZIPs.
    max_archive_entries: int = 50_000
    max_archive_uncompressed_bytes: int = 4 * 1024 * 1024 * 1024
    max_archive_compression_ratio: int = 200

    # ------------------------------------------------------------ classifier
    classifier: Literal["jev", "rules"] = "jev"
    typesafe_api_key: SecretStr = SecretStr("")
    jev_model: str = "jev-latest"
    jev_timeout_seconds: float = 12.0
    jev_max_retries: int = 2
    #: Jev accepts 64k tokens per request (32k for state + longest question).
    #: We budget conservatively in characters.
    jev_max_state_chars: int = 48_000
    jev_max_project_candidates: int = 40
    #: Homes and concepts offered to Jev for a session that names none.
    #: Bounded like projects: a long list makes the Choice worse, and an object
    #: whose home is not offered lands untagged rather than misfiled.
    jev_max_home_candidates: int = 12
    jev_max_concept_candidates: int = 15

    auto_route_confidence: float = 0.85
    review_confidence: float = 0.55
    #: Historical bulk imports promote far more conservatively than live work.
    import_auto_route_confidence: float = 0.93
    import_promote_to_vault: bool = False
    #: Sensitivity every imported conversation starts at. The deterministic
    #: screen (importers/sensitivity.py) can only raise it. Set to
    #: highly_sensitive to keep an entire backfill inside the process.
    import_default_sensitivity: Literal["normal", "private", "highly_sensitive"] = "normal"
    import_sensitivity_screen: bool = True
    #: Conversations classified at once during an import or reclassification.
    import_concurrency: int = 4
    #: Reuse a stored Jev answer when the exact same state, candidates,
    #: question set and model were classified before. Makes re-runs
    #: deterministic and free.
    classification_cache: bool = True

    # ------------------------------------------------------------ extraction
    #: Pass 2 of the historical backfill: a frontier model reads the full
    #: transcript of conversations Jev marked for deep extraction.
    extraction_provider: Literal["anthropic", "none"] = "none"
    anthropic_api_key: SecretStr = SecretStr("")
    extraction_model: str = "claude-opus-5-5"
    extraction_max_transcript_chars: int = 120_000
    extraction_concurrency: int = 3
    #: Minimum pass-1 deep_extraction probability for a conversation to be a
    #: pass-2 candidate. Candidates are then ranked by importance.
    extraction_min_probability: float = 0.6

    # ------------------------------------------------------------ embeddings
    embedding_provider: EmbeddingProvider = "none"
    #: Empty means the provider's own default (text-embedding-3-small for
    #: openai, gemini-embedding-001 for gemini).
    embedding_model: str = ""
    openai_api_key: SecretStr = SecretStr("")
    gemini_api_key: SecretStr = SecretStr("")
    #: Sensitivity levels that must never be sent to an external embedding or
    #: classification API.
    no_external_sensitivity: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: ["highly_sensitive"]
    )
    #: Background embedding of stored messages (server process only, and only
    #: when an embedding provider is configured). Every this many seconds it
    #: embeds up to batch_size * max_batches messages without a vector, newest
    #: first. 0 turns the loop off (`subzero embed-backfill` still works).
    embedding_refresh_seconds: int = Field(default=120, ge=0)
    embedding_batch_size: int = Field(default=64, ge=1, le=256)
    embedding_max_batches: int = Field(default=4, ge=1, le=100)
    #: context_bootstrap adds a "semantic" layer (nearest past messages to the
    #: query) when embeddings are on. One embedding call per bootstrap.
    semantic_bootstrap: bool = True

    # ------------------------------------------------- background classification
    #: Pass-1 classification (Jev) of conversations the browser extension
    #: saves. Every this many seconds the server classifies up to
    #: auto_classify_batch conversations that were never classified. 0 (the
    #: default) leaves it off: turn it on in exactly one long-running server
    #: (not in serverless instances, which would each repeat the work).
    auto_classify_seconds: int = Field(default=0, ge=0)
    auto_classify_batch: int = Field(default=10, ge=1, le=200)

    # ------------------------------------------------ gemini drive digest
    #: For assistants that cannot connect (Gemini without custom apps): a
    #: weekly digest pushed to one Google Doc that a Gemini Gem reads.
    #: A "Desktop app" OAuth client with only the drive.file scope.
    google_drive_client_id: str = ""
    google_drive_client_secret: SecretStr = SecretStr("")
    #: Written by `subzero gemini-sync authorize`.
    google_drive_refresh_token: SecretStr = SecretStr("")
    gemini_digest_doc_name: str = "Subzero (for Gemini)"
    #: Optional: the Doc to update. Otherwise remembered in .data/gemini-sync.json.
    gemini_digest_doc_id: str = ""
    gemini_digest_days: int = 14

    # ------------------------------------------------------------- AgentMail
    agentmail_api_key: SecretStr = SecretStr("")
    agentmail_inbox_id: str = ""

    # ---------------------------------------------------------------- honcho
    #: Memory lab Honcho layer (subzero memory-lab honcho-sync). Empty
    #: workspace turns it off. Use the same workspace and peer as any agent
    #: that already talks to Honcho, so both feed one model of the person.
    honcho_api_key: SecretStr = SecretStr("")
    honcho_workspace: str = ""
    honcho_peer: str = ""
    honcho_base_url: str = ""

    # -------------------------------------------------------------- obsidian
    obsidian_enabled: bool = True
    obsidian_mirror_max_mb: float = 5.0
    obsidian_vault_roots: Annotated[dict[str, str], NoDecode] = Field(
        default_factory=lambda: {
            "inbox": "00-Inbox",
            "daily": "10-Daily",
            "project": "20-Projects",
            "research": "30-Research",
            "wiki": "40-Wiki",
            "concept": "50-Concepts",
            "resource": "60-Resources",
            "atlas": "70-Atlas",
            "shared": "80-Shared",
            "profile": "85-Profiles",
            "system": "90-System",
            "archive": "99-Archive",
            "area": "25-Areas",
            "permanent": "Permanent",
            "experiments": "Experiments",
        }
    )

    # ------------------------------------------------------------------ agents
    #: Directories a caller-supplied `worktree` resolves against for exec jobs
    #: (the agent_run / agent_open MCP tools and dispatch). Comma-separated or
    #: a JSON list; `~` is expanded. A relative shape is tried against each
    #: root and the first that exists wins (see agents/exec_paths.py), so with
    #: the defaults a bare "repo" finds ~/Code/repo and "repo/slug" finds
    #: ~/Code/worktrees/repo/slug. The server resolves; the runner on the
    #: machine re-validates before it executes anything, because the two do
    #: not trust each other's checks.
    exec_roots: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: ["~/Code", "~/Code/worktrees"]
    )

    #: ``auto`` starts a shell only when this process is on macOS (the
    #: connector's server on the Mac). ``local`` forces it. ``off`` never
    #: starts one. A non-Mac process refuses; it does not open a shell endpoint.
    cli_runner: Literal["auto", "local", "off"] = "auto"
    #: ``tmux -L`` name. A private server, not the user's default tmux socket.
    cli_runner_socket: str = "subzero-cli"
    #: How long ``run_cli_on_mbp`` waits before returning a still-running job id.
    cli_runner_sync_wait_s: float = 8.0
    #: Tail kept from each of stdout and stderr. The rest is not returned.
    cli_runner_output_chars: int = 16 * 1024
    #: Empty uses ``$XDG_STATE_HOME/subzero/cli-runner``.
    cli_runner_state_dir: str = ""
    #: Machine whose runner claims queued CLI jobs when this process is not
    #: the Mac host. Matches agent_sessions.machine from the paired client.
    cli_machine: str = "mbp"
    #: How long a queued ``run_cli_on_mbp`` waits for the machine's runner
    #: before returning the job id for ``cli_job_on_mbp``.
    cli_queue_wait_s: float = 20.0

    # ------------------------------------------------------------ retrieval
    default_token_budget: int = 2500
    context_search_default_limit: int = 10
    #: Cosine distance below which two memories are treated as the same claim.
    memory_dedup_distance: float = 0.08

    @field_validator(
        "allowed_subjects",
        "allowed_hosts",
        "allowed_redirect_uris",
        "no_external_sensitivity",
        "exec_roots",
        mode="before",
    )
    @classmethod
    def _split_csv(cls, v: object) -> object:
        """Accept both JSON arrays and plain comma-separated env values."""
        if isinstance(v, str):
            v = v.strip()
            if not v:
                return []
            if v.startswith("["):
                return json.loads(v)
            return [part.strip() for part in v.split(",") if part.strip()]
        return v

    @field_validator("static_tokens", "client_scope_policy", "obsidian_vault_roots", mode="before")
    @classmethod
    def _parse_json_map(cls, v: object) -> object:
        if isinstance(v, str):
            v = v.strip()
            return json.loads(v) if v else {}
        return v

    @property
    def is_prod(self) -> bool:
        return self.environment == "prod"

    @property
    def mcp_path(self) -> str:
        """Path the MCP endpoint is served at."""
        return f"/mcp/{self.server_id}" if self.server_id else "/mcp"

    @property
    def resource_url(self) -> str:
        """RFC 8707 canonical resource identifier for this MCP server."""
        return f"{str(self.base_url).rstrip('/')}{self.mcp_path}"

    def database_target(self) -> str:
        """Where the database is, without credentials: ``name on host``.

        Shown wherever it matters which database a command writes to (pairing
        codes, for one, only work on the server that shares that database).
        """
        raw = self.database_url.get_secret_value()
        if not raw:
            return "(no database configured)"
        parsed = urlsplit(raw)
        name = parsed.path.lstrip("/") or "(default database)"
        host = parsed.hostname or parse_qs(parsed.query).get("host", [""])[0]
        if not host or host.startswith("/"):
            host = f"this computer ({host})" if host else "this computer"
        elif parsed.port:
            host = f"{host}:{parsed.port}"
        return f"{name} on {host}"

    def validate_startup(self) -> list[str]:
        """Refuse to boot into an unsafe configuration.

        Returns a list of fatal problems; an empty list means OK. Kept as a
        return value rather than raising so the CLI can print all of them at
        once instead of one per run.
        """
        problems: list[str] = []

        if not self.database_url.get_secret_value():
            problems.append("SUBZERO_DATABASE_URL is required.")

        if self.auth_mode == "none":
            if self.is_prod:
                problems.append(
                    "SUBZERO_AUTH_MODE=none exposes every tool unauthenticated and is "
                    "refused when SUBZERO_ENVIRONMENT=prod."
                )
        elif self.auth_mode == "static":
            if self.is_prod:
                problems.append(
                    "SUBZERO_AUTH_MODE=static is refused when SUBZERO_ENVIRONMENT=prod."
                )
            if not self.static_tokens:
                problems.append("SUBZERO_AUTH_MODE=static requires SUBZERO_STATIC_TOKENS.")
        elif self.auth_mode in ("google", "github"):
            if not self.oauth_client_id or not self.oauth_client_secret.get_secret_value():
                problems.append(
                    f"SUBZERO_AUTH_MODE={self.auth_mode} requires SUBZERO_OAUTH_CLIENT_ID and "
                    "SUBZERO_OAUTH_CLIENT_SECRET."
                )
            if not self.allowed_subjects:
                problems.append(
                    "SUBZERO_ALLOWED_SUBJECTS must list the account(s) allowed to use this "
                    "server. Without it any account at the identity provider could "
                    "read your entire history."
                )
        elif self.auth_mode == "jwt" and not self.jwt_jwks_uri:
            problems.append("SUBZERO_AUTH_MODE=jwt requires SUBZERO_JWT_JWKS_URI.")

        if self.is_prod and str(self.base_url).startswith("http://"):
            problems.append("SUBZERO_BASE_URL must be https:// in production.")

        if self.storage_backend == "supabase" and not self.supabase_url:
            problems.append("SUBZERO_STORAGE_BACKEND=supabase requires SUBZERO_SUPABASE_URL.")

        if self.classifier == "jev" and not self.typesafe_api_key.get_secret_value():
            problems.append(
                "SUBZERO_CLASSIFIER=jev requires SUBZERO_TYPESAFE_API_KEY (or set "
                "SUBZERO_CLASSIFIER=rules to run deterministic classification only)."
            )

        if (
            self.extraction_provider == "anthropic"
            and not self.anthropic_api_key.get_secret_value()
        ):
            problems.append(
                "SUBZERO_EXTRACTION_PROVIDER=anthropic requires SUBZERO_ANTHROPIC_API_KEY."
            )

        if not 0.0 < self.review_confidence <= self.auto_route_confidence <= 1.0:
            problems.append(
                "Require 0 < SUBZERO_REVIEW_CONFIDENCE <= SUBZERO_AUTO_ROUTE_CONFIDENCE <= 1."
            )

        for root in self.exec_roots:
            expanded = Path(str(root).strip()).expanduser()
            if not str(root).strip() or not expanded.is_absolute():
                problems.append(
                    "SUBZERO_EXEC_ROOTS entries must be absolute directories "
                    f"('~' is fine): {root!r}."
                )

        socket_name = self.cli_runner_socket
        if (
            not socket_name
            or len(socket_name) > 64
            or any(not (ch.isalnum() or ch in "_-") for ch in socket_name)
        ):
            problems.append(
                "SUBZERO_CLI_RUNNER_SOCKET must be 1-64 characters of letters, digits, '_' or '-'."
            )

        legacy = legacy_env_names()
        if legacy:
            problems.append(
                "PC_ environment variables are no longer read: "
                + ", ".join(legacy)
                + ". Rename each one to the SUBZERO_ prefix."
            )

        return problems


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()


SettingsDep = Annotated[Settings, "settings"]
