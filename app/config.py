from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    # App
    app_env: str = "development"
    app_host: str = "0.0.0.0"
    app_port: int = 8000

    # Redis
    redis_url: str

    # Postgres
    database_url: str

    # Security
    secret_key: str

    # Rate limiting
    rate_limit_requests: int = 100
    rate_limit_window_seconds: int = 60

    # Bloom filter
    bloom_filter_capacity: int = 1_000_000
    bloom_filter_error_rate: float = 0.001

    # Abuse detection
    auth_failure_ip_threshold: int = 10
    auth_failure_user_threshold: int = 20
    auth_failure_window_seconds: int = 300
    scraping_entropy_threshold: float = 0.5
    scraping_sample_size: int = 20

    # v2 detection (Stage 4). "v1" keeps the entropy detector for comparison;
    # the eval baseline forces it. Score weights, thresholds and modes live in
    # the versioned rule set, not here.
    abuse_engine: str = "v2"  # v1 | v2
    # v1's per-IP / per-username failure check on /auth/login. The per-username
    # half lets an attacker lock a victim out by failing on purpose.
    legacy_login_check: bool = True
    rules_poll_interval_seconds: float = 2.0
    breach_check_enabled: bool = True
    breach_check_url: str = "https://api.pwnedpasswords.com/range/"
    breach_check_timeout_seconds: float = 0.5

    # Leased budgets (v2). Policies per subject come later; these are defaults.
    budget_window_seconds: int = 3600
    budget_default_limit_tokens: int = 100_000
    budget_lease_ttl_seconds: float = 120.0
    budget_default_output_tokens: int = 256  # when the client sets no max_tokens
    budget_ceiling_grace_tokens: int = 0
    budget_stream_cut_enabled: bool = True  # off only to measure its effect
    budget_tokenizer: str = "tiktoken"  # tiktoken | chars | words (mock only)

    # LLM upstream (v2). Compose points this at the mock LLM.
    llm_upstream_url: str = "http://localhost:8100"
    llm_upstream_api_key: str = ""
    llm_upstream_read_timeout_seconds: float = 60.0

    # MCP lane (v2). Per-tool quotas are JSON, e.g. {"generate_report": 10};
    # they move into the versioned rule set in Stage 4.
    mcp_upstream_url: str = "http://localhost:8200"
    mcp_upstream_path: str = "/mcp"
    mcp_upstream_api_key: str = ""
    mcp_tool_quota_default: int = 120
    mcp_tool_quotas: str = "{}"
    mcp_tool_quota_window_seconds: int = 60
    # Identical (tool, arguments) calls allowed per window. Per-tool JSON
    # overrides the default: tight for costly tools, loose for cheap reads
    # (Stage 3 run: one global value either misses loops or stops normal agents).
    mcp_loop_threshold: int = 10
    mcp_loop_thresholds: str = "{}"
    mcp_loop_window_seconds: int = 60

    # Proxies whose X-Forwarded-For is trusted (comma-separated IPs/CIDRs).
    # Empty = trust none, i.e. use the socket peer (v1 behaviour).
    trusted_proxies: str = ""

    # Shadow mode
    shadow_mode_enabled: bool = True
    shadow_mode_redis_key: str = "config:shadow_mode_enabled"

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
    )


@lru_cache
def get_settings() -> Settings:
    return Settings()
