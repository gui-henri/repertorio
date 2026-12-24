"""Camada de serviço thread-safe sobre Library e os motores de busca locais."""
from contextlib import contextmanager
import json
from pathlib import Path
import sqlite3
import threading

from catalog import associate_item, import_bytes
from config import bootstrap_paths, get_settings
from library import Library, VersionConflictError, validate_path
from semantic import MODEL_ID, Encoder, Search
from worker import IndexingWorker

MAX_BYTES = 32 * 1024 * 1024
SEARCH_MODES = ('hybrid', 'paragraphs', 'semantic', 'rerank', 'refined', 'notes')
SEARCH_SCOPES = ('all', 'documents', 'notes')
MEDIA_TYPES = {
    'note': 'text/markdown; charset=utf-8',
    'document': 'application/pdf',
    'bibliography': 'application/x-bibtex; charset=utf-8',
}


class NotFoundError(LookupError):
    """Recurso não encontrado."""


class ConflictError(ValueError):
    """Conflito de estado ou integridade (ex.: pasta duplicada, DOI ou chave BibTeX)."""


class PayloadTooLargeError(ValueError):
    """Arquivo acima do limite aceito pela biblioteca."""


def _clean_keys(citation_keys):
    result = []
    seen = set()
    for raw in citation_keys or ():
        key = (raw or '').strip()
        if key and key not in seen:
            seen.add(key)
            result.append(key)
    return result


