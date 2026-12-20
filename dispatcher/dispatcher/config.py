import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Config:
    database_url: str
    webhook_url: str
    webhook_secret: str
    poll_s: float = 1.0
    backoff_base_s: float = 1.0
    backoff_cap_s: float = 30.0
    http_timeout_s: float = 5.0

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> "Config":
        e = os.environ if env is None else env
        missing = [k for k in ("DATABASE_URL", "WEBHOOK_URL", "WEBHOOK_SECRET") if not e.get(k)]
        if missing:
            raise SystemExit(f"missing required env: {', '.join(missing)}")
        return cls(
            database_url=e["DATABASE_URL"],
            webhook_url=e["WEBHOOK_URL"],
            webhook_secret=e["WEBHOOK_SECRET"],
            poll_s=float(e.get("POLL_S", "1")),
            backoff_base_s=float(e.get("BACKOFF_BASE_S", "1")),
            backoff_cap_s=float(e.get("BACKOFF_CAP_S", "30")),
        )
