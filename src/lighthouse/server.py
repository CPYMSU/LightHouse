from __future__ import annotations

from dataclasses import replace
import json
import logging
import os
import sys
import sqlite3
from typing import Any
from uuid import uuid4

import psycopg

from . import __version__
from .api_v12 import create_app
from .config import Settings, local_config
from .instances import InstanceError, ensure_managed_database


class InstanceAwareApp:
    def __init__(self, app: Any, settings: Settings):
        self.app = app
        self.settings = settings
        self.runtime_id = uuid4().hex

    async def __call__(self, scope, receive, send) -> None:
        if scope.get("type") == "http" and scope.get("path") == "/healthz":
            payload = json.dumps(
                {
                    "status": "ok",
                    "version": __version__,
                    "instance_id": self.settings.instance_id,
                    "instance_name": self.settings.instance_name,
                    "port": self.settings.port,
                    "runtime_id": self.runtime_id,
                    "database_mode": self.settings.database_mode,
                },
                ensure_ascii=False,
            ).encode("utf-8")
            await send(
                {
                    "type": "http.response.start",
                    "status": 200,
                    "headers": [
                        (b"content-type", b"application/json; charset=utf-8"),
                        (b"content-length", str(len(payload)).encode("ascii")),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": payload})
            return
        await self.app(scope, receive, send)


def create_instance_app(settings: Settings) -> InstanceAwareApp:
    log = logging.getLogger(__name__)
    if settings.database_url:
        try:
            if settings.database_managed:
                ensure_managed_database(local_config())
            return InstanceAwareApp(create_app(settings), settings)
        except (psycopg.Error, InstanceError, OSError) as exc:
            log.warning("PostgreSQL startup failed (%s); trying local storage. Existing PostgreSQL data is unchanged.", type(exc).__name__)
            settings = replace(settings, database_url="", database_managed=False, database_unavailable=True)
    try:
        return InstanceAwareApp(create_app(settings), settings)
    except (sqlite3.Error, OSError) as exc:
        if not settings.sqlite_path:
            raise
        log.warning("SQLite startup failed (%s); using temporary mode without persistence. Existing database was not removed.", type(exc).__name__)
        temporary = replace(settings, sqlite_path="", sqlite_unavailable=True)
        return InstanceAwareApp(create_app(temporary), temporary)


def main() -> None:
    import uvicorn

    settings = Settings.from_env()
    os.environ.setdefault("PGCONNECT_TIMEOUT", "5")
    app = create_instance_app(settings)
    uvicorn.run(app, host=settings.host, port=settings.port)


if __name__ == "__main__":
    main()
