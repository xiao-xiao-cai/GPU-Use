"""Credentials for the independent, account-wide usage API."""

import hashlib
import re
import secrets
from sqlite3 import Connection, Row

TOKEN_PATTERN = re.compile(r"gpu_read_[A-Za-z0-9_-]{43}")
KEY_ID_PATTERN = r"^[0-9a-f]{32}$"


def initialize(conn: Connection) -> None:
    conn.execute("""
        CREATE TABLE public_api_keys (
            id TEXT PRIMARY KEY, name TEXT NOT NULL, token_hash TEXT NOT NULL UNIQUE,
            created_at INTEGER NOT NULL, expires_at INTEGER, revoked_at INTEGER
        )
    """)


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode("ascii")).hexdigest()


def authenticate(conn: Connection, token: str, now: int) -> bool:
    return bool(TOKEN_PATTERN.fullmatch(token) and conn.execute("""
        SELECT 1 FROM public_api_keys WHERE token_hash=? AND revoked_at IS NULL
            AND (expires_at IS NULL OR expires_at>?)
    """, (_digest(token), now)).fetchone())


def _view(row: Row, now: int) -> dict:
    status = "active"
    if row["revoked_at"] is not None:
        status = "revoked"
    elif row["expires_at"] is not None and row["expires_at"] <= now:
        status = "expired"
    return {key: row[key] for key in ("id", "name", "created_at", "expires_at")} | {"status": status}


def list_keys(conn: Connection, now: int) -> list[dict]:
    return [_view(row, now) for row in conn.execute("SELECT * FROM public_api_keys ORDER BY created_at DESC,id")]


def issue(conn: Connection, name: str, days: int | None, now: int, key_id: str | None = None) -> dict:
    token = "gpu_read_" + secrets.token_urlsafe(32)
    expires = now + days * 86400 if days is not None else None
    if key_id is None:
        key_id = secrets.token_hex(16)
        row = conn.execute("""
            INSERT INTO public_api_keys(id,name,token_hash,created_at,expires_at)
            VALUES (?,?,?,?,?) RETURNING *
        """, (key_id, name, _digest(token), now, expires)).fetchone()
    else:
        row = conn.execute("""
            UPDATE public_api_keys SET name=?,token_hash=?,created_at=?,expires_at=?
            WHERE id=? AND revoked_at IS NULL RETURNING *
        """, (name, _digest(token), now, expires, key_id)).fetchone()
        if row is None:
            if not conn.execute("SELECT 1 FROM public_api_keys WHERE id=?", (key_id,)).fetchone():
                raise KeyError("找不到数据开放 Key")
            raise ValueError("已撤销的 Key 不能轮换，请签发新 Key")
    return {"key": _view(row, now), "token": token}


def revoke(conn: Connection, key_id: str, now: int) -> None:
    if not conn.execute("""
        UPDATE public_api_keys SET revoked_at=COALESCE(revoked_at,?) WHERE id=?
    """, (now, key_id)).rowcount:
        raise KeyError("找不到数据开放 Key")


def clear_on_restore(conn: Connection) -> None:
    conn.execute("DELETE FROM public_api_keys")
