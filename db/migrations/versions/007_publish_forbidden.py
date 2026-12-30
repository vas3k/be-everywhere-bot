from sqlalchemy import inspect

VERSION = "007_publish_forbidden"


def upgrade(engine):
    with engine.begin() as connection:
        columns = {column["name"] for column in inspect(connection).get_columns("sync_batches")}
        if "publish_forbidden" not in columns:
            connection.exec_driver_sql(
                "ALTER TABLE sync_batches ADD COLUMN publish_forbidden BOOLEAN NOT NULL DEFAULT 0"
            )
