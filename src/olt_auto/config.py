"""Application configuration loaded from environment variables."""

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Runtime settings for OLT Auto."""

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_env: str = "development"
    app_host: str = "0.0.0.0"
    app_port: int = 8000
    timezone: str = "Asia/Dhaka"

    database_url: str = "sqlite:///./olt_auto.db"

    sync_cron_hour: int = 7
    sync_cron_minute: int = 0
    onu_lookup_cooldown_seconds: int = 30
    olt_max_concurrent_polls: int = 1
    olt_circuit_breaker_cooldown_seconds: int = 60
    olt_snmp_timeout_seconds: float = 3.0

    mikrotik_host: str = "192.168.88.1"
    mikrotik_port: int = 8728
    mikrotik_username: str = "admin"
    mikrotik_password: str = "changeme"
    mikrotik_use_ssl: bool = False
    mikrotik_timeout_seconds: float = 10.0

    olt_name: str = "cdata-epon-01"
    olt_brand: str = "cdata"
    olt_tech: str = "epon"
    olt_host: str = "192.168.100.10"
    olt_snmp_port: int = 161
    olt_snmp_community: str = "public"
    olt_snmp_version: str = "v2c"
    olt_telnet_port: int = 23
    olt_telnet_username: str = "admin"
    olt_telnet_password: str = "changeme"

    telegram_bot_token: str = ""
    telegram_admin_chat_id: int | None = None
    telegram_bulk_max_users: int = 20

    group_response_delay_enabled: bool = True
    group_delay_base_seconds: int = 55
    group_delay_per_extra_user_seconds: int = 30
    group_delay_max_seconds: int = 360
    group_delay_jitter_seconds: int = 10


settings = Settings()
