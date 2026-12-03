"""Configuration: environment settings (pydantic-settings) + YAML tunables (AppConfig)."""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path

import yaml
from pydantic import BaseModel, Field, ValidationError, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from blackbox.aliases import configure_service_aliases
from blackbox.iputils import Network, parse_trusted_networks

# ---------- YAML tunables ----------

class RetrievalConfig(BaseModel):
    top_k: int = 8
    candidate_pool: int = 30
    fusion_method: str = "rrf"
    fusion_k: int = 60
    dense_weight: float = 0.75
    sparse_weight: float = 0.25
    rerank: bool = False
    rerank_provider: str = "auto"
    rerank_candidates: int = 20
    rewrite_cap: int = 2
    retrieval_timeout_ms: int = 5000
    min_relevance_score: float | None = None
    collection_name: str = "blackbox_chunks"
    embedding_provider: str = "auto"
    # Which adapter serves the dense leg. `chroma` is the development adapter;
    # `qdrant` keeps vectors in the cluster.
    dense_backend: str = "chroma"
    # Optional shadow dense backend run alongside the primary for dual-read
    # comparison during a migration. None disables shadowing.
    shadow_dense_backend: str | None = None
    # Which adapter serves the sparse leg. `bm25` keeps the index in the pod's
    # memory and is the development adapter; `opensearch` keeps it in the cluster.
    sparse_backend: str = "bm25"

    @field_validator("top_k", "candidate_pool", "fusion_k", "rewrite_cap", "retrieval_timeout_ms")
    @classmethod
    def positive(cls, v):
        if v < 1:
            raise ValueError("must be >= 1")
        return v

    @field_validator("dense_weight", "sparse_weight")
    @classmethod
    def weight_range(cls, v):
        if not (0.0 <= v <= 1.0):
            raise ValueError("weight must be in [0,1]")
        return v

    @field_validator("min_relevance_score")
    @classmethod
    def score_range(cls, v):
        if v is not None and not (0.0 <= v <= 1.0):
            raise ValueError("min_relevance_score must be in [0,1]")
        return v

    @field_validator("fusion_method")
    @classmethod
    def fusion_method_known(cls, v):
        if v not in ("rrf", "weighted"):
            raise ValueError("fusion_method must be 'rrf' or 'weighted'")
        return v

    @field_validator("rerank_provider")
    @classmethod
    def rerank_provider_known(cls, v):
        if v not in ("auto", "cross_encoder", "lexical", "llm", "none"):
            raise ValueError("rerank_provider must be auto|cross_encoder|lexical|llm|none")
        return v

    @field_validator("sparse_backend")
    @classmethod
    def sparse_backend_known(cls, v):
        if v not in ("bm25", "opensearch"):
            raise ValueError("sparse_backend must be 'bm25' or 'opensearch'")
        return v

    @field_validator("dense_backend")
    @classmethod
    def dense_backend_known(cls, v):
        if v not in ("chroma", "qdrant"):
            raise ValueError("dense_backend must be 'chroma' or 'qdrant'")
        return v

    @field_validator("shadow_dense_backend")
    @classmethod
    def shadow_dense_backend_known(cls, v):
        if v is not None and v not in ("chroma", "qdrant"):
            raise ValueError("shadow_dense_backend must be None, 'chroma' or 'qdrant'")
        return v

    @model_validator(mode="after")
    def pool_covers_top_k(self):
        if self.candidate_pool < self.top_k:
            raise ValueError("candidate_pool must be >= top_k")
        return self


class GraphConfig(BaseModel):
    ground_check_min_overlap: float = 0.34
    direct_answers: bool = True
    # Opt-in: buffer provider token deltas during generation, then emit them only
    # after the ground check passes. Never streams unverified text.
    stream_tokens: bool = False

    @field_validator("ground_check_min_overlap")
    @classmethod
    def overlap_range(cls, v):
        if not (0.0 <= v <= 1.0):
            raise ValueError("ground_check_min_overlap must be in [0,1]")
        return v


