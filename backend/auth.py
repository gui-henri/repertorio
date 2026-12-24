"""Credenciais revogáveis por dispositivo armazenadas apenas como SHA-256 em auth.db."""
import hashlib
import hmac
import os
from pathlib import Path
import secrets
import sqlite3
from uuid import uuid4

from library import Library

SCHEMA = """CREATE TABLE IF NOT EXISTS device_token (
    id TEXT PRIMARY KEY,
    device_id TEXT NOT NULL,
    device_name TEXT NOT NULL,
    token_hash TEXT NOT NULL UNIQUE CHECK(length(token_hash)=64 AND token_hash NOT GLOB '*[^0-9a-f]*'),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    last_used TEXT,
    revoked_at TEXT
) STRICT"""


def hash_token(raw_token):
    return hashlib.sha256(raw_token.encode('utf-8')).hexdigest()


class AuthStore:
    """Gerencia tokens revogáveis em auth.db sem alterar o esquema de library.db."""

    def __init__(self, data_dir):
        self.data_dir = Path(data_dir)
        self.db_path = self.data_dir / 'auth.db'

    def _connect(self, create=False):
        if not create and not self.db_path.is_file():
            return None
        self.data_dir.mkdir(parents=True, exist_ok=True)
        existed = self.db_path.exists()
        conn = sqlite3.connect(self.db_path, timeout=10.0)
        conn.execute('PRAGMA busy_timeout=10000')
        if create:
            with conn:
                conn.execute(SCHEMA)
            if not existed:
                try:
                    os.chmod(self.db_path, 0o600)
                except OSError:
                    pass
        return conn

    def issue_token(self, device_name, device_id=None):
        name = (device_name or '').strip()
        if not name:
            raise ValueError('Nome do dispositivo é obrigatório')
        lib = Library(self.data_dir)
        try:
            with lib.db:
                if device_id is None:
                    resolved_id = str(uuid4())
                    lib.db.execute('INSERT INTO device VALUES(?,?,NULL)', (resolved_id, name))
                    resolved_name = name
                else:
                    row = lib.db.execute('SELECT name FROM device WHERE id=?', (device_id,)).fetchone()
                    if row:
                        resolved_id = device_id
                        resolved_name = row[0]
                    else:
                        resolved_id = device_id
                        resolved_name = name
                        lib.db.execute('INSERT INTO device VALUES(?,?,NULL)', (resolved_id, resolved_name))
        finally:
            lib.db.close()

        raw_token = 'rep_' + secrets.token_urlsafe(32)
        token_id = str(uuid4())
        digest = hash_token(raw_token)
        conn = self._connect(create=True)
        try:
            with conn:
                conn.execute(
                    'INSERT INTO device_token(id,device_id,device_name,token_hash) VALUES(?,?,?,?)',
                    (token_id, resolved_id, resolved_name, digest),
                )
        finally:
            conn.close()
        return {
            'token_id': token_id,
            'device_id': resolved_id,
            'device_name': resolved_name,
            'token': raw_token,
        }

    def verify_token(self, raw_token):
        if not raw_token or not isinstance(raw_token, str):
            return None
        candidate_hash = hash_token(raw_token)
        conn = self._connect(create=False)
        if conn is None:
            return None
        try:
            row = conn.execute(
                """SELECT id, device_id, device_name, token_hash, revoked_at
                FROM device_token WHERE token_hash=?""",
                (candidate_hash,),
            ).fetchone()
            if not row:
                return None
            token_id, device_id, device_name, stored_hash, revoked_at = row
            if revoked_at is not None or not hmac.compare_digest(stored_hash, candidate_hash):
                return None
            with conn:
                conn.execute(
                    'UPDATE device_token SET last_used=CURRENT_TIMESTAMP WHERE id=?',
                    (token_id,),
                )
            return {
                'token_id': token_id,
                'device_id': device_id,
                'device_name': device_name,
            }
        finally:
            conn.close()

    def revoke_token(self, token_id):
        conn = self._connect(create=False)
        if conn is None:
            return False
        try:
            with conn:
                cur = conn.execute(
                    'UPDATE device_token SET revoked_at=CURRENT_TIMESTAMP WHERE id=? AND revoked_at IS NULL',
                    (token_id,),
                )
                return cur.rowcount > 0
        finally:
            conn.close()

    def list_tokens(self):
        conn = self._connect(create=False)
        if conn is None:
            return []
        try:
            rows = conn.execute(
                """SELECT id, device_id, device_name, created_at, last_used, revoked_at
                FROM device_token ORDER BY created_at DESC"""
            ).fetchall()
            return [
                {
                    'token_id': row[0],
                    'device_id': row[1],
                    'device_name': row[2],
                    'created_at': row[3],
                    'last_used': row[4],
                    'revoked_at': row[5],
                    'active': row[5] is None,
                }
                for row in rows
            ]
        finally:
            conn.close()
