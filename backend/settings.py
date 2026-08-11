from pydantic_settings import BaseSettings, SettingsConfigDict
from pathlib import Path

# Абсолютный путь к .env (корень проекта)
_ENV_FILE = Path(__file__).resolve().parent.parent / ".env"


class Settings(BaseSettings):
    # Конфиг pydantic-settings
    model_config = SettingsConfigDict(
        env_file=str(_ENV_FILE) if _ENV_FILE.exists() else None,
        env_file_encoding="utf-8",
        extra="allow",
    )

    DATABASE_URL: str
    APP_TITLE: str = "СУРГИЛ · Оптимизация работы газовых скважин"

    # 📄 Титул отчёта «Периоды» (месторождение + подписант «УТВЕРЖДАЮ»)
    REPORT_FIELD_NAME: str = "Сургил"
    REPORT_SIGNATORY_NAME: str = "Верба А.Ю."
    REPORT_SIGNATORY_TITLE: str = "Главный инженер"
    # Английские варианты тех же полей — для report_lang="en". Пустое значение →
    # берётся русское (документ не ломается, непереведённое видно глазами).
    REPORT_FIELD_NAME_EN: str = "Surgil"
    REPORT_SIGNATORY_NAME_EN: str = "A.Yu. Verba"
    REPORT_SIGNATORY_TITLE_EN: str = "Chief Engineer"

# 🔐 Секретный ключ для сессий
    SECRET_KEY: str = "change_me_in_env"

    # 🔐 Логин/пароль администратора (или общего аккаунта)
    ADMIN_USERNAME: str = "admin"
    ADMIN_PASSWORD: str = "admin123"

    # ← Новые поля: учётка для обычного пользователя
    VIEW_USERNAME: str = "user"
    VIEW_PASSWORD: str = "userpass"


    # 🔐 Отдельный пароль на страницу «Дополнительная добыча» (/extra-production).
    # Нужен, чтобы дать доступ человеку без учётной записи (например куратору):
    # он вводит только этот пароль и видит ТОЛЬКО эту страницу.
    # Пустое значение → пускаем по ADMIN_PASSWORD. Задай своё в .env, чтобы не
    # передавать наружу админский пароль от всего дашборда.
    EXTRA_PRODUCTION_PASSWORD: str = ""

    MASTER_ADMIN_USERNAME: str = "admin"
    MASTER_ADMIN_PASSWORD: str = "admin123"   # ЗАДАЙ ЛЮБОЙ ПАРОЛЬ
    MASTER_ADMIN_EMAIL: str = "ua.nikitin@gmail.com"
    MASTER_ADMIN_FULL_NAME: str = "System Administrator"

    # === Notifications ===
    # Telegram
    TELEGRAM_BOT_TOKEN: str = ""
    TELEGRAM_DEFAULT_CHAT_ID: str = ""

    # Email (SMTP)
    SMTP_HOST: str = ""
    SMTP_PORT: int = 587
    SMTP_USER: str = ""
    SMTP_PASSWORD: str = ""
    EMAIL_FROM: str = ""

    # === Background Jobs ===
    # Секретный ключ для API автозадач (Render Cron -> HTTP endpoint)
    JOB_API_SECRET: str = "change_me_job_secret"

    # === Pressure staleness alert ===
    # Через сколько минут отсутствия новых данных слать алерт в Telegram
    PRESSURE_STALE_ALERT_MIN: int = 90
    # Минимальный интервал между повторными алертами (антиспам)
    PRESSURE_STALE_COOLDOWN_MIN: int = 180

settings = Settings()