class MemoryConfig(BaseModel):
    working_turns: int = 6
    summary_trigger_turns: int = 8
    summary_max_tokens: int = 600

    @field_validator("working_turns", "summary_trigger_turns", "summary_max_tokens")
    @classmethod
    def positive(cls, v):
        if v < 1:
            raise ValueError("must be >= 1")
        return v

    @model_validator(mode="after")
    def compression_can_trigger(self):
        # Compression only runs when the buffer exceeds the verbatim window.
        if self.summary_trigger_turns <= self.working_turns:
            raise ValueError("summary_trigger_turns must be greater than working_turns")
        return self


class BudgetConfig(BaseModel):
    system_prompt_tokens: int = 800
    entity_memory_tokens: int = 400
    summary_tokens: int = 600
    recent_turns_tokens: int = 1200
    retrieved_chunks_tokens: int = 2000
    output_headroom_tokens: int = 1024
    total_cap_tokens: int = 6024

    @field_validator(
        "system_prompt_tokens",
        "entity_memory_tokens",
        "summary_tokens",
        "recent_turns_tokens",
        "retrieved_chunks_tokens",
        "output_headroom_tokens",
        "total_cap_tokens",
    )
    @classmethod
    def non_negative(cls, v):
        if v < 0:
            raise ValueError("token budgets must be >= 0")
        return v


class GuardrailsConfig(BaseModel):
    max_message_chars: int = 4000
    max_request_bytes: int = 32768
    rate_limit_rps: int = 5
    max_llm_calls_per_turn: int = 6
    max_answer_tokens: int = 1024
    max_concurrent_turns_per_tenant: int = 8
    strict_injection_block: bool = False
    secret_scrub: bool = True

    @field_validator(
        "max_message_chars",
        "max_request_bytes",
        "rate_limit_rps",
        "max_llm_calls_per_turn",
        "max_answer_tokens",
        "max_concurrent_turns_per_tenant",
    )
    @classmethod
    def positive(cls, v):
        if v < 1:
            raise ValueError("must be >= 1")
        return v


class RedisConfig(BaseModel):
    enabled: bool = True
    timeout_ms: int = 200
    ttl_llm_response_s: int = 86400
    ttl_embedding_s: int = 604800
    ttl_retrieval_s: int = 60
    ttl_rerank_s: int = 300
    ttl_conversation_state_s: int = 3600
    ttl_idempotency_s: int = 3600

    @field_validator("timeout_ms")
    @classmethod
    def positive_timeout(cls, v):
        if v < 1:
            raise ValueError("timeout_ms must be >= 1")
        return v

    @field_validator(
        "ttl_llm_response_s",
        "ttl_embedding_s",
        "ttl_retrieval_s",
        "ttl_rerank_s",
        "ttl_conversation_state_s",
        "ttl_idempotency_s",
    )
    @classmethod
    def non_negative_ttl(cls, v):
        if v < 0:
            raise ValueError("ttl must be >= 0")
        return v


class IngestionConfig(BaseModel):
    # The only ingestion knob the pipeline reads today. Upload/corpus caps belong at
    # the ingress and in the request-body guardrail, not in an ignored config field.
    batch_size_chunks: int = 64


class ModelPrice(BaseModel):
    input_per_1m: float = 0.0
    output_per_1m: float = 0.0

    @field_validator("input_per_1m", "output_per_1m")
    @classmethod
    def non_negative_price(cls, v):
        if v < 0:
            raise ValueError("model prices must be >= 0")
        return v


class CostConfig(BaseModel):
    enabled: bool = True
    currency: str = "USD"
    # Prices are per million tokens. A model with no entry is reported as unpriced
    # rather than silently treated as free.
    models: dict[str, ModelPrice] = Field(default_factory=dict)

    @field_validator("currency")
    @classmethod
    def currency_non_empty(cls, v):
        if not v.strip():
            raise ValueError("currency must not be empty")
        return v.strip().upper()


class ServiceAliasConfig(BaseModel):
    # Canonical service name -> additional spellings. The built-in defaults cover the
    # seeded corpus; deployments can add their own services without a code change.
    groups: dict[str, list[str]] = Field(default_factory=dict)


