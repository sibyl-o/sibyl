"""Device-token registry backing the APNs push feature.

Thin wrapper over the ``device_tokens`` table (migration 024). The iOS app
registers tokens through ``POST /api/portal/devices``; the notifier daemon
reads active tokens and deactivates ones APNs reports as gone (410).
"""

from __future__ import annotations

from sibyl.db import SibylDatabase, get_db


class DeviceStore:
    def __init__(self, db: SibylDatabase | None = None) -> None:
        # get_db() returns the shared from_env()-configured singleton; a bare
        # SibylDatabase() defaults to localhost/no-password and fails to connect.
        self._db = db or get_db()

    def register(self, token: str, platform: str = "ios", app: str = "sibyl-ios") -> None:
        """Upsert a token, (re)activating it and bumping last_seen."""
        self._db.execute(
            """
            INSERT INTO device_tokens (token, platform, app, active, last_seen)
            VALUES (%s, %s, %s, TRUE, now())
            ON CONFLICT (token) DO UPDATE
                SET platform = EXCLUDED.platform,
                    app = EXCLUDED.app,
                    active = TRUE,
                    last_seen = now()
            """,
            (token, platform, app),
        )

    def active_tokens(self, app: str = "sibyl-ios") -> list[str]:
        rows = self._db.fetch_all(
            "SELECT token FROM device_tokens WHERE active AND app = %s", (app,)
        )
        return [r[0] for r in rows]

    def deactivate(self, token: str) -> None:
        self._db.execute("UPDATE device_tokens SET active = FALSE WHERE token = %s", (token,))