class LibraryService:
    def __init__(self, data_dir=None, models_dir=None, encoder=None, reranker=None,
                 page_extractor=None, pdf_timeout=120):
        cfg = get_settings(data_dir=data_dir, models_dir=models_dir)
        bootstrap_paths(cfg)
        self.data_dir = cfg.data_dir
        self.models_dir = cfg.models_dir
        self._search_lock = threading.Lock()
        self._model_lock = threading.Lock()
        self._encoder = encoder
        self._reranker = reranker
        self._search_engine = None
        self._search_sig = None
        self._refined_engine = None
        self._refined_sig = None
        self.worker = IndexingWorker(
            data_dir=self.data_dir,
            get_encoder=self._get_encoder,
            models_dir=self.models_dir,
            page_extractor=page_extractor,
            model_lock=self._model_lock,
            pdf_timeout=pdf_timeout,
            can_embed=self._can_embed,
        )

    def _can_embed(self):
        return (self._encoder is not None) or (self.models_dir / 'e5' / 'model.onnx').is_file()

    def start_worker(self):
        self.worker.start()

    def stop_worker(self, timeout=10.0):
        self.worker.stop(timeout=timeout)

    def wait_for_indexing(self, timeout=30.0):
        return self.worker.wait_for_idle(timeout=timeout)

    @contextmanager
    def _open(self):
        lib = Library(self.data_dir)
        try:
            yield lib
        finally:
            lib.db.close()

    def _get_encoder(self):
        if self._encoder is None:
            self._encoder = Encoder(models_dir=self.models_dir)
        return self._encoder

    def _index_signature(self, db):
        items = tuple(db.execute("""SELECT r.item_id, i.kind, r.id, r.digest, i.title,
            coalesce(s.relative_path, ''), coalesce(w.citation_key, ''), coalesce(w.doi, '')
            FROM current_revision r JOIN item i ON i.id=r.item_id
            LEFT JOIN sync_file s ON s.item_id=i.id
            LEFT JOIN item_work a ON a.item_id=i.id AND a.relation='identifies'
            LEFT JOIN work w ON w.id=a.work_id
            WHERE i.kind IN ('document','note') ORDER BY r.item_id""").fetchall())
        tags_sig = tuple(db.execute(
            'SELECT item_id, tag_id FROM item_tag ORDER BY item_id, tag_id'
        ).fetchall())
        emb_count = db.execute(
            'SELECT count(*) FROM embedding WHERE model_id=?', (MODEL_ID,)
        ).fetchone()[0]
        structured_path = self.data_dir / 'structured.db'
        if structured_path.is_file():
            st = structured_path.stat()
            structured_sig = (st.st_mtime_ns, st.st_size)
        else:
            structured_sig = None
        return (items, tags_sig, emb_count, structured_sig)

    def _tags_for_items(self, db, item_ids):
        if not item_ids:
            return {}
        placeholders = ','.join('?' for _ in item_ids)
        mapping = {item_id: [] for item_id in item_ids}
        rows = db.execute(f"""SELECT it.item_id, t.name
            FROM item_tag it JOIN tag t ON t.id=it.tag_id
            WHERE it.item_id IN ({placeholders})
            ORDER BY t.name""", tuple(item_ids)).fetchall()
        for item_id, name in rows:
            mapping[item_id].append(name)
        return mapping

    def list_tags(self):
        with self._open() as lib:
            rows = lib.db.execute("""SELECT t.name, count(DISTINCT it.item_id)
                FROM tag t JOIN item_tag it ON it.tag_id=t.id
                GROUP BY t.id ORDER BY t.name""").fetchall()
            return {'total': len(rows), 'tags': [{'name': n, 'count': c} for n, c in rows]}

    def _keys_for_items(self, db, item_ids):
        if not item_ids:
            return {}
        placeholders = ','.join('?' for _ in item_ids)
        mapping = {item_id: [] for item_id in item_ids}
        rows = db.execute(f"""SELECT a.item_id, w.citation_key
            FROM item_work a JOIN work w ON w.id=a.work_id
            WHERE a.item_id IN ({placeholders})
            ORDER BY w.citation_key""", tuple(item_ids)).fetchall()
        for item_id, key in rows:
            mapping[item_id].append(key)
        return mapping

    def _models_status(self):
        e5_ok = (self.models_dir / 'e5' / 'model.onnx').is_file()
        from structured import reranker_available
        cross_ok = reranker_available(self.models_dir) or (self._reranker is not None)
        return {'e5': e5_ok, 'cross': cross_ok}

    def health(self):
        with self._open() as lib:
            db = lib.db
            version = db.execute('PRAGMA user_version').fetchone()[0]
            items = db.execute('SELECT count(*) FROM item').fetchone()[0]
            works = db.execute('SELECT count(*) FROM work').fetchone()[0]
            pending = db.execute("""SELECT count(*) FROM extraction x
                JOIN current_revision r ON r.id=x.revision_id
                WHERE x.status IN ('pending','working')""").fetchone()[0]
            failed = db.execute("""SELECT count(*) FROM extraction x
                JOIN current_revision r ON r.id=x.revision_id
                WHERE x.status='error'""").fetchone()[0]
            return {
                'status': 'ok',
                'schema_version': version,
                'items': items,
                'works': works,
                'pending_extractions': pending,
                'failed_extractions': failed,
                'worker': self.worker.status(),
                'models': self._models_status(),
            }

    def register_folder(self, device_name, label, device_id=None):
        device_clean = (device_name or '').strip()
        label_clean = (label or '').strip()
        if not label_clean:
            raise ValueError('Rótulo da pasta é obrigatório')
        if device_id is None and not device_clean:
            raise ValueError('Nome do dispositivo é obrigatório')
        with self._open() as lib:
            try:
                return lib.register_folder(device_clean, label_clean, device_id=device_id)
            except KeyError as exc:
                raise NotFoundError('Dispositivo desconhecido') from exc
            except sqlite3.IntegrityError as exc:
                raise ConflictError('Pasta já cadastrada para este dispositivo') from exc

    def get_folder_owner(self, folder_id):
        with self._open() as lib:
            row = lib.db.execute(
                'SELECT device_id FROM folder WHERE id=? AND enabled=1', (folder_id,)
            ).fetchone()
            return row[0] if row else None

    def list_folders(self, device_id=None):
        with self._open() as lib:
            if device_id:
                rows = lib.db.execute("""SELECT f.id, f.device_id, d.name, f.label, f.enabled, d.last_seen
                    FROM folder f JOIN device d ON d.id=f.device_id
                    WHERE f.device_id=?
                    ORDER BY d.name, f.label""", (device_id,)).fetchall()
            else:
                rows = lib.db.execute("""SELECT f.id, f.device_id, d.name, f.label, f.enabled, d.last_seen
                    FROM folder f JOIN device d ON d.id=f.device_id
                    ORDER BY d.name, f.label""").fetchall()
            return [
                {
                    'folder_id': folder_id,
                    'device_id': dev_id,
                    'device_name': device_name,
                    'label': label,
                    'enabled': bool(enabled),
                    'last_seen': last_seen,
                }
                for folder_id, dev_id, device_name, label, enabled, last_seen in rows
            ]

    def import_file(self, folder_id, relative_path, data, sha256, base_version=0, citation_keys=()):
        if not folder_id or not folder_id.strip():
            raise ValueError('Identificador da pasta é obrigatório')
        if base_version < 0:
            raise ValueError('Versão-base inválida')
        if not isinstance(data, (bytes, bytearray)):
            raise ValueError('Conteúdo inválido')
        payload = bytes(data)
        if not payload:
            raise ValueError('Arquivo vazio')
        if len(payload) > MAX_BYTES:
            raise PayloadTooLargeError('Arquivo excede o limite de 32 MiB')
        expected = (sha256 or '').strip().lower()
        keys = _clean_keys(citation_keys)
        path_key = validate_path(relative_path)

        with self._open() as lib:
            db = lib.db
            before = db.execute("""SELECT r.item_id, r.number, r.digest
                FROM sync_file s JOIN current_revision r ON r.item_id=s.item_id
                WHERE s.folder_id=? AND s.path_key=?""", (folder_id, path_key)).fetchone()
            try:
                item_id, revision = import_bytes(
                    lib, folder_id, relative_path, payload, expected, base=base_version, keys=keys
                )
            except VersionConflictError:
                raise
            except PermissionError:
                raise
            except sqlite3.IntegrityError as exc:
                raise ConflictError(f'Conflito de integridade ao importar: {exc}') from exc
            except ValueError as exc:
                if 'outra fonte' in str(exc):
                    raise ConflictError(str(exc)) from exc
                raise

            created = not (before and before[0] == item_id and before[1] == revision and before[2] == expected)
            row = db.execute("""SELECT i.kind, i.title, s.folder_id, s.relative_path,
                r.id, r.digest, o.byte_count, coalesce(x.status, 'pending')
                FROM item i JOIN sync_file s ON s.item_id=i.id
                JOIN revision r ON r.item_id=i.id AND r.number=?
                JOIN object_store o ON o.digest=r.digest
                LEFT JOIN extraction x ON x.revision_id=r.id
                WHERE i.id=?""", (revision, item_id)).fetchone()
            indexed = False
            if row[0] == 'document':
                indexed = db.execute(
                    """SELECT 1 FROM embedding e JOIN chunk c ON c.id=e.chunk_id
                    WHERE c.revision_id=? AND e.model_id=? LIMIT 1""",
                    (row[4], MODEL_ID),
                ).fetchone() is not None
            else:
                indexed = row[7] == 'ready'
            item_keys = self._keys_for_items(db, [item_id]).get(item_id, [])
            item_tags = self._tags_for_items(db, [item_id]).get(item_id, [])
            result = {
                'item_id': item_id,
                'kind': row[0],
                'title': row[1],
                'folder_id': row[2],
                'relative_path': row[3],
                'revision': revision,
                'sha256': row[5],
                'byte_count': row[6],
                'created': created,
                'extraction_status': row[7],
                'indexed': indexed,
                'citation_keys': item_keys,
                'tags': item_tags,
            }
            worker_running = self.worker.status()['running']
            should_enqueue = worker_running and (
                (row[0] == 'document' and row[7] == 'pending')
                or (row[0] == 'note' and self._can_embed())
            )
            rev_id_to_enqueue = row[4]
        if should_enqueue:
            self.worker.enqueue(rev_id_to_enqueue)
        return result

    def _item_summary(self, db, item_id):
        row = db.execute("""SELECT i.id, i.kind, i.title, i.created_at,
            s.folder_id, s.relative_path, s.last_sync,
            r.id, r.number, r.digest, o.byte_count, coalesce(x.status, 'pending')
            FROM item i JOIN current_revision r ON r.item_id=i.id
            JOIN object_store o ON o.digest=r.digest
            LEFT JOIN sync_file s ON s.item_id=i.id
            LEFT JOIN extraction x ON x.revision_id=r.id
            WHERE i.id=?""", (item_id,)).fetchone()
        if not row:
            raise NotFoundError('Item não encontrado')
        item_keys = self._keys_for_items(db, [item_id]).get(item_id, [])
        item_tags = self._tags_for_items(db, [item_id]).get(item_id, [])
        if row[1] == 'document':
            indexed = db.execute(
                """SELECT 1 FROM embedding e JOIN chunk c ON c.id=e.chunk_id
                WHERE c.revision_id=? AND e.model_id=? LIMIT 1""",
                (row[7], MODEL_ID),
            ).fetchone() is not None
        else:
            indexed = row[11] == 'ready'
        return {
            'item_id': row[0],
            'kind': row[1],
            'title': row[2],
            'folder_id': row[4],
            'relative_path': row[5],
            'current_version': row[8],
            'sha256': row[9],
            'byte_count': row[10],
            'extraction_status': row[11],
            'indexed': indexed,
            'citation_keys': item_keys,
            'tags': item_tags,
            'created_at': row[3],
            'last_sync': row[6],
        }

    def list_works(self, q=None):
        query_text = (q or '').strip().casefold()
        with self._open() as lib:
            rows = lib.db.execute("""SELECT w.id, w.citation_key, w.entry_type, w.title,
                w.year, w.doi, w.metadata, count(DISTINCT a.item_id)
                FROM work w LEFT JOIN item_work a ON a.work_id=w.id
                GROUP BY w.id ORDER BY w.citation_key""").fetchall()
            works = []
            for work_id, cite_key, entry_type, title, year, doi, raw_meta, items_count in rows:
                if query_text:
                    haystack = ' '.join([cite_key or '', title or '', doi or '', raw_meta or '']).casefold()
                    if query_text not in haystack:
                        continue
                works.append({
                    'work_id': work_id,
                    'citation_key': cite_key,
                    'entry_type': entry_type,
                    'title': title,
                    'year': year,
                    'doi': doi,
                    'metadata': json.loads(raw_meta or '{}'),
                    'items_count': items_count,
                })
            return {'total': len(works), 'works': works}

    def associate_work(self, item_id, citation_key):
        key = (citation_key or '').strip()
        if not key:
            raise ValueError('Chave bibliográfica é obrigatória')
        with self._open() as lib:
            db = lib.db
            if not db.execute('SELECT 1 FROM item WHERE id=?', (item_id,)).fetchone():
                raise NotFoundError('Item não encontrado')
            if not db.execute('SELECT 1 FROM work WHERE citation_key=?', (key,)).fetchone():
                raise NotFoundError('Referência desconhecida')
            try:
                with db:
                    associate_item(db, item_id, key, remove=False)
            except sqlite3.IntegrityError as exc:
                raise ConflictError('Documento já associado a outra referência') from exc
            return self._item_summary(db, item_id)

    def disassociate_work(self, item_id, citation_key):
        key = (citation_key or '').strip()
        if not key:
            raise ValueError('Chave bibliográfica é obrigatória')
        with self._open() as lib:
            db = lib.db
            if not db.execute('SELECT 1 FROM item WHERE id=?', (item_id,)).fetchone():
                raise NotFoundError('Item não encontrado')
            if not db.execute('SELECT 1 FROM work WHERE citation_key=?', (key,)).fetchone():
                raise NotFoundError('Referência desconhecida')
            with db:
                associate_item(db, item_id, key, remove=True)
            return self._item_summary(db, item_id)

    def reindex_item(self, item_id):
        with self._open() as lib:
            db = lib.db
            row = db.execute("""SELECT i.kind, r.id, r.number, coalesce(x.status, 'pending')
                FROM item i JOIN current_revision r ON r.item_id=i.id
                LEFT JOIN extraction x ON x.revision_id=r.id
                WHERE i.id=?""", (item_id,)).fetchone()
            if not row:
                raise NotFoundError('Item não encontrado')
            kind, rev_id, number, ext_status = row
            if kind != 'document':
                raise ValueError('Apenas documentos PDF podem ser reindexados.')
            if ext_status == 'working':
                raise ConflictError('Revisão já está em processamento')
            with db:
                db.execute(
                    "UPDATE extraction SET status='pending', error=NULL WHERE revision_id=?",
                    (rev_id,),
                )
        queued = bool(self.worker.status()['running'])
        if queued:
            self.worker.enqueue(rev_id)
        return {
            'item_id': item_id,
            'revision': number,
            'revision_id': rev_id,
            'extraction_status': 'pending',
            'queued': queued,
        }

    def list_items(self, folder_id=None, kind=None, citation_key=None, tag=None, q=None, limit=100, offset=0):
        if kind is not None and kind not in MEDIA_TYPES:
            raise ValueError('Tipo inválido. Use note, document ou bibliography.')
        if not 1 <= limit <= 500 or offset < 0:
            raise ValueError('Parâmetros de paginação inválidos.')
        with self._open() as lib:
            db = lib.db
            clauses = []
            params = []
            if folder_id:
                clauses.append('s.folder_id=?')
                params.append(folder_id)
            if kind:
                clauses.append('i.kind=?')
                params.append(kind)
            if citation_key:
                clauses.append("""EXISTS(SELECT 1 FROM item_work a
                    JOIN work w ON w.id=a.work_id
                    WHERE a.item_id=i.id AND w.citation_key=?)""")
                params.append(citation_key)
            tag_clean = (tag or '').strip().lstrip('#').casefold()
            if tag_clean:
                clauses.append("""EXISTS(SELECT 1 FROM item_tag it
                    JOIN tag t ON t.id=it.tag_id
                    WHERE it.item_id=i.id AND t.name=?)""")
                params.append(tag_clean)
            where = ('WHERE ' + ' AND '.join(clauses)) if clauses else ''
            rows = db.execute(f"""SELECT i.id, i.kind, i.title, i.created_at,
                s.folder_id, s.relative_path, s.last_sync,
                r.id, r.number, r.digest, o.byte_count, coalesce(x.status, 'pending')
                FROM item i JOIN current_revision r ON r.item_id=i.id
                JOIN object_store o ON o.digest=r.digest
                LEFT JOIN sync_file s ON s.item_id=i.id
                LEFT JOIN extraction x ON x.revision_id=r.id
                {where}
                ORDER BY coalesce(s.relative_path, i.title), i.id""", tuple(params)).fetchall()
            keys_map = self._keys_for_items(db, [r[0] for r in rows])
            tags_map = self._tags_for_items(db, [r[0] for r in rows])
            indexed_docs = {
                rev_id for (rev_id,) in db.execute(
                    """SELECT DISTINCT c.revision_id FROM embedding e
                    JOIN chunk c ON c.id=e.chunk_id WHERE e.model_id=?""",
                    (MODEL_ID,),
                ).fetchall()
            }
            query_text = (q or '').strip().casefold()
            note_hits = set()
            if query_text:
                note_hits = {row[0] for row in lib.search(q.strip())}

            items = []
            for row in rows:
                item_id, item_kind, title, created_at, fld, rel_path, last_sync, rev_id, number, digest, byte_count, ext_status = row
                item_keys = keys_map.get(item_id, [])
                item_tags = tags_map.get(item_id, [])
                if query_text:
                    haystack = ' '.join([title or '', rel_path or '', ' '.join(item_keys), ' '.join(item_tags)]).casefold()
                    if query_text not in haystack and item_id not in note_hits:
                        continue
                indexed = (rev_id in indexed_docs) if item_kind == 'document' else (ext_status == 'ready')
                items.append({
                    'item_id': item_id,
                    'kind': item_kind,
                    'title': title,
                    'folder_id': fld,
                    'relative_path': rel_path,
                    'current_version': number,
                    'sha256': digest,
                    'byte_count': byte_count,
                    'extraction_status': ext_status,
                    'indexed': indexed,
                    'citation_keys': item_keys,
                    'tags': item_tags,
                    'created_at': created_at,
                    'last_sync': last_sync,
                })
            total = len(items)
            return {
                'total': total,
                'limit': limit,
                'offset': offset,
                'items': items[offset:offset + limit],
            }

    def get_item_versions(self, item_id):
        with self._open() as lib:
            db = lib.db
            item = db.execute(
                """SELECT i.id, i.kind, i.title, s.folder_id, s.relative_path
                FROM item i LEFT JOIN sync_file s ON s.item_id=i.id WHERE i.id=?""",
                (item_id,),
            ).fetchone()
            if not item:
                raise NotFoundError('Item não encontrado')
            rows = db.execute("""SELECT r.number, r.digest, o.byte_count, r.created_at,
                coalesce(x.status, 'pending'), x.error
                FROM revision r JOIN object_store o ON o.digest=r.digest
                LEFT JOIN extraction x ON x.revision_id=r.id
                WHERE r.item_id=? ORDER BY r.number ASC""", (item_id,)).fetchall()
            versions = [
                {
                    'revision': number,
                    'sha256': digest,
                    'byte_count': byte_count,
                    'created_at': created_at,
                    'extraction_status': status,
                    'error': error,
                }
                for number, digest, byte_count, created_at, status, error in rows
            ]
            return {
                'item_id': item[0],
                'kind': item[1],
                'title': item[2],
                'folder_id': item[3],
                'relative_path': item[4],
                'current_version': versions[-1]['revision'] if versions else 0,
                'versions': versions,
            }

    def get_version_content(self, item_id, version_number):
        if version_number < 1:
            raise ValueError('Número de revisão inválido')
        with self._open() as lib:
            meta_row = lib.db.execute("""SELECT i.kind, s.relative_path, r.digest
                FROM revision r JOIN item i ON i.id=r.item_id
                LEFT JOIN sync_file s ON s.item_id=i.id
                WHERE r.item_id=? AND r.number=?""", (item_id, version_number)).fetchone()
            if not meta_row:
                raise NotFoundError('Versão não encontrada')
            data = lib.read_version(item_id, version_number)
            kind, rel_path, digest = meta_row
            filename = Path(rel_path).name if rel_path else f'{item_id}-v{version_number}'
            return data, {
                'item_id': item_id,
                'revision': version_number,
                'kind': kind,
                'relative_path': rel_path,
                'filename': filename,
                'sha256': digest,
                'media_type': MEDIA_TYPES.get(kind, 'application/octet-stream'),
            }

    def _resolve_scope(self, db, citation_key, doi):
        key = (citation_key or '').strip() or None
        doi_clean = (doi or '').strip() or None
        if not doi_clean:
            return key, True
        row = db.execute('SELECT citation_key FROM work WHERE doi=? COLLATE NOCASE', (doi_clean,)).fetchone()
        if not row:
            return None, False
        doi_key = row[0]
        if key and key != doi_key:
            return None, False
        return doi_key, True

    def _search_notes(self, db, lib, query, effective_key, limit, allowed_items=None):
        import re
        raw_hits = lib.search(query)
        if not raw_hits:
            tokens = [t for t in re.findall(r'\w{2,}', query.casefold()) if t not in ('de', 'do', 'da', 'dos', 'das', 'em', 'no', 'na', 'um', 'uma', 'para', 'com', 'por', 'que')]
            if tokens:
                expr = ' OR '.join('"' + t.replace('"', '""') + '"' for t in tokens[:24])
                raw_hits = db.execute('''SELECT r.item_id, r.number, c.content FROM search
                    JOIN chunk c ON c.id=search.rowid JOIN current_revision r ON r.id=c.revision_id
                    JOIN item i ON i.id=r.item_id
                    WHERE i.kind='note' AND search MATCH ? ORDER BY bm25(search) LIMIT 30''', (expr,)).fetchall()
        if not raw_hits:
            return []
        item_ids = list({item_id for item_id, _, _ in raw_hits})
        placeholders = ','.join('?' for _ in item_ids)
        meta = {
            row[0]: (row[1], row[2])
            for row in db.execute(f"""SELECT i.id, i.title, coalesce(s.relative_path,'')
                FROM item i LEFT JOIN sync_file s ON s.item_id=i.id
                WHERE i.id IN ({placeholders}) AND i.kind='note'""", tuple(item_ids)).fetchall()
        }
        keys_map = self._keys_for_items(db, item_ids)
        tags_map = self._tags_for_items(db, item_ids)
        dois_map = dict(db.execute('SELECT citation_key, doi FROM work').fetchall())
        results = []
        for item_id, revision, content in raw_hits:
            if item_id not in meta:
                continue
            if allowed_items is not None and item_id not in allowed_items:
                continue
            item_keys = keys_map.get(item_id, [])
            if effective_key and effective_key not in item_keys:
                continue
            chosen_key = effective_key if effective_key else (item_keys[0] if item_keys else '')
            results.append({
                'item_id': item_id,
                'kind': 'note',
                'relative_path': meta[item_id][1],
                'tags': tags_map.get(item_id, []),
                'revision': revision,
                'title': meta[item_id][0],
                'citation_key': chosen_key,
                'doi': dois_map.get(chosen_key) if chosen_key else None,
                'page': None,
                'ocr': False,
                'extraction_mode': 'nota',
                'text': content,
                'context': None,
                'score': None,
                'rrf': None,
                'logit': None,
                'warning': None,
            })
            if len(results) >= limit:
                break
        return results

    def search(self, query, mode='hybrid', citation_key=None, doi=None, limit=5, scope='all', tag=None):
        if mode not in SEARCH_MODES:
            raise ValueError(f'Modo inválido. Use um de: {", ".join(SEARCH_MODES)}.')
        if scope not in SEARCH_SCOPES:
            raise ValueError(f'Escopo inválido. Use um de: {", ".join(SEARCH_SCOPES)}.')
        if not 1 <= limit <= 20:
            raise ValueError('Limite deve estar entre 1 e 20.')
        clean_query = (query or '').strip()
        tag_clean = (tag or '').strip().lstrip('#').casefold() or None
        effective_scope = 'notes' if mode == 'notes' else scope
        base_response = {
            'query': clean_query,
            'mode': mode,
            'scope': effective_scope,
            'tag': tag_clean,
            'citation_key': (citation_key or '').strip() or None,
            'doi': (doi or '').strip() or None,
            'index_ready': True,
            'insufficient_evidence': False,
            'warning': None,
            'results': [],
        }
        if not clean_query:
            return base_response

        with self._search_lock:
            with self._open() as lib:
                effective_key, matched = self._resolve_scope(lib.db, citation_key, doi)
                if not matched:
                    return base_response
                base_response['citation_key'] = effective_key

                allowed_items = None
                if tag_clean:
                    allowed_items = {
                        row[0] for row in lib.db.execute("""SELECT it.item_id
                            FROM item_tag it JOIN tag t ON t.id=it.tag_id
                            WHERE t.name=?""", (tag_clean,)).fetchall()
                    }
                    if not allowed_items:
                        return base_response

                if mode == 'notes':
                    has_note_emb = lib.db.execute("""SELECT 1 FROM embedding e
                        JOIN chunk c ON c.id=e.chunk_id
                        JOIN current_revision r ON r.id=c.revision_id
                        JOIN item i ON i.id=r.item_id
                        WHERE i.kind='note' AND e.model_id=? LIMIT 1""", (MODEL_ID,)).fetchone() is not None
                    if not has_note_emb or not self._can_embed():
                        base_response['results'] = self._search_notes(
                            lib.db, lib, clean_query, effective_key, limit, allowed_items=allowed_items
                        )
                        return base_response

                sig = self._index_signature(lib.db)
                if self._search_engine is None or self._search_sig != sig:
                    try:
                        with self._model_lock:
                            encoder = self._get_encoder()
                        engine = Search(lib, encoder)
                    except ValueError:
                        if effective_scope in ('all', 'notes'):
                            base_response['results'] = self._search_notes(
                                lib.db, lib, clean_query, effective_key, limit, allowed_items=allowed_items
                            )
                            return base_response
                        base_response['index_ready'] = False
                        return base_response
                    engine.catalog = None
                    engine.reranker = self._reranker
                    self._search_engine = engine
                    self._search_sig = sig
                    self._refined_engine = None
                    self._refined_sig = None

                engine = self._search_engine
                if self._reranker is not None:
                    engine.reranker = self._reranker

                refined_ready = False
                if mode in ('refined', 'paragraphs') and effective_scope != 'notes':
                    if self._refined_engine is None or self._refined_sig != sig:
                        from structured import Refined
                        try:
                            self._refined_engine = Refined(lib, models_dir=self.models_dir)
                        except ValueError:
                            self._refined_engine = None
                        else:
                            self._refined_sig = sig
                    refined_ready = self._refined_engine is not None
                    if not refined_ready and effective_scope == 'documents':
                        base_response['index_ready'] = False
                        return base_response
                    engine.structured = self._refined_engine

                use_rerank = mode == 'rerank'
                if use_rerank and self._reranker is None:
                    from structured import reranker_available
                    if not reranker_available(self.models_dir):
                        use_rerank = False
                        mode = 'hybrid'
                        base_response['mode'] = 'hybrid'

                revisions = dict(lib.db.execute('SELECT item_id, number FROM current_revision').fetchall())
                dois = dict(lib.db.execute('SELECT citation_key, doi FROM work').fetchall())
                kinds_map = dict(lib.db.execute('SELECT id, kind FROM item').fetchall())
                paths_map = dict(lib.db.execute('SELECT item_id, relative_path FROM sync_file').fetchall())
                all_tags = self._tags_for_items(lib.db, list(kinds_map.keys()))

                try:
                    with self._model_lock:
                        if mode == 'notes' or effective_scope == 'notes':
                            raw_hits = engine.find(
                                clean_query,
                                k=limit,
                                key=effective_key,
                                hybrid=True,
                                scope='notes',
                                allowed_items=allowed_items,
                            )
                        elif mode in ('paragraphs', 'refined') and refined_ready:
                            doc_hits = self._refined_engine.find(
                                engine, clean_query, limit, effective_key,
                                use_reranker=(mode == 'refined'),
                            )
                            if allowed_items is not None:
                                doc_hits = [h for h in doc_hits if h['item'] in allowed_items]
                            if effective_scope == 'documents':
                                raw_hits = doc_hits
                            else:
                                note_hits = engine.find(
                                    clean_query,
                                    k=limit,
                                    key=effective_key,
                                    hybrid=True,
                                    scope='notes',
                                    allowed_items=allowed_items,
                                )
                                if mode == 'paragraphs':
                                    raw_hits = sorted(
                                        doc_hits + note_hits,
                                        key=lambda h: h.get('rrf', h.get('score', 0.0)),
                                        reverse=True,
                                    )[:limit]
                                else:
                                    raw_hits = (doc_hits + note_hits)[:limit] if doc_hits else note_hits[:limit]
                        else:
                            raw_hits = engine.find(
                                clean_query,
                                k=limit,
                                key=effective_key,
                                hybrid=(mode in ('hybrid', 'paragraphs', 'refined')),
                                rerank=use_rerank,
                                scope=effective_scope,
                                allowed_items=allowed_items,
                            )
                finally:
                    engine.catalog = None
                    if engine.reranker is not None and self._reranker is None:
                        self._reranker = engine.reranker

        insufficient = bool(raw_hits and raw_hits[0].get('insufficient'))
        top_warning = (
            'Possível evidência insuficiente. Confira a fonte antes de citar.'
            if insufficient else None
        )
        results = []
        for hit in raw_hits:
            item_id = hit['item']
            cite = hit.get('key') or ''
            kind = hit.get('kind') or kinds_map.get(item_id, 'document')
            is_refined = 'core' in hit
            context = None
            if is_refined:
                context = {
                    'section': hit.get('section') or '',
                    'before': hit.get('before') or '',
                    'after': hit.get('after') or '',
                    'expanded': hit['text'],
                }
            results.append({
                'item_id': item_id,
                'kind': kind,
                'relative_path': hit.get('relative_path') or paths_map.get(item_id, ''),
                'tags': all_tags.get(item_id, []),
                'revision': revisions.get(item_id),
                'title': hit['title'],
                'citation_key': cite,
                'doi': dois.get(cite) if cite else None,
                'page': hit['page'],
                'ocr': hit.get('mode') == 'OCR',
                'extraction_mode': hit.get('mode') or ('nota' if kind == 'note' else 'texto'),
                'text': hit['core'] if is_refined else hit['text'],
                'context': context,
                'score': hit.get('score'),
                'rrf': hit.get('rrf'),
                'logit': hit.get('logit'),
                'warning': top_warning if hit.get('insufficient') else None,
            })

        base_response['insufficient_evidence'] = insufficient
        base_response['warning'] = top_warning
        base_response['results'] = results
        return base_response
