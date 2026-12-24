"""Prova local de importação. Nenhuma conexão de rede ou observação do acervo."""
import hashlib
import os
import sqlite3
import stat
from pathlib import Path

MAX = 32 * 1024 * 1024


def regular(info):
    return (stat.S_ISREG(info.st_mode) and info.st_nlink == 1
            and not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def capture(path):
    before = path.lstat()
    if not regular(before) or before.st_size > MAX:
        return None
    with path.open("rb") as f:
        if not os.path.samestat(before, os.fstat(f.fileno())):
            return None
        data = f.read(MAX + 1)
    after = path.lstat()
    if (not os.path.samestat(before, after) or before.st_mtime_ns != after.st_mtime_ns
            or before.st_size != len(data) or not data or len(data) > MAX):
        return None
    if path.suffix.lower() == ".pdf":
        if not data.startswith(b"%PDF-"):
            return None
    elif b"\0" in data or not data.decode("utf-8-sig").strip():
        return None
    return data


def digest(data):
    return hashlib.sha256(data).hexdigest()


class Archive:
    """Simula a transação do servidor. A origem representa uma pasta cadastrada."""
    def __init__(self, database):
        self.db = sqlite3.connect(database)
        self.db.execute("""CREATE TABLE IF NOT EXISTS versions(
          id INTEGER PRIMARY KEY, origin TEXT, name TEXT, hash TEXT, data BLOB,
          created_at TEXT DEFAULT CURRENT_TIMESTAMP)""")
        self.db.execute("CREATE INDEX IF NOT EXISTS lookup ON versions(origin,name,id)")

    def accept(self, origin, name, data, expected):
        if digest(data) != expected:
            raise ValueError("Conteúdo recebido divergente")
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            row = self.db.execute("""SELECT hash FROM versions WHERE origin=? AND name=?
                ORDER BY id DESC LIMIT 1""", (origin, name)).fetchone()
            if row == (expected,):
                return "já recebido"
            self.db.execute("INSERT INTO versions(origin,name,hash,data) VALUES(?,?,?,?)",
                            (origin, name, expected, data))
            return "nova versão"


class Inbox:
    def __init__(self, folder, origin):
        self.folder = Path(folder)
        self.origin = origin
        self.previous = {}
        self.confirmed = {}

    def scan(self, send):
        # Duas leituras iguais em ciclos separados antes da importação.
        root = self.folder.lstat()
        if not stat.S_ISDIR(root.st_mode) or getattr(root, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError("Pasta de entrada inválida")
        current, results = {}, {}
        for path in self.folder.iterdir():
            name = path.name
            if name.startswith((".", "~")) or path.suffix.lower() not in {".pdf", ".bib", ".md"}:
                continue
            try:
                data = capture(path)
                if data is None:
                    results[name] = "ignorado"
                    continue
                key = current[name] = digest(data)
                if self.confirmed.get(name) == key:
                    continue
                if self.previous.get(name) != key:
                    results[name] = "aguardando estabilidade"
                    continue
                result = send(self.origin, name, data, key)
                if result not in ("já recebido", "nova versão"):
                    raise ValueError("Sem confirmação")
                self.confirmed[name] = key
                results[name] = result
            except (OSError, ValueError) as error:
                results[name] = str(error)
        self.previous = current
        return results
