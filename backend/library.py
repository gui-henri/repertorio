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


KIND_BY_EXT = {'.md': 'note', '.pdf': 'document', '.bib': 'bibliography'}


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
                version = 1
            if version == 1:
                self.db.executescript(Path(__file__).with_name('002.sql').read_text('utf-8'))
                version = 2
            if version == 2:
                self.db.executescript(Path(__file__).with_name('003.sql').read_text('utf-8'))
                version = 3
            if version != 3:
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
        kind = KIND_BY_EXT.get(Path(key).suffix)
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
            row = db.execute('''SELECT s.item_id,r.number,r.digest FROM sync_file s
                JOIN current_revision r ON r.item_id=s.item_id
                WHERE s.folder_id=? AND s.path_key=? AND s.active=1''',
                (folder,key)).fetchone()
            if not row:
                archived_matches = db.execute('''SELECT s.item_id,r.number,r.digest
                    FROM sync_file s
                    JOIN item i ON i.id=s.item_id
                    JOIN current_revision r ON r.item_id=s.item_id
                    WHERE s.folder_id=? AND s.path_key=? AND s.active=0
                      AND i.archived_at IS NOT NULL AND i.kind=? AND r.digest=?''',
                    (folder,key,kind,expected)).fetchall()
                if len(archived_matches) == 1:
                    arch_item, arch_num, _ = archived_matches[0]
                    self.read_version(arch_item, arch_num)
                    db.execute('UPDATE item SET archived_at=NULL WHERE id=?',(arch_item,))
                    db.execute('''UPDATE sync_file SET relative_path=?, last_sync=CURRENT_TIMESTAMP
                        WHERE item_id=?''',(name,arch_item))
                    db.execute('''UPDATE device SET last_seen=CURRENT_TIMESTAMP
                        WHERE id=(SELECT device_id FROM folder WHERE id=?)''',(folder,))
                    return arch_item, arch_num
            item, number, old = row or (str(uuid4()),0,None)
            if old == expected:
                self.read_version(item, number)
                return item, number
            if base != number:
                raise VersionConflictError('Conflito de versão', item, number, base)
            if not row:
                db.execute('INSERT INTO item(id,kind,title) VALUES(?,?,?)',(item,kind,Path(name).stem))
                db.execute('INSERT INTO sync_file(item_id,folder_id,relative_path,path_key,active) VALUES(?,?,?,?,1)',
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

    def move_item(self, item_id, new_relative_path, folder_id=None, expected_digest=None):
        """Move ou renomeia um item ativo preservando identidade, revisões e vínculos."""
        new_key = validate_path(new_relative_path)
        new_kind = KIND_BY_EXT.get(Path(new_key).suffix)
        if not new_kind:
            raise ValueError('Tipo de arquivo inválido')
        db = self.db
        with db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('''SELECT i.kind, i.title, i.archived_at, s.folder_id,
                s.relative_path, s.path_key, r.digest
                FROM item i
                JOIN sync_file s ON s.item_id=i.id
                JOIN current_revision r ON r.item_id=i.id
                WHERE i.id=?''', (item_id,)).fetchone()
            if not row:
                raise KeyError('Item não encontrado')
            kind, title, archived_at, row_folder, old_rel, _old_key, cur_digest = row
            if folder_id is not None and row_folder != folder_id:
                raise PermissionError('Item não pertence à pasta informada')
            if not db.execute('SELECT 1 FROM folder WHERE id=? AND enabled=1', (row_folder,)).fetchone():
                raise PermissionError('Pasta desconhecida ou desativada')
            if archived_at is not None:
                raise ValueError('Item arquivado; restaure antes de mover')
            if new_kind != kind:
                raise ValueError('Extensão incompatível com o tipo do item')
            if expected_digest is not None and cur_digest != expected_digest:
                raise ValueError('Digest divergente ao mover item')
            collision = db.execute('''SELECT 1 FROM sync_file
                WHERE folder_id=? AND path_key=? AND active=1 AND item_id<>?''',
                (row_folder, new_key, item_id)).fetchone()
            if collision:
                raise sqlite3.IntegrityError('Já existe um item ativo neste caminho')
            db.execute('''UPDATE sync_file SET relative_path=?, path_key=?, last_sync=CURRENT_TIMESTAMP
                WHERE item_id=?''', (new_relative_path, new_key, item_id))
            old_stem = Path(old_rel).stem
            if title == old_stem:
                has_identifying_work = (
                    kind == 'document' and db.execute(
                        "SELECT 1 FROM item_work WHERE item_id=? AND relation='identifies'",
                        (item_id,),
                    ).fetchone() is not None
                )
                if not has_identifying_work:
                    db.execute('UPDATE item SET title=? WHERE id=?',
                               (Path(new_relative_path).stem, item_id))
            db.execute('''UPDATE device SET last_seen=CURRENT_TIMESTAMP
                WHERE id=(SELECT device_id FROM folder WHERE id=?)''', (row_folder,))
            return {
                'item_id': item_id,
                'folder_id': row_folder,
                'old_relative_path': old_rel,
                'relative_path': new_relative_path,
            }

    def archive_item(self, item_id, folder_id=None):
        """Arquiva um item sem apagar seu histórico ou vínculos."""
        db = self.db
        with db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('''SELECT i.archived_at, s.folder_id
                FROM item i LEFT JOIN sync_file s ON s.item_id=i.id
                WHERE i.id=?''', (item_id,)).fetchone()
            if not row:
                raise KeyError('Item não encontrado')
            archived_at, row_folder = row
            if folder_id is not None and row_folder != folder_id:
                raise PermissionError('Item não pertence à pasta informada')
            db.execute('UPDATE item SET archived_at=COALESCE(archived_at, CURRENT_TIMESTAMP) WHERE id=?',
                       (item_id,))
            if row_folder:
                db.execute('''UPDATE device SET last_seen=CURRENT_TIMESTAMP
                    WHERE id=(SELECT device_id FROM folder WHERE id=?)''', (row_folder,))
            return archived_at is None

    def restore_item(self, item_id, relative_path=None, folder_id=None):
        """Restaura um item arquivado, preservando histórico e vínculos."""
        db = self.db
        with db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('''SELECT i.kind, i.archived_at, s.folder_id, s.relative_path, s.path_key
                FROM item i LEFT JOIN sync_file s ON s.item_id=i.id
                WHERE i.id=?''', (item_id,)).fetchone()
            if not row:
                raise KeyError('Item não encontrado')
            kind, archived_at, row_folder, old_rel, old_key = row
            if folder_id is not None and row_folder != folder_id:
                raise PermissionError('Item não pertence à pasta informada')
            if row_folder and not db.execute(
                'SELECT 1 FROM folder WHERE id=? AND enabled=1', (row_folder,)
            ).fetchone():
                raise PermissionError('Pasta desconhecida ou desativada')
            if relative_path is not None:
                if not row_folder:
                    raise ValueError('Item sem pasta sincronizada não pode receber caminho relativo')
                new_key = validate_path(relative_path)
                if KIND_BY_EXT.get(Path(new_key).suffix) != kind:
                    raise ValueError('Extensão incompatível com o tipo do item')
                target_rel, target_key = relative_path, new_key
            else:
                target_rel, target_key = old_rel, old_key
            if row_folder:
                collision = db.execute('''SELECT 1 FROM sync_file
                    WHERE folder_id=? AND path_key=? AND active=1 AND item_id<>?''',
                    (row_folder, target_key, item_id)).fetchone()
                if collision:
                    raise sqlite3.IntegrityError('Já existe um item ativo neste caminho')
                db.execute('''UPDATE sync_file SET relative_path=?, path_key=?, last_sync=CURRENT_TIMESTAMP
                    WHERE item_id=?''', (target_rel, target_key, item_id))
            db.execute('UPDATE item SET archived_at=NULL WHERE id=?', (item_id,))
            if row_folder:
                db.execute('''UPDATE device SET last_seen=CURRENT_TIMESTAMP
                    WHERE id=(SELECT device_id FROM folder WHERE id=?)''', (row_folder,))
            return archived_at is not None

    def read_version(self, item, number):
        row = self.db.execute('SELECT digest FROM revision WHERE item_id=? AND number=?',
                              (item,number)).fetchone()
        if not row:
            raise KeyError(number)
        data = (self.objects / row[0]).read_bytes()
        if checksum(data) != row[0]:
            raise OSError('Objeto armazenado corrompido')
        return data

    def search(self, phrase, include_archived=False):
        query = '"' + phrase.replace('"','""') + '"'
        return self.db.execute('''SELECT r.item_id,r.number,c.content FROM search
            JOIN chunk c ON c.id=search.rowid
            JOIN current_revision r ON r.id=c.revision_id
            JOIN item i ON i.id=r.item_id
            WHERE search MATCH ? AND (? OR i.archived_at IS NULL)
            ORDER BY rank LIMIT 30''',(query, 1 if include_archived else 0)).fetchall()


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('root', type=Path)
    library = Library(parser.parse_args().root)
    print('Biblioteca v3:', library.root.resolve())
    library.db.close()

