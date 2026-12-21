from pydantic_settings import BaseSettings, SettingsConfigDict

class Settings(BaseSettings):
    app_name: str = "AHUD Gmail Ticket Manager"
    app_env: str = "development"
    app_api_key: str = "replace-me"
    database_url: str = "postgresql+psycopg://postgres:postgres@localhost:5432/ahud_email_tickets"
    ahud_prod_database_url: str = "postgresql+psycopg://hpl_user:hispostgres@localhost:5432/hpl_prod"
    gmail_user: str = ""
    gmail_query: str = "in:inbox newer_than:30d"
    gmail_lookback_days: int = 30
    gmail_max_results: int = 100
    gmail_credentials_file: str = "credentials.json"
    gmail_token_file: str = "token.json"
    gmail_sync_on_startup: bool = False
    dev_employees: str = "E001:Alex Rivera,E002:Noah Williams,E003:Daniel Kim"
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

settings = Settings()
