"""Environment configuration for Market Radar."""

from dataclasses import dataclass
import os
from pathlib import Path
import secrets


@dataclass
class Config:
    data_dir: Path = Path("data")
    host: str = "0.0.0.0"
    port: int = 8088
    admin_password: str = ""
    session_secret: str = ""
    poll_interval_seconds: int = 60
    default_bark_url: str = ""
    timezone_offset_hours: int = 8
    cn_data_source: str = "auto"  # "auto" | "tencent" | "eastmoney"
    cn_http_proxy: str = ""  # optional HTTP proxy used ONLY for eastmoney/tiantian domains
    llm_base_url: str = ""
    llm_api_key: str = ""
    llm_model: str = ""

    def __post_init__(self):
        self.data_dir = Path(self.data_dir)
        self.poll_interval_seconds = max(15, int(self.poll_interval_seconds))
        src = (self.cn_data_source or "auto").strip().lower()
        self.cn_data_source = src if src in ("auto", "tencent", "eastmoney") else "auto"
        self.cn_http_proxy = (self.cn_http_proxy or "").strip()
        self.llm_base_url = (self.llm_base_url or "").strip().rstrip("/")
        self.llm_api_key = (self.llm_api_key or "").strip()
        self.llm_model = (self.llm_model or "").strip()
        if not self.session_secret:
            self.session_secret = self._load_or_create_secret()

    def _load_or_create_secret(self) -> str:
        try:
            self.data_dir.mkdir(parents=True, exist_ok=True)
            secret_file = self.data_dir / ".session_secret"
            if secret_file.is_file():
                val = secret_file.read_text().strip()
                if len(val) >= 32:
                    return val
            val = secrets.token_hex(32)
            secret_file.write_text(val + "\n")
            try:
                os.chmod(secret_file, 0o600)
            except OSError:
                pass
            return val
        except OSError:
            return secrets.token_hex(32)

    @classmethod
    def from_env(cls) -> "Config":
        return cls(
            data_dir=Path(os.environ.get("DATA_DIR", "data")),
            host=os.environ.get("HOST", "0.0.0.0"),
            port=int(os.environ.get("PORT", "8088")),
            admin_password=os.environ.get("ADMIN_PASSWORD", "").strip(),
            session_secret=os.environ.get("SESSION_SECRET", "").strip(),
            poll_interval_seconds=int(os.environ.get("POLL_INTERVAL_SECONDS", "60")),
            default_bark_url=os.environ.get("BARK_URL", "").strip(),
            timezone_offset_hours=int(os.environ.get("TZ_OFFSET_HOURS", "8")),
            cn_data_source=os.environ.get("CN_DATA_SOURCE", "auto").strip(),
            cn_http_proxy=os.environ.get("CN_HTTP_PROXY", "").strip(),
            llm_base_url=os.environ.get("LLM_BASE_URL", "").strip(),
            llm_api_key=os.environ.get("LLM_API_KEY", "").strip(),
            llm_model=os.environ.get("LLM_MODEL", "").strip(),
        )
