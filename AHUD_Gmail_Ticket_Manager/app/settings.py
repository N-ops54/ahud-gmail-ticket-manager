from pathlib import Path
from pydantic_settings import BaseSettings, SettingsConfigDict

BASE_DIR = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    app_name: str = "AHUD Gmail Ticket Manager"
    app_env: str = "development"
    app_api_key: str = "replace-me"
    ahud_api_base_url: str = "http://127.0.0.1:8001"
    database_url: str = "postgresql+psycopg://postgres:postgres@localhost:5432/ahud_email_tickets"
    ahud_prod_database_url: str = "postgresql+psycopg://hpl_user:hispostgres@localhost:5432/hpl_prod"
    gmail_user: str = ""
    gmail_query: str = "in:inbox newer_than:30d"
    gmail_lookback_days: int = 30
    gmail_max_results: int = 100
    gmail_credentials_file: str = "credentials.json"
    gmail_token_file: str = "token.json"
    gmail_sync_on_startup: bool = False
    gmail_sync_stale_minutes: int = 15
    dev_employees: str = "E001:Alex Rivera,E002:Noah Williams,E003:Daniel Kim"
    app_timezone: str = "Asia/Kolkata"
    cache_ttl_seconds: int = 30
   
    model_config = SettingsConfigDict(env_file=str(BASE_DIR / ".env"), extra="ignore")

settings = Settings()
