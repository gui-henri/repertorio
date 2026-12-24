"""Biblioteca local. A raiz é um diretório privado controlado pelo servidor."""
import argparse
import hashlib
import os
from pathlib import Path
import sqlite3
import tempfile
import unicodedata
from uuid import uuid4


def checksum(data):
    return hashlib.sha256(data).hexdigest()


class VersionConflictError(ValueError):
    def __init__(self, message, item_id, current_version, base_version):
        super().__init__(message)
        self.item_id = item_id
        self.current_version = current_version
        self.base_version = base_version


def validate_path(name):
    parts = name.split('/')
    if (len(name) > 512 or any(not p or p.startswith(('.', '~')) or p.endswith((' ', '.'))
                              for p in parts) or any(c in name for c in '\\:') or
            any(ord(c) < 32 for c in name)):
        raise ValueError('Caminho relativo inválido')
    return unicodedata.normalize('NFC', name).casefold()


class Library:
    def __init__(self, root):
        self.root = Path(root)
        self.objects = self.root / 'objects'
        self.objects.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.root / 'library.db', timeout=10.0)
        try:
            self.db.execute('PRAGMA busy_timeout=10000')
            self.db.execute('PRAGMA foreign_keys=ON')
            version = self.db.execute('PRAGMA user_version').fetchone()[0]
            if version == 0:
                if self.db.execute('SELECT 1 FROM sqlite_master').fetchone():
                    raise ValueError('Banco preexistente sem versão')
                self.db.executescript(Path(__file__).with_name('001.sql').read_text('utf-8'))
            elif version != 1:
                raise ValueError('Versão de banco incompatível')
        except Exception:
            self.db.close()
            raise

    def register_folder(self, device, label, device_id=None):
        folder = str(uuid4())
        with self.db:
            if device_id is None:
                device_id = str(uuid4())
                device_name = device
                self.db.execute('INSERT INTO device VALUES(?,?,NULL)', (device_id, device_name))
            else:
                row = self.db.execute('SELECT name FROM device WHERE id=?', (device_id,)).fetchone()
                if not row:
                    raise KeyError('Dispositivo desconhecido')
                device_name = row[0]
            self.db.execute('INSERT INTO folder(id,device_id,label) VALUES(?,?,?)',
                            (folder, device_id, label))
        return {
            'folder_id': folder,
            'device_id': device_id,
            'device_name': device_name,
            'label': label,
            'enabled': True,
        }

    def register(self, device, label, device_id=None):
        return self.register_folder(device, label, device_id)['folder_id']

    def _store(self, data, digest):
        target = self.objects / digest
        if target.exists():
            if checksum(target.read_bytes()) != digest:
                raise OSError('Objeto armazenado corrompido')
            return
        tmp = tempfile.NamedTemporaryFile(dir=self.objects, delete=False)
        try:
            with tmp:
                tmp.write(data)
                tmp.flush()
                os.fsync(tmp.fileno())
            os.replace(tmp.name, target)
        finally:
            Path(tmp.name).unlink(missing_ok=True)

    def ingest(self, folder, name, data, expected, base, *, on_revision=None):
        """base é a última revisão confirmada pelo cliente, zero para criação."""
        key = validate_path(name)
        kind = {'.md':'note', '.pdf':'document', '.bib':'bibliography'}.get(Path(key).suffix)
        if not kind or not 0 < len(data) <= 32*1024*1024 or checksum(data) != expected:
            raise ValueError('Tipo, tamanho ou integridade inválida')
        text = None
        if kind == 'document':
            if not data.startswith(b'%PDF-'):
                raise ValueError('Cabeçalho inválido')
        else:
            text = data.decode('utf-8-sig')
            if not text.strip() or '\0' in text:
                raise ValueError('Texto inválido')
        db = self.db
        with db:
            db.execute('BEGIN IMMEDIATE')
            if not db.execute('SELECT 1 FROM folder WHERE id=? AND enabled=1',(folder,)).fetchone():
                raise PermissionError('Pasta desconhecida ou desativada')
            row = db.execute('''SELECT item_id,number,digest FROM sync_file
                JOIN current_revision USING(item_id) WHERE folder_id=? AND path_key=?''',
                (folder,key)).fetchone()
            item, number, old = row or (str(uuid4()),0,None)
            if old == expected:
                self.read_version(item, number)
                return item, number
            if base != number:
                raise VersionConflictError('Conflito de versão', item, number, base)
            if not row:
                db.execute('INSERT INTO item(id,kind,title) VALUES(?,?,?)',(item,kind,Path(name).stem))
                db.execute('INSERT INTO sync_file(item_id,folder_id,relative_path,path_key) VALUES(?,?,?,?)',
                           (item,folder,name,key))
            self._store(data, expected)
            db.execute('INSERT OR IGNORE INTO object_store VALUES(?,?)',(expected,len(data)))
            rev = db.execute('INSERT INTO revision(item_id,number,digest) VALUES(?,?,?)',
                             (item,number+1,expected)).lastrowid
            db.execute('INSERT INTO extraction(revision_id,status,text_content) VALUES(?,?,?)',
                       (rev,'ready' if kind=='note' else 'pending',text))
            if kind == 'note':
                db.execute('INSERT INTO chunk(revision_id,position,content) VALUES(?,0,?)',(rev,text))
            db.execute('UPDATE sync_file SET last_sync=CURRENT_TIMESTAMP WHERE item_id=?',(item,))
            db.execute('UPDATE device SET last_seen=CURRENT_TIMESTAMP WHERE id=(SELECT device_id FROM folder WHERE id=?)',(folder,))
            if on_revision:
                on_revision(db, item, rev)
            return item, number+1

    def read_version(self, item, number):
        row = self.db.execute('SELECT digest FROM revision WHERE item_id=? AND number=?',
                              (item,number)).fetchone()
        if not row:
            raise KeyError(number)
        data = (self.objects / row[0]).read_bytes()
        if checksum(data) != row[0]:
            raise OSError('Objeto armazenado corrompido')
        return data

    def search(self, phrase):
        query = '"' + phrase.replace('"','""') + '"'
        return self.db.execute('''SELECT r.item_id,r.number,c.content FROM search
            JOIN chunk c ON c.id=search.rowid JOIN current_revision r ON r.id=c.revision_id
            WHERE search MATCH ? ORDER BY rank LIMIT 30''',(query,)).fetchall()


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('root', type=Path)
    library = Library(parser.parse_args().root)
    print('Biblioteca v1:', library.root.resolve())
    library.db.close()

