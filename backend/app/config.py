import os


class Settings:
    database_url = os.getenv(
        "DATABASE_URL",
        "postgresql+psycopg://ccdev:ccdev@127.0.0.1:5432/dining_platform",
    )
    # 顾客可接受的本轮送齐时限（模拟秒），仅用于模拟器与场景校验
    customer_round_deadline = int(os.getenv("CUSTOMER_ROUND_DEADLINE", "900"))


settings = Settings()