class TemporalConfig(BaseModel):
    # Turn natural-language windows ("this quarter", "past 90 days") into retrieval
    # filters and a derived occurrence-count evidence chunk. Disable to keep retrieval
    # strictly date-agnostic.
    enabled: bool = True
    # How many months back the occurrence counter looks when the query names no window.
    default_lookback_months: int = 3
    # Cap the number of distinct incidents the derived evidence text will enumerate.
    max_occurrences: int = 20

    @field_validator("default_lookback_months", "max_occurrences")
    @classmethod
    def positive(cls, v):
        if v < 1:
            raise ValueError("must be >= 1")
        return v


class RegionConfig(BaseModel):
    # How long a tenant's home-region lookup is cached in-process. The DB stays
    # authoritative; the cache only avoids a query per request.
    resolver_cache_ttl_s: int = 60
    # Optional suffix so each region's retrieval index has a distinct name.
    region_suffix: bool = False

    @field_validator("resolver_cache_ttl_s")
    @classmethod
    def non_negative(cls, v):
        if v < 0:
            raise ValueError("must be >= 0")
        return v


class AppConfig(BaseModel):
    retrieval: RetrievalConfig = Field(default_factory=RetrievalConfig)
    service_aliases: ServiceAliasConfig = Field(default_factory=ServiceAliasConfig)
    temporal: TemporalConfig = Field(default_factory=TemporalConfig)
    region: RegionConfig = Field(default_factory=RegionConfig)
    cost: CostConfig = Field(default_factory=CostConfig)
    graph: GraphConfig = Field(default_factory=GraphConfig)
    memory: MemoryConfig = Field(default_factory=MemoryConfig)
    budget: BudgetConfig = Field(default_factory=BudgetConfig)
    guardrails: GuardrailsConfig = Field(default_factory=GuardrailsConfig)
    redis: RedisConfig = Field(default_factory=RedisConfig)
    ingestion: IngestionConfig = Field(default_factory=IngestionConfig)


def load_app_config(settings: Settings) -> AppConfig:
    path = Path(settings.config_path)
    if not path.exists():
        # try relative to package
        alt = Path(__file__).resolve().parent.parent / "config" / "config.yaml"
        if alt.exists():
            path = alt
        else:
            config = AppConfig()
            configure_service_aliases(config.service_aliases.groups)
            return config
    try:
        with path.open("r", encoding="utf-8") as f:
            raw = yaml.safe_load(f) or {}
    except yaml.YAMLError as e:
        raise ValueError(f"invalid config yaml: {e}") from e
    try:
        config = AppConfig(**raw)
    except ValidationError as e:
        raise ValueError(str(e)) from e
    configure_service_aliases(config.service_aliases.groups)
    return config


# ---------- Env settings ----------

