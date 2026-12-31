"""The fleet's state in SQLite: join tokens, devices (claimed or waiting to
be claimed), admin users, login challenges, signed artifacts and what each
device or group should run."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS join_tokens (
    token TEXT PRIMARY KEY,
    grp TEXT NOT NULL,
    uses_left INTEGER NOT NULL,
    expires REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS devices (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    public_key TEXT NOT NULL UNIQUE,
    grp TEXT NOT NULL,
    arch TEXT NOT NULL,
    info TEXT NOT NULL,
    enrolled REAL NOT NULL,
    last_seen REAL,
    status TEXT
);
CREATE TABLE IF NOT EXISTS users (
    name TEXT PRIMARY KEY,
    password TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'admin',      -- admin | viewer
    must_change INTEGER NOT NULL DEFAULT 0,  -- a default or reset password
    generation INTEGER NOT NULL DEFAULT 0    -- bumped with the password
);
CREATE TABLE IF NOT EXISTS challenges (
    nonce TEXT PRIMARY KEY,
    device_id TEXT NOT NULL,
    expires REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS artifacts (
    id TEXT PRIMARY KEY,
    container TEXT NOT NULL,
    version TEXT NOT NULL,
    arch TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    size INTEGER NOT NULL,
    manifest TEXT NOT NULL,
    signature TEXT NOT NULL,
    created REAL NOT NULL,
    UNIQUE (container, version, arch)
);
-- What should run: per group, and per device (a device entry wins).
-- Version '': it must not be there (REMOVED).
CREATE TABLE IF NOT EXISTS assignments (
    target_kind TEXT NOT NULL CHECK (target_kind IN ('group', 'device')),
    target TEXT NOT NULL,
    container TEXT NOT NULL,
    version TEXT NOT NULL,
    PRIMARY KEY (target_kind, target, container)
);
-- What admins asked devices to do, and how it went: also the log (who, what,
-- when). finished is NULL until the device answered.
CREATE TABLE IF NOT EXISTS commands (
    id TEXT PRIMARY KEY,
    device_id TEXT NOT NULL,
    action TEXT NOT NULL,
    container TEXT NOT NULL,
    created REAL NOT NULL,
    created_by TEXT NOT NULL,
    expires REAL NOT NULL,
    finished REAL,
    error TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS commands_device ON commands (device_id, created);
"""


# An assignment's version for "remove it from the device".
REMOVED = ""


