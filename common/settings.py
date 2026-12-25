"""Environment settings. Secrets live only in env / .env (never committed)."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")


def _env(name: str, default: str | None = None) -> str | None:
    val = os.environ.get(name)
    if val is None or val.strip() == "":
        return default
    return val.strip()


MIRROR_URL = "https://raw.githubusercontent.com/geetm-IB/market-snapshots/data/snapshot.json.gz"


def market_source() -> str:
    """'github' when MARKET_SOURCE=github (markets come from the GitHub job), else 'direct'."""
    return "github" if (_env("MARKET_SOURCE", "direct") or "").lower() == "github" else "direct"


@dataclass(frozen=True)
class Settings:
    sec_user_agent: str | None
    opendart_api_key: str | None
    news_repo_token: str | None
    news_repo_deploy_key_path: str | None
    news_repo_slug: str
    news_repo_local_path: Path | None
    news_repo_dir: Path
    gemini_api_key: str | None
    gemini_model: str
    base_currency: str
    db_path: Path
    log_level: str
    dash_host: str
    dash_port: int
    market_source: str = "direct"     # direct | github (MARKET_SOURCE): see collector/market_mirror.py
    market_mirror_url: str = MIRROR_URL

    @property
    def missing_optional(self) -> list[str]:
        out = []
        if not self.sec_user_agent:
            out.append("SEC_USER_AGENT")
        if not self.opendart_api_key:
            out.append("OPENDART_API_KEY")
        if not (self.news_repo_token or self.news_repo_deploy_key_path or self.news_repo_local_path):
            out.append("NEWS_REPO_TOKEN / NEWS_REPO_DEPLOY_KEY_PATH")
        if not self.gemini_api_key:
            out.append("GEMINI_API_KEY")
        return out


def load_settings() -> Settings:
    db = Path(_env("DB_PATH", "data/watchlist.db") or "data/watchlist.db")
    if not db.is_absolute():
        db = ROOT / db
    base = (_env("BASE_CURRENCY", "USD") or "USD").upper()
    if base not in ("USD", "EUR"):
        base = "USD"
    return Settings(
        sec_user_agent=_env("SEC_USER_AGENT"),
        opendart_api_key=_env("OPENDART_API_KEY"),
        news_repo_token=_env("NEWS_REPO_TOKEN"),
        news_repo_deploy_key_path=_env("NEWS_REPO_DEPLOY_KEY_PATH"),
        news_repo_slug=_env("NEWS_REPO_SLUG", "") or "",
        news_repo_local_path=Path(p) if (p := _env("NEWS_REPO_LOCAL_PATH")) else None,
        news_repo_dir=ROOT / "data" / "news_repo",
        gemini_api_key=_env("GEMINI_API_KEY"),
        gemini_model=_env("GEMINI_MODEL", "gemini-4-hydrogen") or "",
        base_currency=base,
        db_path=db,
        log_level=_env("LOG_LEVEL", "INFO") or "INFO",
        dash_host=_env("DASH_HOST", "127.0.0.1") or "127.0.0.1",
        dash_port=int(_env("DASH_PORT", "8050") or 8050),
        market_source=market_source(),
        market_mirror_url=_env("MARKET_MIRROR_URL", MIRROR_URL) or MIRROR_URL,
    )