class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore", populate_by_name=True
    )

    env: str = Field(default="dev", alias="ENV")
    log_level: str = Field(default="INFO", alias="LOG_LEVEL")
    llm_provider: str = Field(default="openai", alias="LLM_PROVIDER")
    openai_api_key: str | None = Field(default=None, alias="OPENAI_API_KEY")
    anthropic_api_key: str | None = Field(default=None, alias="ANTHROPIC_API_KEY")
    database_url: str | None = Field(default=None, alias="DATABASE_URL")
    # Optional read replica. Reads fall back to the writer when unset, and writes
    # always use DATABASE_URL.
    database_read_url: str | None = Field(default=None, alias="DATABASE_READ_URL")
    database_pool_size: int = Field(default=5, alias="DATABASE_POOL_SIZE")
    database_max_overflow: int = Field(default=10, alias="DATABASE_MAX_OVERFLOW")
    # An endpoint flip on failover leaves stale pooled connections; pre-ping replaces
    # them instead of surfacing the error to the request.
    database_pool_pre_ping: bool = Field(default=True, alias="DATABASE_POOL_PRE_PING")
    database_pool_recycle_s: int = Field(default=1800, alias="DATABASE_POOL_RECYCLE_S")

    # Region identity. `region` is where this instance runs; `default_home_region`
    # is the fallback for a tenant with no explicit mapping in `tenant_regions`.
    region: str = Field(default="local", alias="REGION")
    default_home_region: str = Field(default="local", alias="DEFAULT_HOME_REGION")
    # Enforce tenant-pinned writes: a request in a non-home region is rejected with
    # 421 rather than silently writing the wrong region's database.
    region_write_pinning: bool = Field(default=False, alias="REGION_WRITE_PINNING")
    # Set the `app.tenant_id` session GUC so the Postgres RLS policies can enforce
    # tenant isolation as a backstop. Postgres only; a no-op elsewhere.
    rls_enabled: bool = Field(default=False, alias="RLS_ENABLED")

    redis_url: str | None = Field(default=None, alias="REDIS_URL")
    chroma_persist_dir: str = Field(default="./data/chroma", alias="CHROMA_PERSIST_DIR")
    qdrant_url: str = Field(default="http://localhost:6333", alias="QDRANT_URL")
    qdrant_api_key: str | None = Field(default=None, alias="QDRANT_API_KEY")
    # A per-region cluster keeps the whole shard; replicas survive a node loss.
    qdrant_replication_factor: int = Field(default=1, alias="QDRANT_REPLICATION_FACTOR")
    qdrant_shard_number: int = Field(default=1, alias="QDRANT_SHARD_NUMBER")
    embedding_model: str = Field(default="text-embedding-3-small", alias="EMBEDDING_MODEL")
    embedding_provider_override: str | None = Field(
        default=None, alias="EMBEDDING_PROVIDER"
    )
    generation_model: str = Field(default="gpt-4o", alias="GENERATION_MODEL")
    grading_model: str = Field(default="gpt-4o-mini", alias="GRADING_MODEL")
    rewrite_model: str = Field(default="gpt-4o-mini", alias="REWRITE_MODEL")
    config_path: str = Field(default="blackbox/config/config.yaml", alias="CONFIG_PATH")
    cors_origins: str = Field(default="", alias="CORS_ORIGINS")
    llm_timeout_s: float = Field(default=30.0, alias="LLM_TIMEOUT_S")
    llm_max_retries: int = Field(default=2, alias="LLM_MAX_RETRIES")
    llm_max_concurrency: int = Field(default=8, alias="LLM_MAX_CONCURRENCY")
    llm_circuit_threshold: int = Field(default=5, alias="LLM_CIRCUIT_THRESHOLD")
    llm_circuit_reset_s: float = Field(default=30.0, alias="LLM_CIRCUIT_RESET_S")

    # Worker threads for the blocking parts of the request path (Chroma queries, BM25
    # scoring, SQLAlchemy reads). The default executor is `min(32, cpu_count + 4)`,
    # which silently ties concurrency to the machine size; this makes it explicit.
    max_worker_threads: int = Field(default=32, alias="MAX_WORKER_THREADS")

    # Authentication. Disabled by default only for local development; required in prod.
    auth_enabled: bool = Field(default=False, alias="AUTH_ENABLED")
    auth_jwt_secret: str | None = Field(default=None, alias="AUTH_JWT_SECRET")
    auth_jwks_url: str | None = Field(default=None, alias="AUTH_JWKS_URL")
    auth_jwt_issuer: str | None = Field(default=None, alias="AUTH_JWT_ISSUER")
    auth_jwt_audience: str | None = Field(default=None, alias="AUTH_JWT_AUDIENCE")
    auth_default_tenant: str = Field(default="default", alias="AUTH_DEFAULT_TENANT")

    # Trusted reverse proxies. `X-Forwarded-For` is only honoured when the request
    # arrives from one of these networks; anything else is client-controlled and is
    # ignored, so the rate limiter cannot be bypassed with a spoofed header.
    trusted_proxy_cidrs: str = Field(default="", alias="TRUSTED_PROXY_CIDRS")

    # OpenSearch, the sparse retrieval backend that scales past a single pod.
    opensearch_hosts: str = Field(default="", alias="OPENSEARCH_HOSTS")
    opensearch_index: str = Field(default="blackbox_chunks", alias="OPENSEARCH_INDEX")
    opensearch_username: str = Field(default="", alias="OPENSEARCH_USERNAME")
    opensearch_password: str = Field(default="", alias="OPENSEARCH_PASSWORD")
    opensearch_verify_certs: bool = Field(default=True, alias="OPENSEARCH_VERIFY_CERTS")
    # Replicas are per-region; a cross-region copy is a separate cluster, not a
    # replica. Zero is correct for a single-node development cluster.
    opensearch_replica_count: int = Field(default=0, alias="OPENSEARCH_REPLICA_COUNT")
    opensearch_shard_count: int = Field(default=1, alias="OPENSEARCH_SHARD_COUNT")
    # When set, reads go through this alias and writes build a versioned index behind
    # it, which is what makes a staged rebuild atomic.
    opensearch_alias: str | None = Field(default=None, alias="OPENSEARCH_ALIAS")

    # Cold storage for pruned conversation turns. `none` disables archiving;
    # `file` writes gzipped JSONL batches under TRACE_ARCHIVE_DIR; `s3` writes the
    # same objects to the bucket (the optional `archive` extra provides boto3).
    trace_archive_backend: str = Field(default="none", alias="TRACE_ARCHIVE_BACKEND")
    trace_archive_dir: str = Field(default="./data/traces", alias="TRACE_ARCHIVE_DIR")
    trace_archive_bucket: str = Field(default="", alias="TRACE_ARCHIVE_BUCKET")
    trace_archive_prefix: str = Field(default="traces", alias="TRACE_ARCHIVE_PREFIX")
    trace_archive_region: str | None = Field(default=None, alias="TRACE_ARCHIVE_REGION")

    # Optional distributed tracing. The instrumentation is always present; these
    # settings decide whether it resolves to a real OpenTelemetry tracer or a no-op.
    otel_enabled: bool = Field(default=False, alias="OTEL_ENABLED")
    otel_service_name: str = Field(default="blackbox-api", alias="OTEL_SERVICE_NAME")
    otel_exporter_otlp_endpoint: str = Field(
        default="http://localhost:4318", alias="OTEL_EXPORTER_OTLP_ENDPOINT"
    )
    otel_exporter_otlp_headers: str = Field(
        default="", alias="OTEL_EXPORTER_OTLP_HEADERS"
    )
    otel_exporter_timeout_s: float = Field(default=10.0, alias="OTEL_EXPORTER_TIMEOUT_S")
    otel_traces_sampler: str = Field(
        default="parentbased_traceidratio", alias="OTEL_TRACES_SAMPLER"
    )
    otel_traces_sampler_arg: float = Field(
        default=1.0, alias="OTEL_TRACES_SAMPLER_ARG"
    )
    # Probes and scrapes are frequent and uninteresting; tracing them would multiply
    # spans and exporter traffic without adding diagnostic value.
    otel_ignore_paths: str = Field(
        default="/health,/health/ready,/metrics", alias="OTEL_IGNORE_PATHS"
    )
    # Optional error tracking. Empty disables it; the SDK is an optional dependency.
    sentry_dsn: str | None = Field(default=None, alias="SENTRY_DSN")
    sentry_environment: str | None = Field(default=None, alias="SENTRY_ENVIRONMENT")
    sentry_traces_sample_rate: float = Field(
        default=0.0, alias="SENTRY_TRACES_SAMPLE_RATE"
    )
    # Global per-tenant LLM/token quotas. Disabled by default; enable in prod with a
    # shared Redis so every replica sees the same budget.
    tenant_quota_enabled: bool = Field(default=False, alias="TENANT_QUOTA_ENABLED")
    tenant_quota_tokens_per_day: int = Field(
        default=1000000, alias="TENANT_QUOTA_TOKENS_PER_DAY"
    )
    tenant_quota_llm_calls_per_day: int = Field(
        default=1000, alias="TENANT_QUOTA_LLM_CALLS_PER_DAY"
    )
    # Daily dollar budget per tenant. 0 disables it; prices come from `cost.models`.
    tenant_budget_usd_per_day: float = Field(
        default=0.0, alias="TENANT_BUDGET_USD_PER_DAY"
    )
    # Shared Redis backend failure policy. In prod, when Redis is configured and a
    # flag is not explicitly set, these default to strict (fail closed) to avoid
    # silent cost/abuse overrun during backend outages. Set explicitly to true only
    # when availability is more important than that risk.
    tenant_quota_fail_open: bool = Field(default=True, alias="TENANT_QUOTA_FAIL_OPEN")
    rate_limit_fail_open: bool = Field(default=True, alias="RATE_LIMIT_FAIL_OPEN")
    # Conservative preflight: reject a turn when the remaining daily quota cannot cover
    # its worst-case usage, and cap the turn to the headroom it was admitted with.
    # Turning this off restores the old check-before/record-after behaviour.
    quota_preflight_enabled: bool = Field(default=True, alias="QUOTA_PREFLIGHT_ENABLED")

    # Global per-tenant concurrency: a Redis counter shared by every replica. When
    # false (or Redis is unreachable) each pod enforces the limit locally.
    tenant_concurrency_global: bool = Field(
        default=True, alias="TENANT_CONCURRENCY_GLOBAL"
    )
    # Lease for a concurrency slot; a dead pod's slots expire after this.
    tenant_concurrency_lease_s: int = Field(
        default=300, alias="TENANT_CONCURRENCY_LEASE_S"
    )

    # Logging policy. PII redaction applies to log fields; query logging is off unless
    # explicitly chosen, and then hashed or redacted by default.
    pii_redaction_enabled: bool = Field(default=True, alias="PII_REDACTION_ENABLED")
    query_log_mode: str = Field(default="hash", alias="QUERY_LOG_MODE")

    @field_validator("llm_timeout_s")
    @classmethod
    def positive_timeout(cls, v):
        if v <= 0:
            raise ValueError("LLM_TIMEOUT_S must be > 0")
        return v

    @field_validator("llm_max_retries")
    @classmethod
    def non_negative_retries(cls, v):
        if v < 0:
            raise ValueError("LLM_MAX_RETRIES must be >= 0")
        return v

    @field_validator(
        "llm_max_concurrency",
        "llm_circuit_threshold",
        "tenant_quota_tokens_per_day",
        "tenant_quota_llm_calls_per_day",
    )
    @classmethod
    def positive_int(cls, v):
        if v < 1:
            raise ValueError("must be >= 1")
        return v

    @field_validator("max_worker_threads")
    @classmethod
    def positive_threads(cls, v):
        if v < 1:
            raise ValueError("MAX_WORKER_THREADS must be >= 1")
        return v

    @field_validator("region", "default_home_region")
    @classmethod
    def region_non_empty(cls, v):
        if not v.strip():
            raise ValueError("region identifiers must not be empty")
        return v.strip()

    @field_validator("database_pool_size", "database_max_overflow", "database_pool_recycle_s")
    @classmethod
    def non_negative_pool(cls, v):
        if v < 0:
            raise ValueError("database pool values must be >= 0")
        return v

    @field_validator("qdrant_replication_factor", "qdrant_shard_number")
    @classmethod
    def positive_qdrant_topology(cls, v):
        if v < 1:
            raise ValueError("qdrant topology values must be >= 1")
        return v

    @field_validator("opensearch_replica_count", "opensearch_shard_count")
    @classmethod
    def non_negative_opensearch_topology(cls, v):
        if v < 0:
            raise ValueError("opensearch topology values must be >= 0")
        return v

    @field_validator("tenant_budget_usd_per_day")
    @classmethod
    def non_negative_budget(cls, v):
        if v < 0:
            raise ValueError("TENANT_BUDGET_USD_PER_DAY must be >= 0")
        return v

    @field_validator("tenant_concurrency_lease_s")
    @classmethod
    def positive_lease(cls, v):
        if v < 1:
            raise ValueError("TENANT_CONCURRENCY_LEASE_S must be >= 1")
        return v

    @field_validator("query_log_mode")
    @classmethod
    def query_log_mode_known(cls, v):
        if v not in ("hash", "redact", "raw"):
            raise ValueError("QUERY_LOG_MODE must be hash|redact|raw")
        return v

    @field_validator("llm_circuit_reset_s")
    @classmethod
    def non_negative_reset(cls, v):
        if v < 0:
            raise ValueError("LLM_CIRCUIT_RESET_S must be >= 0")
        return v

    @field_validator("trace_archive_backend")
    @classmethod
    def trace_archive_backend_known(cls, v):
        if v not in ("none", "file", "s3"):
            raise ValueError("TRACE_ARCHIVE_BACKEND must be none|file|s3")
        return v

    @field_validator("otel_traces_sampler")
    @classmethod
    def otel_sampler_known(cls, v):
        if v not in ("always_on", "always_off", "traceidratio", "parentbased_traceidratio"):
            raise ValueError(
                "OTEL_TRACES_SAMPLER must be "
                "always_on|always_off|traceidratio|parentbased_traceidratio"
            )
        return v

    @field_validator("otel_traces_sampler_arg")
    @classmethod
    def otel_sampler_arg_range(cls, v):
        if not (0.0 <= v <= 1.0):
            raise ValueError("OTEL_TRACES_SAMPLER_ARG must be in [0,1]")
        return v

    @field_validator("otel_exporter_timeout_s")
    @classmethod
    def otel_timeout_positive(cls, v):
        if v <= 0:
            raise ValueError("OTEL_EXPORTER_TIMEOUT_S must be > 0")
        return v

    @field_validator("sentry_traces_sample_rate")
    @classmethod
    def sentry_sample_rate_range(cls, v):
        if not (0.0 <= v <= 1.0):
            raise ValueError("SENTRY_TRACES_SAMPLE_RATE must be in [0,1]")
        return v

    @model_validator(mode="after")
    def archive_bucket_required(self):
        if self.trace_archive_backend == "s3" and not self.trace_archive_bucket:
            raise ValueError("TRACE_ARCHIVE_BUCKET is required when TRACE_ARCHIVE_BACKEND=s3")
        return self

    @property
    def cors_origin_list(self) -> list[str]:
        return [origin.strip() for origin in self.cors_origins.split(",") if origin.strip()]

    @property
    def otel_ignore_path_list(self) -> list[str]:
        return [path.strip() for path in self.otel_ignore_paths.split(",") if path.strip()]

    @property
    def trusted_proxy_networks(self) -> list[Network]:
        """Parsed trusted proxy networks."""
        return parse_trusted_networks(self.trusted_proxy_cidrs.split(","))

    @model_validator(mode="after")
    def apply_prod_backend_policy(self):
        """Prod defaults to strict shared-backend failure for cost/abuse controls.

        Operators can still opt into availability by setting the flag explicitly.
        """
        if self.env == "prod" and self.redis_url:
            if "tenant_quota_fail_open" not in self.model_fields_set:
                self.tenant_quota_fail_open = False
            if "rate_limit_fail_open" not in self.model_fields_set:
                self.rate_limit_fail_open = False
        return self

    @model_validator(mode="after")
    def validate_provider_key(self):
        if self.env == "prod":
            if self.llm_provider == "openai" and not self.openai_api_key:
                raise ValueError("OPENAI_API_KEY required in prod")
            if self.llm_provider == "anthropic" and not self.anthropic_api_key:
                raise ValueError("ANTHROPIC_API_KEY required in prod")
            if "*" in self.cors_origin_list:
                raise ValueError("CORS_ORIGINS must not contain '*' in prod")
            if not self.auth_enabled:
                raise ValueError("AUTH_ENABLED must be true in prod")
        if self.auth_enabled and not (self.auth_jwt_secret or self.auth_jwks_url):
            raise ValueError(
                "AUTH_JWT_SECRET or AUTH_JWKS_URL is required when AUTH_ENABLED=true"
            )
        if (
            self.rls_enabled
            and self.env == "prod"
            and not (self.database_url or "").startswith("postgres")
        ):
            raise ValueError("RLS_ENABLED requires a Postgres DATABASE_URL")
        return self


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()


def get_config() -> AppConfig:
    return load_app_config(get_settings())