class Store:
    def __init__(self, path: Path):
        self._db = sqlite3.connect(str(path), check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            self._db.executescript(SCHEMA)
            cols = {r[1] for r in self._db.execute("PRAGMA table_info(devices)")}
            if "claimed" not in cols:  # databases from before claiming
                self._db.execute(
                    "ALTER TABLE devices ADD COLUMN claimed INTEGER NOT NULL DEFAULT 1"
                )
            ucols = {r[1] for r in self._db.execute("PRAGMA table_info(users)")}
            for col, decl in (  # databases from before roles
                ("role", "TEXT NOT NULL DEFAULT 'admin'"),
                ("must_change", "INTEGER NOT NULL DEFAULT 0"),
                ("generation", "INTEGER NOT NULL DEFAULT 0"),
            ):
                if col not in ucols:
                    self._db.execute(f"ALTER TABLE users ADD COLUMN {col} {decl}")
            self._db.commit()

    def _q(self, sql: str, args: tuple = ()) -> list[sqlite3.Row]:
        with self._lock:
            rows = self._db.execute(sql, args).fetchall()
            self._db.commit()
            return rows

    # --- join tokens ------------------------------------------------------

    def add_join_token(self, token: str, group: str, uses: int, ttl: float) -> None:
        self._q(
            "INSERT INTO join_tokens VALUES (?, ?, ?, ?)",
            (token, group, uses, time.time() + ttl),
        )

    def use_join_token(self, token: str) -> str | None:
        """The token's group if it is valid (one use spent), else None."""
        with self._lock:
            row = self._db.execute(
                "SELECT grp, uses_left, expires FROM join_tokens WHERE token = ?",
                (token,),
            ).fetchone()
            if row is None or row["uses_left"] < 1 or row["expires"] < time.time():
                return None
            self._db.execute(
                "UPDATE join_tokens SET uses_left = uses_left - 1 WHERE token = ?",
                (token,),
            )
            self._db.commit()
            return row["grp"]

    # --- devices ----------------------------------------------------------

    def device_by_key(self, public_key: str) -> sqlite3.Row | None:
        rows = self._q("SELECT * FROM devices WHERE public_key = ?", (public_key,))
        return rows[0] if rows else None

    def add_device(
        self,
        name: str,
        public_key: str,
        group: str,
        arch: str,
        info: dict,
        claimed: bool = True,
    ) -> str:
        """A device; an unclaimed one (no join token) has group "" until an
        admin claims it."""
        device_id = uuid.uuid4().hex[:16]
        self._q(
            "INSERT INTO devices (id, name, public_key, grp, arch, info, enrolled,"
            " claimed) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                device_id,
                name,
                public_key,
                group if claimed else "",
                arch,
                json.dumps(info, allow_nan=False),
                time.time(),
                int(claimed),
            ),
        )
        return device_id

    def unclaimed(self) -> list[sqlite3.Row]:
        return self._q("SELECT * FROM devices WHERE claimed = 0 ORDER BY enrolled")

    def claim(self, device_id: str, group: str) -> bool:
        with self._lock:
            n = self._db.execute(
                "UPDATE devices SET claimed = 1, grp = ? WHERE id = ? AND claimed = 0",
                (group, device_id),
            ).rowcount
            self._db.commit()
            return n > 0

    def purge_unclaimed(self, older_than: float) -> int:
        """Forget devices nobody claimed within @p older_than seconds."""
        with self._lock:
            n = self._db.execute(
                "DELETE FROM devices WHERE claimed = 0 AND enrolled < ?",
                (time.time() - older_than,),
            ).rowcount
            self._db.commit()
            return n

    # --- admin users ------------------------------------------------------

    def user(self, name: str) -> sqlite3.Row | None:
        rows = self._q("SELECT * FROM users WHERE name = ?", (name,))
        return rows[0] if rows else None

    def user_password(self, name: str) -> str | None:
        u = self.user(name)
        return u["password"] if u else None

    def users(self) -> list[sqlite3.Row]:
        return self._q("SELECT * FROM users ORDER BY name")

    def add_user(
        self, name: str, password_hash: str, role: str, must_change: bool
    ) -> bool:
        """False if @p name exists."""
        with self._lock:
            cur = self._db.execute(
                "INSERT OR IGNORE INTO users (name, password, role, must_change)"
                " VALUES (?, ?, ?, ?)",
                (name, password_hash, role, int(must_change)),
            )
            self._db.commit()
            return cur.rowcount == 1

    def set_password(self, name: str, password_hash: str, must_change: bool) -> None:
        """A new password ends the user's sessions (generation + 1)."""
        self._q(
            "UPDATE users SET password = ?, must_change = ?,"
            " generation = generation + 1 WHERE name = ?",
            (password_hash, int(must_change), name),
        )

    def set_user(self, name: str, password_hash: str) -> None:
        """Creates an admin or sets the password (kept for old callers)."""
        if not self.add_user(name, password_hash, "admin", False):
            self.set_password(name, password_hash, False)

    def remove_user(self, name: str) -> bool:
        with self._lock:
            cur = self._db.execute("DELETE FROM users WHERE name = ?", (name,))
            self._db.commit()
            return cur.rowcount == 1

    def admins(self) -> int:
        return self._q("SELECT COUNT(*) AS n FROM users WHERE role = 'admin'")[0]["n"]

    def has_users(self) -> bool:
        return bool(self._q("SELECT 1 FROM users LIMIT 1"))

    def device(self, device_id: str) -> sqlite3.Row | None:
        rows = self._q("SELECT * FROM devices WHERE id = ?", (device_id,))
        return rows[0] if rows else None

    def devices(self) -> list[sqlite3.Row]:
        return self._q("SELECT * FROM devices ORDER BY enrolled")

    def set_device_group(self, device_id: str, group: str) -> bool:
        with self._lock:
            n = self._db.execute(
                "UPDATE devices SET grp = ? WHERE id = ?", (group, device_id)
            ).rowcount
            self._db.commit()
            return n > 0

    def set_device_arch(self, device_id: str, arch: str) -> None:
        self._q("UPDATE devices SET arch = ? WHERE id = ?", (arch, device_id))

    def report(self, device_id: str, status: dict) -> None:
        self._q(
            "UPDATE devices SET last_seen = ?, status = ? WHERE id = ?",
            (time.time(), json.dumps(status, allow_nan=False), device_id),
        )

    def seen(self, device_id: str) -> None:
        self._q(
            "UPDATE devices SET last_seen = ? WHERE id = ?", (time.time(), device_id)
        )

    # --- challenges -------------------------------------------------------

    def add_challenge(self, nonce: str, device_id: str, ttl: float = 60) -> None:
        now = time.time()
        self._q("DELETE FROM challenges WHERE expires < ?", (now,))
        self._q(
            "INSERT INTO challenges VALUES (?, ?, ?)", (nonce, device_id, now + ttl)
        )

    def take_challenge(self, nonce: str, device_id: str) -> bool:
        """True once for a live challenge of this device (then it's gone)."""
        with self._lock:
            row = self._db.execute(
                "SELECT device_id, expires FROM challenges WHERE nonce = ?", (nonce,)
            ).fetchone()
            self._db.execute("DELETE FROM challenges WHERE nonce = ?", (nonce,))
            self._db.commit()
        return (
            row is not None
            and row["device_id"] == device_id
            and row["expires"] >= time.time()
        )

    # --- artifacts --------------------------------------------------------

    def add_artifact(
        self,
        container: str,
        version: str,
        arch: str,
        sha256: str,
        size: int,
        manifest: str,
        signature: str,
    ) -> str:
        artifact_id = uuid.uuid4().hex[:16]
        self._q(
            "INSERT INTO artifacts VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                artifact_id,
                container,
                version,
                arch,
                sha256,
                size,
                manifest,
                signature,
                time.time(),
            ),
        )
        return artifact_id

    def artifact(self, artifact_id: str) -> sqlite3.Row | None:
        rows = self._q("SELECT * FROM artifacts WHERE id = ?", (artifact_id,))
        return rows[0] if rows else None

    def find_artifact(self, container: str, version: str, arch: str):
        rows = self._q(
            "SELECT * FROM artifacts WHERE container = ? AND version = ? AND arch = ?",
            (container, version, arch),
        )
        return rows[0] if rows else None

    def artifacts(self) -> list[sqlite3.Row]:
        return self._q("SELECT * FROM artifacts ORDER BY created")

    # --- assignments ------------------------------------------------------

    def assign(self, kind: str, target: str, container: str, version: str) -> None:
        self._q(
            "INSERT INTO assignments VALUES (?, ?, ?, ?) ON CONFLICT"
            " (target_kind, target, container) DO UPDATE SET version = excluded.version",
            (kind, target, container, version),
        )

    def unassign(self, kind: str, target: str, container: str) -> bool:
        with self._lock:
            n = self._db.execute(
                "DELETE FROM assignments WHERE target_kind = ? AND target = ?"
                " AND container = ?",
                (kind, target, container),
            ).rowcount
            self._db.commit()
            return n > 0

    def desired(self, device: sqlite3.Row) -> dict[str, str]:
        """container -> version (or REMOVED) for @p device: its group's, then
        its own."""
        want: dict[str, str] = {}
        for kind, target in (("group", device["grp"]), ("device", device["id"])):
            for row in self._q(
                "SELECT container, version FROM assignments"
                " WHERE target_kind = ? AND target = ?",
                (kind, target),
            ):
                want[row["container"]] = row["version"]
        return want

    # --- commands ---------------------------------------------------------

    def add_command(
        self, device_id: str, action: str, container: str, by: str, ttl: float
    ) -> str:
        """The new command's id, or the id of the same one still waiting."""
        now = time.time()
        with self._lock:
            row = self._db.execute(
                "SELECT id FROM commands WHERE device_id = ? AND action = ?"
                " AND container = ? AND finished IS NULL AND expires > ?",
                (device_id, action, container, now),
            ).fetchone()
            if row is not None:
                return row["id"]
            command_id = uuid.uuid4().hex[:16]
            self._db.execute(
                "INSERT INTO commands (id, device_id, action, container, created,"
                " created_by, expires) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (command_id, device_id, action, container, now, by, now + ttl),
            )
            self._db.commit()
            return command_id

    def waiting_commands(self, device_id: str) -> list[sqlite3.Row]:
        return self._q(
            "SELECT * FROM commands WHERE device_id = ? AND finished IS NULL"
            " AND expires > ? ORDER BY created, rowid",
            (device_id, time.time()),
        )

    def finish_command(self, command_id: str, device_id: str, error: str) -> None:
        """The device's word on its own command. A later error counts too (a
        reboot is reported before it is tried)."""
        self._q(
            "UPDATE commands SET finished = ?, error = ? WHERE id = ?"
            " AND device_id = ? AND (finished IS NULL OR (error = '' AND ? != ''))",
            (time.time(), error, command_id, device_id, error),
        )

    def commands(self, limit: int, device_id: str | None = None) -> list[sqlite3.Row]:
        """The newest first."""
        return self._q(
            "SELECT * FROM commands WHERE ? IS NULL OR device_id = ?"
            " ORDER BY created DESC, rowid DESC LIMIT ?",
            (device_id, device_id, limit),
        )

    def assignments(self) -> list[sqlite3.Row]:
        return self._q("SELECT * FROM assignments ORDER BY target_kind, target")
