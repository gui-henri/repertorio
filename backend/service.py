"""Camada de serviço thread-safe sobre Library e os motores de busca locais."""
from contextlib import contextmanager
import json
from pathlib import Path
import re
import sqlite3
import threading
import unicodedata
from uuid import uuid4

from catalog import associate_item, import_bytes
from config import bootstrap_paths, get_settings
from library import KIND_BY_EXT, Library, VersionConflictError, validate_path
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


def _fold_text(text):
    cleaned = re.sub(r'\\[`\'^"~=.uvHcdbkr]\s*(?=[A-Za-z])', '', text or '')
    cleaned = re.sub(r'[{}]', '', cleaned)
    decomposed = unicodedata.normalize('NFKD', cleaned)
    stripped = ''.join(ch for ch in decomposed if unicodedata.category(ch) != 'Mn')
    return ' '.join(stripped.casefold().split())


def _author_matches(query_author, metadata):
    target = _fold_text(query_author)
    if not target:
        return True
    raw_names = ' and '.join(str(metadata.get(field) or '') for field in ('author', 'editor') if metadata.get(field))
    if not raw_names:
        return False
    folded_all = _fold_text(raw_names)
    if target in folded_all:
        return True
    query_tokens = re.findall(r'\w+', target)
    if not query_tokens:
        return False
    for entry in re.split(r'\s+and\s+', raw_names, flags=re.I):
        entry_tokens = set(re.findall(r'\w+', _fold_text(entry)))
        if all(tok in entry_tokens for tok in query_tokens):
            return True
    return False


def _clean_tags(tag=None, tags=None):
    raw_items = []
    if tag is not None:
        raw_items.append(tag)
    if tags is not None:
        if isinstance(tags, str):
            raw_items.extend(tags.split(','))
        else:
            raw_items.extend(tags)
    result = []
    seen = set()
    for raw in raw_items:
        clean = str(raw or '').strip().lstrip('#').strip().casefold()
        if clean and clean not in seen:
            seen.add(clean)
            result.append(clean)
    return result


_CITATION_SELECT_SQL = """SELECT co.id, co.doc_key, co.doc_path, co.citation_key, co.work_id,
    co.source_item_id, co.source_revision_id, co.source_revision,
    cr.number, i.archived_at, co.source_kind, co.source_title,
    COALESCE(NULLIF(s.relative_path, ''), co.source_relative_path),
    co.page, co.excerpt, co.context, co.ocr, co.extraction_mode,
    co.anchor_prefix, co.anchor_suffix, co.anchor_sentence,
    co.anchor_offset, co.anchor_occurrence, co.created_at, co.updated_at
FROM citation_occurrence co
LEFT JOIN item i ON i.id = co.source_item_id
LEFT JOIN current_revision cr ON cr.item_id = co.source_item_id
LEFT JOIN sync_file s ON s.item_id = co.source_item_id"""


def _normalize_doc_path(doc_path):
    if not isinstance(doc_path, str):
        raise ValueError('Caminho do documento inválido.')
    raw = unicodedata.normalize('NFC', doc_path.strip())
    if not raw or len(raw) > 1024 or any(ord(c) < 32 for c in raw):
        raise ValueError('Caminho do documento inválido.')
    converted = raw.replace('\\', '/')
    has_unc_prefix = len(converted) >= 3 and converted.startswith('//') and converted[2] != '/'
    collapsed = re.sub(r'/+', '/', converted)
    if has_unc_prefix and not collapsed.startswith('//'):
        collapsed = '/' + collapsed
    if len(collapsed) > 1 and not (len(collapsed) == 3 and collapsed[1:3] == ':/') and collapsed != '//':
        collapsed = collapsed.rstrip('/')
        if has_unc_prefix and not collapsed.startswith('//'):
            collapsed = '/' + collapsed
    if not collapsed:
        raise ValueError('Caminho do documento inválido.')
    return collapsed, collapsed.casefold()


def _normalize_context(context):
    if context is None:
        return '{}'
    if not isinstance(context, dict):
        raise ValueError('Contexto deve ser um objeto JSON.')
    return json.dumps(context, ensure_ascii=False)


def _validate_positive_int_or_none(value, label):
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f'{label} inválido.')
    return value


def _validate_non_negative_int(value, label):
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f'{label} inválido.')
    return value


def _serialize_citation_row(row):
    raw_ctx = row[15] or '{}'
    parsed_ctx = json.loads(raw_ctx) if raw_ctx else {}
    return {
        'id': row[0],
        'doc_key': row[1],
        'doc_path': row[2],
        'citation_key': row[3],
        'work_id': row[4],
        'source_item_id': row[5],
        'source_revision_id': row[6],
        'source_revision': row[7],
        'source_current_revision': row[8],
        'source_archived': row[9] is not None,
        'source_kind': row[10],
        'source_title': row[11],
        'source_relative_path': row[12],
        'page': row[13],
        'excerpt': row[14],
        'context': parsed_ctx if parsed_ctx else None,
        'ocr': bool(row[16]),
        'extraction_mode': row[17],
        'anchor': {
            'prefix': row[18],
            'suffix': row[19],
            'sentence': row[20],
            'offset': row[21],
            'occurrence': row[22],
        },
        'created_at': row[23],
        'updated_at': row[24],
    }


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
            WHERE i.kind IN ('document','note') AND i.archived_at IS NULL ORDER BY r.item_id""").fetchall())
        tags_sig = tuple(db.execute(
            """SELECT it.item_id, it.tag_id FROM item_tag it
            JOIN item i ON i.id=it.item_id
            WHERE i.archived_at IS NULL
            ORDER BY it.item_id, it.tag_id"""
        ).fetchall())
        works_sig = tuple(db.execute(
            """SELECT a.item_id, a.relation, w.citation_key, w.year, coalesce(w.doi, ''), w.metadata
            FROM item_work a
            JOIN work w ON w.id=a.work_id
            JOIN item i ON i.id=a.item_id
            WHERE i.archived_at IS NULL
            ORDER BY a.item_id, a.relation, w.citation_key"""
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
        return (items, tags_sig, works_sig, emb_count, structured_sig)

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

    def list_tags(self, include_archived=False):
        with self._open() as lib:
            rows = lib.db.execute("""SELECT t.name, count(DISTINCT it.item_id)
                FROM tag t JOIN item_tag it ON it.tag_id=t.id
                JOIN item i ON i.id=it.item_id
                WHERE (? OR i.archived_at IS NULL)
                GROUP BY t.id ORDER BY t.name""", (1 if include_archived else 0,)).fetchall()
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
            items = db.execute('SELECT count(*) FROM item WHERE archived_at IS NULL').fetchone()[0]
            archived_items = db.execute('SELECT count(*) FROM item WHERE archived_at IS NOT NULL').fetchone()[0]
            works = db.execute('SELECT count(*) FROM work').fetchone()[0]
            pending = db.execute("""SELECT count(*) FROM extraction x
                JOIN current_revision r ON r.id=x.revision_id
                JOIN item i ON i.id=r.item_id
                WHERE i.archived_at IS NULL AND x.status IN ('pending','working')""").fetchone()[0]
            failed = db.execute("""SELECT count(*) FROM extraction x
                JOIN current_revision r ON r.id=x.revision_id
                JOIN item i ON i.id=r.item_id
                WHERE i.archived_at IS NULL AND x.status='error'""").fetchone()[0]
            return {
                'status': 'ok',
                'schema_version': version,
                'items': items,
                'archived_items': archived_items,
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

    def get_item_folder_owner(self, item_id):
        with self._open() as lib:
            row = lib.db.execute(
                """SELECT f.device_id FROM item i
                LEFT JOIN sync_file s ON s.item_id=i.id
                LEFT JOIN folder f ON f.id=s.folder_id AND f.enabled=1
                WHERE i.id=?""",
                (item_id,),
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
                WHERE s.folder_id=? AND s.path_key=? AND s.active=1""", (folder_id, path_key)).fetchone()
            archived_before = None if before else db.execute("""SELECT r.item_id, r.number, r.digest
                FROM sync_file s JOIN item i ON i.id=s.item_id
                JOIN current_revision r ON r.item_id=s.item_id
                WHERE s.folder_id=? AND s.path_key=? AND s.active=0
                  AND i.archived_at IS NOT NULL AND r.digest=?""",
                (folder_id, path_key, expected)).fetchall()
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

            already_same = bool(before and before[0] == item_id and before[1] == revision and before[2] == expected)
            restored_same = bool(
                archived_before and len(archived_before) == 1
                and archived_before[0][0] == item_id and archived_before[0][1] == revision
            )
            created = not (already_same or restored_same)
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
                'archived': False,
                'archived_at': None,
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
        row = db.execute("""SELECT i.id, i.kind, i.title, i.created_at, i.archived_at,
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
                (row[8], MODEL_ID),
            ).fetchone() is not None
        else:
            indexed = row[12] == 'ready'
        return {
            'item_id': row[0],
            'kind': row[1],
            'title': row[2],
            'folder_id': row[5],
            'relative_path': row[6],
            'current_version': row[9],
            'sha256': row[10],
            'byte_count': row[11],
            'extraction_status': row[12],
            'indexed': indexed,
            'citation_keys': item_keys,
            'tags': item_tags,
            'archived': row[4] is not None,
            'archived_at': row[4],
            'created_at': row[3],
            'last_sync': row[7],
        }

    def list_works(self, q=None):
        query_text = (q or '').strip().casefold()
        with self._open() as lib:
            rows = lib.db.execute("""SELECT w.id, w.citation_key, w.entry_type, w.title,
                w.year, w.doi, w.metadata, count(DISTINCT i.id)
                FROM work w
                LEFT JOIN item_work a ON a.work_id=w.id
                LEFT JOIN item i ON i.id=a.item_id AND i.archived_at IS NULL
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

    def _should_enqueue_item(self, db, item_id):
        if not self.worker.status()['running']:
            return None
        row = db.execute("""SELECT i.kind, r.id, coalesce(x.status, 'pending')
            FROM item i JOIN current_revision r ON r.item_id=i.id
            LEFT JOIN extraction x ON x.revision_id=r.id
            WHERE i.id=? AND i.archived_at IS NULL""", (item_id,)).fetchone()
        if not row:
            return None
        kind, rev_id, ext_status = row
        if kind == 'document' and ext_status == 'pending':
            return rev_id
        if kind == 'note' and self._can_embed():
            has_emb = db.execute(
                """SELECT 1 FROM embedding e JOIN chunk c ON c.id=e.chunk_id
                WHERE c.revision_id=? AND e.model_id=? LIMIT 1""",
                (rev_id, MODEL_ID),
            ).fetchone() is not None
            if not has_emb:
                return rev_id
        return None

    def move_item(self, item_id, relative_path, expected_sha256=None, folder_id=None):
        expected = (expected_sha256 or '').strip().lower() or None
        with self._open() as lib:
            try:
                lib.move_item(item_id, relative_path, folder_id=folder_id, expected_digest=expected)
            except KeyError as exc:
                raise NotFoundError('Item não encontrado') from exc
            except sqlite3.IntegrityError as exc:
                raise ConflictError(str(exc)) from exc
            except ValueError as exc:
                msg = str(exc)
                if 'arquivado' in msg or 'Digest divergente' in msg:
                    raise ConflictError(msg) from exc
                raise
            return self._item_summary(lib.db, item_id)

    def archive_item(self, item_id, folder_id=None):
        with self._open() as lib:
            try:
                changed = lib.archive_item(item_id, folder_id=folder_id)
            except KeyError as exc:
                raise NotFoundError('Item não encontrado') from exc
            summary = self._item_summary(lib.db, item_id)
            summary['changed'] = changed
            return summary

    def restore_item(self, item_id, relative_path=None, folder_id=None):
        with self._open() as lib:
            try:
                was_archived = lib.restore_item(item_id, relative_path=relative_path, folder_id=folder_id)
            except KeyError as exc:
                raise NotFoundError('Item não encontrado') from exc
            except sqlite3.IntegrityError as exc:
                raise ConflictError(str(exc)) from exc
            summary = self._item_summary(lib.db, item_id)
            summary['restored'] = was_archived
            rev_id_to_enqueue = self._should_enqueue_item(lib.db, item_id)
        if rev_id_to_enqueue is not None:
            self.worker.enqueue(rev_id_to_enqueue)
        return summary

    def reconcile_folder(self, folder_id, files, root_available=True, allow_mass_archive=False):
        if not folder_id or not folder_id.strip():
            raise ValueError('Identificador da pasta é obrigatório')
        present_by_key = {}
        if root_available:
            for entry in files or ():
                rel = entry['relative_path'] if isinstance(entry, dict) else entry.relative_path
                raw_sha = entry['sha256'] if isinstance(entry, dict) else entry.sha256
                key = validate_path(rel)
                kind = KIND_BY_EXT.get(Path(key).suffix)
                if not kind:
                    raise ValueError(f'Tipo de arquivo inválido: {rel}')
                sha = (raw_sha or '').strip().lower()
                if len(sha) != 64 or any(c not in '0123456789abcdef' for c in sha):
                    raise ValueError(f'SHA-256 inválido para {rel}')
                if key in present_by_key:
                    raise ValueError(f'Caminho duplicado na reconciliação: {rel}')
                present_by_key[key] = (rel, sha, kind)

        moved = []
        restored = []
        archived = []
        ambiguous = []
        mass_archive_blocked = False
        block_reason = None
        enqueue_ids = []

        def _update_title_on_move(db, item_id, kind, old_rel, new_rel):
            old_stem = Path(old_rel).stem
            row = db.execute('SELECT title FROM item WHERE id=?', (item_id,)).fetchone()
            if row and row[0] == old_stem:
                has_id_work = (
                    kind == 'document' and db.execute(
                        "SELECT 1 FROM item_work WHERE item_id=? AND relation='identifies'",
                        (item_id,),
                    ).fetchone() is not None
                )
                if not has_id_work:
                    db.execute('UPDATE item SET title=? WHERE id=?', (Path(new_rel).stem, item_id))

        with self._open() as lib:
            db = lib.db
            with db:
                db.execute('BEGIN IMMEDIATE')
                if not db.execute('SELECT 1 FROM folder WHERE id=? AND enabled=1', (folder_id,)).fetchone():
                    raise PermissionError('Pasta desconhecida ou desativada')

                if not root_available:
                    return {
                        'folder_id': folder_id,
                        'moved': [],
                        'restored': [],
                        'archived': [],
                        'ambiguous': [],
                        'mass_archive_blocked': True,
                        'block_reason': 'folder_unavailable',
                    }

                active_items = db.execute("""SELECT s.item_id, s.relative_path, s.path_key, i.kind,
                    r.number, r.digest
                    FROM sync_file s
                    JOIN item i ON i.id=s.item_id
                    JOIN current_revision r ON r.item_id=s.item_id
                    WHERE s.folder_id=? AND s.active=1 AND i.archived_at IS NULL""",
                    (folder_id,)).fetchall()
                archived_items = db.execute("""SELECT s.item_id, s.relative_path, s.path_key, i.kind,
                    r.number, r.digest
                    FROM sync_file s
                    JOIN item i ON i.id=s.item_id
                    JOIN current_revision r ON r.item_id=s.item_id
                    WHERE s.folder_id=? AND s.active=0 AND i.archived_at IS NOT NULL""",
                    (folder_id,)).fetchall()

                matched_active_ids = set()
                matched_present_keys = set()
                restored_ids = set()

                # 1) Correspondência pelo mesmo path_key (incluindo renomeação só de maiúsculas/minúsculas).
                for item_id, old_rel, path_key, kind, rev, digest in active_items:
                    if path_key in present_by_key:
                        matched_active_ids.add(item_id)
                        matched_present_keys.add(path_key)
                        new_rel, _new_sha, new_kind = present_by_key[path_key]
                        if new_rel != old_rel and new_kind == kind:
                            db.execute(
                                'UPDATE sync_file SET relative_path=?, last_sync=CURRENT_TIMESTAMP WHERE item_id=?',
                                (new_rel, item_id),
                            )
                            _update_title_on_move(db, item_id, kind, old_rel, new_rel)
                            moved.append({
                                'item_id': item_id,
                                'old_relative_path': old_rel,
                                'relative_path': new_rel,
                                'revision': rev,
                                'sha256': digest,
                            })

                # 2) Mover/renomear estritamente 1-para-1 entre ativos ausentes e novos caminhos por (kind, sha256).
                missing_by_sig = {}
                for item in active_items:
                    if item[0] not in matched_active_ids:
                        missing_by_sig.setdefault((item[3], item[5]), []).append(item)

                new_by_sig = {}
                for key, val in present_by_key.items():
                    if key not in matched_present_keys:
                        new_by_sig.setdefault((val[2], val[1]), []).append((key, val))

                for sig, m_list in missing_by_sig.items():
                    n_list = new_by_sig.get(sig, [])
                    if len(m_list) == 1 and len(n_list) == 1:
                        item_id, old_rel, _old_key, kind, rev, digest = m_list[0]
                        new_key, (new_rel, _new_sha, _new_kind) = n_list[0]
                        db.execute(
                            '''UPDATE sync_file SET relative_path=?, path_key=?, last_sync=CURRENT_TIMESTAMP
                            WHERE item_id=?''',
                            (new_rel, new_key, item_id),
                        )
                        _update_title_on_move(db, item_id, kind, old_rel, new_rel)
                        matched_active_ids.add(item_id)
                        matched_present_keys.add(new_key)
                        moved.append({
                            'item_id': item_id,
                            'old_relative_path': old_rel,
                            'relative_path': new_rel,
                            'revision': rev,
                            'sha256': digest,
                        })
                    elif len(n_list) > 0:
                        ambiguous.append({
                            'kind': sig[0],
                            'sha256': sig[1],
                            'missing_paths': [m[1] for m in m_list],
                            'candidate_paths': [val[0] for _, val in n_list],
                        })

                # 3) Restauração automática de itens arquivados.
                # 3a) Mesmo caminho normalizado + mesmo tipo e conteúdo (correspondência única entre arquivados).
                arch_by_path_sig = {}
                for arch in archived_items:
                    arch_by_path_sig.setdefault((arch[2], arch[3], arch[5]), []).append(arch)

                for new_key, (new_rel, new_sha, new_kind) in list(present_by_key.items()):
                    if new_key in matched_present_keys:
                        continue
                    matches = arch_by_path_sig.get((new_key, new_kind, new_sha), [])
                    if len(matches) == 1:
                        arch_id, old_rel, _old_key, _kind, rev, digest = matches[0]
                        if arch_id in restored_ids:
                            continue
                        db.execute(
                            '''UPDATE sync_file SET relative_path=?, path_key=?, last_sync=CURRENT_TIMESTAMP
                            WHERE item_id=?''',
                            (new_rel, new_key, arch_id),
                        )
                        db.execute('UPDATE item SET archived_at=NULL WHERE id=?', (arch_id,))
                        restored_ids.add(arch_id)
                        matched_present_keys.add(new_key)
                        restored.append({
                            'item_id': arch_id,
                            'old_relative_path': old_rel,
                            'relative_path': new_rel,
                            'revision': rev,
                            'sha256': digest,
                        })

                # 3b) Caminho diferente apenas se único entre arquivados, único entre novos e ausente entre ativos.
                active_sigs = {(a[3], a[5]) for a in active_items}
                arch_by_sig = {}
                for arch in archived_items:
                    if arch[0] not in restored_ids:
                        arch_by_sig.setdefault((arch[3], arch[5]), []).append(arch)

                rem_new_by_sig = {}
                for new_key, val in present_by_key.items():
                    if new_key not in matched_present_keys:
                        rem_new_by_sig.setdefault((val[2], val[1]), []).append((new_key, val))

                for sig, n_list in rem_new_by_sig.items():
                    a_list = arch_by_sig.get(sig, [])
                    if len(a_list) == 1 and len(n_list) == 1 and sig not in active_sigs:
                        arch_id, old_rel, _old_key, kind, rev, digest = a_list[0]
                        new_key, (new_rel, _new_sha, _new_kind) = n_list[0]
                        db.execute(
                            '''UPDATE sync_file SET relative_path=?, path_key=?, last_sync=CURRENT_TIMESTAMP
                            WHERE item_id=?''',
                            (new_rel, new_key, arch_id),
                        )
                        _update_title_on_move(db, arch_id, kind, old_rel, new_rel)
                        db.execute('UPDATE item SET archived_at=NULL WHERE id=?', (arch_id,))
                        restored_ids.add(arch_id)
                        matched_present_keys.add(new_key)
                        restored.append({
                            'item_id': arch_id,
                            'old_relative_path': old_rel,
                            'relative_path': new_rel,
                            'revision': rev,
                            'sha256': digest,
                        })

                # 4) Arquivamento seguro dos ativos ausentes (com trava contra arquivamento em massa).
                to_archive = [a for a in active_items if a[0] not in matched_active_ids]
                total_active = len(active_items)
                if to_archive and not allow_mass_archive:
                    if total_active >= 2 and len(present_by_key) == 0:
                        mass_archive_blocked = True
                        block_reason = 'empty_snapshot'
                    elif len(to_archive) >= 5 and (len(to_archive) / total_active) >= 0.8:
                        mass_archive_blocked = True
                        block_reason = 'mass_archive_threshold'

                if not mass_archive_blocked:
                    for item_id, old_rel, _old_key, _kind, rev, digest in to_archive:
                        db.execute(
                            'UPDATE item SET archived_at=COALESCE(archived_at, CURRENT_TIMESTAMP) WHERE id=?',
                            (item_id,),
                        )
                        archived.append({
                            'item_id': item_id,
                            'relative_path': old_rel,
                            'revision': rev,
                            'sha256': digest,
                        })

                db.execute(
                    'UPDATE device SET last_seen=CURRENT_TIMESTAMP WHERE id=(SELECT device_id FROM folder WHERE id=?)',
                    (folder_id,),
                )

            for r in restored:
                rev_id = self._should_enqueue_item(db, r['item_id'])
                if rev_id is not None:
                    enqueue_ids.append(rev_id)

        for rev_id in enqueue_ids:
            self.worker.enqueue(rev_id)

        return {
            'folder_id': folder_id,
            'moved': moved,
            'restored': restored,
            'archived': archived,
            'ambiguous': ambiguous,
            'mass_archive_blocked': mass_archive_blocked,
            'block_reason': block_reason,
        }

    def reindex_item(self, item_id):
        with self._open() as lib:
            db = lib.db
            row = db.execute("""SELECT i.kind, i.archived_at, r.id, r.number, coalesce(x.status, 'pending')
                FROM item i JOIN current_revision r ON r.item_id=i.id
                LEFT JOIN extraction x ON x.revision_id=r.id
                WHERE i.id=?""", (item_id,)).fetchone()
            if not row:
                raise NotFoundError('Item não encontrado')
            kind, archived_at, rev_id, number, ext_status = row
            if archived_at is not None:
                raise ConflictError('Restaure o item antes de reindexar.')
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

    def list_items(self, folder_id=None, kind=None, citation_key=None, tag=None, q=None,
                   include_archived=False, archived_only=False, limit=100, offset=0):
        if kind is not None and kind not in MEDIA_TYPES:
            raise ValueError('Tipo inválido. Use note, document ou bibliography.')
        if not 1 <= limit <= 500 or offset < 0:
            raise ValueError('Parâmetros de paginação inválidos.')
        with self._open() as lib:
            db = lib.db
            clauses = []
            params = []
            if archived_only:
                clauses.append('i.archived_at IS NOT NULL')
            elif not include_archived:
                clauses.append('i.archived_at IS NULL')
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
            rows = db.execute(f"""SELECT i.id, i.kind, i.title, i.created_at, i.archived_at,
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
                note_hits = {
                    row[0] for row in lib.search(
                        q.strip(), include_archived=(include_archived or archived_only)
                    )
                }

            items = []
            for row in rows:
                item_id, item_kind, title, created_at, archived_at, fld, rel_path, last_sync, rev_id, number, digest, byte_count, ext_status = row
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
                    'archived': archived_at is not None,
                    'archived_at': archived_at,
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
                """SELECT i.id, i.kind, i.title, s.folder_id, s.relative_path, i.archived_at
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
                'archived': item[5] is not None,
                'archived_at': item[5],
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

    def _resolve_filters(self, db, citation_key, doi, author, year, effective_tags):
        effective_key, matched = self._resolve_scope(db, citation_key, doi)
        if not matched:
            return None, None, None, False

        author_folded = _fold_text(author)
        work_items = None
        matching_work_keys = None
        if effective_key or author_folded or year is not None:
            work_ids = []
            matching_work_keys = set()
            for work_id, cite_key, w_year, raw_meta in db.execute(
                'SELECT id, citation_key, year, metadata FROM work'
            ).fetchall():
                if effective_key and cite_key != effective_key:
                    continue
                meta = json.loads(raw_meta or '{}')
                if year is not None:
                    resolved_year = w_year
                    if resolved_year is None:
                        raw_year = str(meta.get('year', '')).strip()
                        resolved_year = int(raw_year) if re.fullmatch(r'\d{1,4}', raw_year) else None
                    if resolved_year != year:
                        continue
                if author_folded and not _author_matches(author, meta):
                    continue
                work_ids.append(work_id)
                matching_work_keys.add(cite_key)
            if not work_ids:
                return effective_key, set(), set(), True
            placeholders = ','.join('?' for _ in work_ids)
            work_items = {
                row[0] for row in db.execute(
                    f"""SELECT DISTINCT a.item_id
                    FROM item_work a JOIN item i ON i.id=a.item_id
                    WHERE a.work_id IN ({placeholders}) AND i.archived_at IS NULL""",
                    tuple(work_ids),
                ).fetchall()
            }

        tag_items = None
        if effective_tags:
            placeholders = ','.join('?' for _ in effective_tags)
            tag_items = {
                row[0] for row in db.execute(
                    f"""SELECT it.item_id
                    FROM item_tag it JOIN tag t ON t.id=it.tag_id
                    JOIN item i ON i.id=it.item_id
                    WHERE t.name IN ({placeholders}) AND i.archived_at IS NULL
                    GROUP BY it.item_id
                    HAVING count(DISTINCT t.name)=?""",
                    (*effective_tags, len(effective_tags)),
                ).fetchall()
            }

        if work_items is not None and tag_items is not None:
            allowed_items = work_items & tag_items
        elif work_items is not None:
            allowed_items = work_items
        elif tag_items is not None:
            allowed_items = tag_items
        else:
            allowed_items = None
        return effective_key, allowed_items, matching_work_keys, True

    def _search_notes(self, db, lib, query, effective_key, limit, allowed_items=None, matching_work_keys=None):
        if allowed_items is not None and not allowed_items:
            return []
        where_parts = ["i.kind='note'", "i.archived_at IS NULL", "search MATCH ?"]
        filter_params = []
        if allowed_items is not None:
            placeholders = ','.join('?' for _ in allowed_items)
            where_parts.append(f"r.item_id IN ({placeholders})")
            filter_params.extend(sorted(allowed_items))
        where_sql = ' AND '.join(where_parts)
        fetch_limit = max(limit * 10, 50)

        phrase_expr = '"' + query.replace('"', '""') + '"'
        raw_hits = db.execute(
            f'''SELECT r.item_id, r.number, c.content FROM search
            JOIN chunk c ON c.id=search.rowid JOIN current_revision r ON r.id=c.revision_id
            JOIN item i ON i.id=r.item_id
            WHERE {where_sql} ORDER BY rank, c.id LIMIT ?''',
            (phrase_expr, *filter_params, fetch_limit),
        ).fetchall()
        if not raw_hits:
            tokens = [t for t in re.findall(r'\w{2,}', query.casefold()) if t not in ('de', 'do', 'da', 'dos', 'das', 'em', 'no', 'na', 'um', 'uma', 'para', 'com', 'por', 'que')]
            if tokens:
                expr = ' OR '.join('"' + t.replace('"', '""') + '"' for t in tokens[:24])
                raw_hits = db.execute(
                    f'''SELECT r.item_id, r.number, c.content FROM search
                    JOIN chunk c ON c.id=search.rowid JOIN current_revision r ON r.id=c.revision_id
                    JOIN item i ON i.id=r.item_id
                    WHERE {where_sql} ORDER BY bm25(search), c.id LIMIT ?''',
                    (expr, *filter_params, fetch_limit),
                ).fetchall()
        if not raw_hits:
            return []
        item_ids = list({item_id for item_id, _, _ in raw_hits})
        placeholders = ','.join('?' for _ in item_ids)
        meta = {
            row[0]: (row[1], row[2])
            for row in db.execute(f"""SELECT i.id, i.title, coalesce(s.relative_path,'')
                FROM item i LEFT JOIN sync_file s ON s.item_id=i.id
                WHERE i.id IN ({placeholders}) AND i.kind='note' AND i.archived_at IS NULL""", tuple(item_ids)).fetchall()
        }
        keys_map = self._keys_for_items(db, item_ids)
        tags_map = self._tags_for_items(db, item_ids)
        dois_map = dict(db.execute('SELECT citation_key, doi FROM work').fetchall())
        results = []
        note_counts = {}
        seen_note_texts = set()
        seen_global_texts = set()
        for item_id, revision, content in raw_hits:
            if item_id not in meta:
                continue
            item_keys = keys_map.get(item_id, [])
            if effective_key and effective_key not in item_keys:
                continue
            normalized = ' '.join((content or '').casefold().split())
            if note_counts.get(item_id, 0) >= 2 or (item_id, normalized) in seen_note_texts:
                continue
            if len(normalized) >= 24 and normalized in seen_global_texts:
                continue
            seen_note_texts.add((item_id, normalized))
            if len(normalized) >= 24:
                seen_global_texts.add(normalized)
            note_counts[item_id] = note_counts.get(item_id, 0) + 1
            if effective_key:
                chosen_key = effective_key
            elif matching_work_keys:
                chosen_key = next((k for k in item_keys if k in matching_work_keys), item_keys[0] if item_keys else '')
            else:
                chosen_key = item_keys[0] if item_keys else ''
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

    def search(self, query, mode='hybrid', citation_key=None, doi=None, limit=5, scope='all', tag=None,
               tags=None, author=None, year=None):
        if mode not in SEARCH_MODES:
            raise ValueError(f'Modo inválido. Use um de: {", ".join(SEARCH_MODES)}.')
        if scope not in SEARCH_SCOPES:
            raise ValueError(f'Escopo inválido. Use um de: {", ".join(SEARCH_SCOPES)}.')
        if not 1 <= limit <= 20:
            raise ValueError('Limite deve estar entre 1 e 20.')
        if year is not None and (isinstance(year, bool) or not isinstance(year, int) or not 1 <= year <= 9999):
            raise ValueError('Ano inválido.')
        clean_query = (query or '').strip()
        effective_tags = _clean_tags(tag=tag, tags=tags)
        tag_compat = effective_tags[0] if len(effective_tags) == 1 else None
        author_clean = (author or '').strip() or None
        effective_scope = 'notes' if mode == 'notes' else scope
        base_response = {
            'query': clean_query,
            'mode': mode,
            'scope': effective_scope,
            'tag': tag_compat,
            'tags': effective_tags or None,
            'author': author_clean,
            'year': year,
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
                effective_key, allowed_items, matching_work_keys, matched = self._resolve_filters(
                    lib.db, citation_key, doi, author_clean, year, effective_tags
                )
                if not matched:
                    return base_response
                base_response['citation_key'] = effective_key
                if allowed_items is not None and not allowed_items:
                    return base_response

                if mode == 'notes':
                    has_note_emb = lib.db.execute("""SELECT 1 FROM embedding e
                        JOIN chunk c ON c.id=e.chunk_id
                        JOIN current_revision r ON r.id=c.revision_id
                        JOIN item i ON i.id=r.item_id
                        WHERE i.kind='note' AND i.archived_at IS NULL AND e.model_id=? LIMIT 1""", (MODEL_ID,)).fetchone() is not None
                    if not has_note_emb or not self._can_embed():
                        base_response['results'] = self._search_notes(
                            lib.db, lib, clean_query, effective_key, limit,
                            allowed_items=allowed_items, matching_work_keys=matching_work_keys,
                        )
                        return base_response

                sig = self._index_signature(lib.db)
                if self._search_engine is None or self._search_sig != sig:
                    try:
                        with self._model_lock:
                            encoder = self._get_encoder()
                        engine = Search(lib, encoder)
                    except ValueError:
                        self._search_engine = None
                        self._search_sig = None
                        self._refined_engine = None
                        self._refined_sig = None
                        if effective_scope in ('all', 'notes'):
                            base_response['results'] = self._search_notes(
                                lib.db, lib, clean_query, effective_key, limit,
                                allowed_items=allowed_items, matching_work_keys=matching_work_keys,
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
                            self._refined_sig = None
                        else:
                            self._refined_sig = sig
                    refined_ready = self._refined_engine is not None
                    if not refined_ready and effective_scope == 'documents':
                        base_response['index_ready'] = False
                        return base_response
                    engine.structured = self._refined_engine

                from structured import reranker_available
                can_rerank = (self._reranker is not None) or reranker_available(self.models_dir)
                use_rerank = mode == 'rerank'
                if use_rerank and not can_rerank:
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
                            rerank_notes = use_rerank or (mode == 'refined' and can_rerank)
                            if rerank_notes and engine.reranker is None:
                                from reranker import Reranker
                                engine.reranker = Reranker(self.models_dir)
                            raw_hits = engine.find(
                                clean_query,
                                k=limit,
                                key=effective_key,
                                hybrid=(mode != 'semantic'),
                                rerank=rerank_notes,
                                scope='notes',
                                allowed_items=allowed_items,
                            )
                        elif mode in ('paragraphs', 'refined') and refined_ready:
                            raw_hits = self._refined_engine.find(
                                engine,
                                clean_query,
                                limit,
                                effective_key,
                                use_reranker=(mode == 'refined'),
                                scope=effective_scope,
                                allowed_items=allowed_items,
                            )
                        else:
                            rerank_fallback = use_rerank or (mode == 'refined' and can_rerank)
                            if rerank_fallback and engine.reranker is None:
                                from reranker import Reranker
                                engine.reranker = Reranker(self.models_dir)
                            raw_hits = engine.find(
                                clean_query,
                                k=limit,
                                key=effective_key,
                                hybrid=(mode in ('hybrid', 'paragraphs', 'refined')),
                                rerank=rerank_fallback,
                                scope=effective_scope,
                                allowed_items=allowed_items,
                            )
                finally:
                    engine.catalog = None
                    if engine.reranker is not None and self._reranker is None:
                        self._reranker = engine.reranker

                if not raw_hits and effective_scope in ('all', 'notes'):
                    if allowed_items is not None:
                        ph = ','.join('?' for _ in allowed_items)
                        has_unembedded_note = lib.db.execute(
                            f"""SELECT 1 FROM current_revision r
                            JOIN item i ON i.id=r.item_id
                            WHERE i.kind='note' AND i.archived_at IS NULL
                            AND i.id IN ({ph})
                            AND NOT EXISTS (
                                SELECT 1 FROM embedding e JOIN chunk c ON c.id=e.chunk_id
                                WHERE c.revision_id=r.id AND e.model_id=?
                            ) LIMIT 1""",
                            (*sorted(allowed_items), MODEL_ID),
                        ).fetchone() is not None
                    else:
                        has_unembedded_note = lib.db.execute(
                            """SELECT 1 FROM current_revision r
                            JOIN item i ON i.id=r.item_id
                            WHERE i.kind='note' AND i.archived_at IS NULL
                            AND NOT EXISTS (
                                SELECT 1 FROM embedding e JOIN chunk c ON c.id=e.chunk_id
                                WHERE c.revision_id=r.id AND e.model_id=?
                            ) LIMIT 1""",
                            (MODEL_ID,),
                        ).fetchone() is not None
                    if has_unembedded_note:
                        base_response['results'] = self._search_notes(
                            lib.db, lib, clean_query, effective_key, limit,
                            allowed_items=allowed_items, matching_work_keys=matching_work_keys,
                        )
                        return base_response

                all_keys = self._keys_for_items(lib.db, [hit['item'] for hit in raw_hits])

        insufficient = bool(raw_hits and raw_hits[0].get('insufficient'))
        top_warning = (
            'Possível evidência insuficiente. Confira a fonte antes de citar.'
            if insufficient else None
        )
        results = []
        for hit in raw_hits:
            item_id = hit['item']
            item_keys = all_keys.get(item_id, [])
            if effective_key and effective_key in item_keys:
                cite = effective_key
            elif matching_work_keys:
                primary = hit.get('key') or ''
                if primary in matching_work_keys:
                    cite = primary
                else:
                    cite = next((k for k in item_keys if k in matching_work_keys), primary or (item_keys[0] if item_keys else ''))
            else:
                cite = hit.get('key') or (item_keys[0] if item_keys else '')
            kind = hit.get('kind') or kinds_map.get(item_id, 'document')
            is_refined = ('core' in hit) and (kind == 'document')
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

    def _resolve_citation_source(self, db, source_item_id, source_revision, source_kind=None,
                                 source_title='', source_relative_path=''):
        if source_kind is not None and source_kind not in ('document', 'note'):
            raise ValueError('Tipo de fonte inválido. Use document ou note.')
        item_id_clean = (source_item_id or '').strip() or None
        rev_num = _validate_positive_int_or_none(source_revision, 'Revisão')
        rel_override = (source_relative_path or '').strip()
        if rel_override:
            validate_path(rel_override)
        if item_id_clean is None:
            kind = source_kind or 'document'
            return (
                None,
                None,
                rev_num,
                kind,
                (source_title or '').strip(),
                rel_override,
            )
        item_row = db.execute(
            """SELECT i.kind, i.title, coalesce(s.relative_path, '')
            FROM item i LEFT JOIN sync_file s ON s.item_id=i.id
            WHERE i.id=?""",
            (item_id_clean,),
        ).fetchone()
        if not item_row:
            raise NotFoundError('Item de origem não encontrado.')
        db_kind, db_title, db_rel_path = item_row
        if db_kind not in ('document', 'note'):
            raise ValueError('O item de origem precisa ser um documento ou uma nota.')
        if source_kind is not None and source_kind != db_kind:
            raise ValueError('Tipo de fonte incompatível com o item de origem.')
        if rev_num is not None:
            rev_row = db.execute(
                'SELECT id, number FROM revision WHERE item_id=? AND number=?',
                (item_id_clean, rev_num),
            ).fetchone()
            if not rev_row:
                raise NotFoundError('Revisão de origem não encontrada.')
            rev_id, resolved_rev = rev_row
        else:
            rev_row = db.execute(
                'SELECT id, number FROM current_revision WHERE item_id=?',
                (item_id_clean,),
            ).fetchone()
            rev_id, resolved_rev = (rev_row[0], rev_row[1]) if rev_row else (None, None)
        resolved_kind = db_kind
        resolved_title = (source_title or '').strip() or db_title or ''
        resolved_rel_path = db_rel_path or rel_override or ''
        return item_id_clean, rev_id, resolved_rev, resolved_kind, resolved_title, resolved_rel_path

    def create_citation_occurrence(
        self,
        doc_path,
        citation_key,
        excerpt,
        source_item_id=None,
        source_revision=None,
        source_kind=None,
        source_title='',
        source_relative_path='',
        page=None,
        context=None,
        ocr=False,
        extraction_mode=None,
        anchor_prefix='',
        anchor_suffix='',
        anchor_sentence='',
        anchor_offset=0,
        anchor_occurrence=0,
    ):
        clean_path, doc_key = _normalize_doc_path(doc_path)
        key_clean = (citation_key or '').strip()
        if not key_clean:
            raise ValueError('Chave bibliográfica é obrigatória.')
        excerpt_clean = str(excerpt if excerpt is not None else '').strip()
        if not excerpt_clean:
            raise ValueError('Trecho da citação é obrigatório.')
        page_val = _validate_positive_int_or_none(page, 'Página')
        offset_val = _validate_non_negative_int(anchor_offset, 'Deslocamento da âncora')
        occ_val = _validate_non_negative_int(anchor_occurrence, 'Índice de ocorrência')
        context_json = _normalize_context(context)
        ocr_flag = 1 if bool(ocr) else 0
        occ_id = str(uuid4())

        with self._open() as lib:
            db = lib.db
            work_row = db.execute(
                'SELECT id FROM work WHERE citation_key=?', (key_clean,)
            ).fetchone()
            work_id = work_row[0] if work_row else None
            (
                resolved_item_id,
                resolved_rev_id,
                resolved_rev,
                resolved_kind,
                resolved_title,
                resolved_rel_path,
            ) = self._resolve_citation_source(
                db,
                source_item_id=source_item_id,
                source_revision=source_revision,
                source_kind=source_kind,
                source_title=source_title,
                source_relative_path=source_relative_path,
            )
            mode_clean = (extraction_mode or '').strip() or (
                'OCR' if ocr_flag else ('nota' if resolved_kind == 'note' else 'texto')
            )
            with db:
                db.execute(
                    """INSERT INTO citation_occurrence(
                        id, doc_key, doc_path, citation_key, work_id,
                        source_item_id, source_revision_id, source_revision,
                        source_kind, source_title, source_relative_path,
                        page, excerpt, context, ocr, extraction_mode,
                        anchor_prefix, anchor_suffix, anchor_sentence,
                        anchor_offset, anchor_occurrence
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        occ_id, doc_key, clean_path, key_clean, work_id,
                        resolved_item_id, resolved_rev_id, resolved_rev,
                        resolved_kind, resolved_title, resolved_rel_path,
                        page_val, excerpt_clean, context_json, ocr_flag, mode_clean,
                        str(anchor_prefix or ''), str(anchor_suffix or ''), str(anchor_sentence or ''),
                        offset_val, occ_val,
                    ),
                )
            row = db.execute(
                f'{_CITATION_SELECT_SQL} WHERE co.id=?', (occ_id,)
            ).fetchone()
            return _serialize_citation_row(row)

    def list_citation_occurrences(self, doc_path=None, citation_key=None, source_item_id=None):
        clauses = []
        params = []
        if doc_path is not None and str(doc_path).strip():
            _clean_path, doc_key = _normalize_doc_path(doc_path)
            clauses.append('co.doc_key=?')
            params.append(doc_key)
        if citation_key is not None and str(citation_key).strip():
            clauses.append('co.citation_key=?')
            params.append(str(citation_key).strip())
        if source_item_id is not None and str(source_item_id).strip():
            clauses.append('co.source_item_id=?')
            params.append(str(source_item_id).strip())
        where = (' WHERE ' + ' AND '.join(clauses)) if clauses else ''
        with self._open() as lib:
            rows = lib.db.execute(
                f"""{_CITATION_SELECT_SQL}{where}
                ORDER BY co.anchor_offset ASC, co.created_at ASC, co.id ASC""",
                tuple(params),
            ).fetchall()
            citations = [_serialize_citation_row(row) for row in rows]
            return {'total': len(citations), 'citations': citations}

    def update_citation_occurrence(self, occurrence_id, updates):
        occ_id = (occurrence_id or '').strip()
        if not occ_id:
            raise ValueError('Identificador da ocorrência inválido.')
        with self._open() as lib:
            db = lib.db
            existing = db.execute(
                """SELECT source_item_id, source_revision_id, source_revision,
                    source_kind, source_title, source_relative_path,
                    page, excerpt, context, ocr, extraction_mode,
                    anchor_prefix, anchor_suffix, anchor_sentence,
                    anchor_offset, anchor_occurrence
                FROM citation_occurrence WHERE id=?""",
                (occ_id,),
            ).fetchone()
            if not existing:
                raise NotFoundError('Ocorrência de citação não encontrada.')
            (
                cur_item_id, cur_rev_id, cur_rev,
                cur_kind, cur_title, cur_rel_path,
                cur_page, cur_excerpt, cur_context, cur_ocr, cur_mode,
                cur_prefix, cur_suffix, cur_sentence,
                cur_offset, cur_occurrence,
            ) = existing

            if 'source_item_id' in updates or 'source_revision' in updates or 'source_kind' in updates:
                next_item_id = updates['source_item_id'] if 'source_item_id' in updates else cur_item_id
                next_rev = updates['source_revision'] if 'source_revision' in updates else (
                    None if ('source_item_id' in updates and updates['source_item_id'] != cur_item_id) else cur_rev
                )
                next_kind = updates['source_kind'] if 'source_kind' in updates else (
                    None if ('source_item_id' in updates and updates['source_item_id'] != cur_item_id) else cur_kind
                )
                next_title = updates['source_title'] if 'source_title' in updates else (
                    '' if ('source_item_id' in updates and updates['source_item_id'] != cur_item_id) else cur_title
                )
                next_rel_path = updates['source_relative_path'] if 'source_relative_path' in updates else (
                    '' if ('source_item_id' in updates and updates['source_item_id'] != cur_item_id) else cur_rel_path
                )
                (
                    cur_item_id, cur_rev_id, cur_rev,
                    cur_kind, cur_title, cur_rel_path,
                ) = self._resolve_citation_source(
                    db,
                    source_item_id=next_item_id,
                    source_revision=next_rev,
                    source_kind=next_kind,
                    source_title=next_title,
                    source_relative_path=next_rel_path,
                )
            else:
                if 'source_title' in updates and updates['source_title'] is not None:
                    cur_title = str(updates['source_title']).strip()
                if 'source_relative_path' in updates and updates['source_relative_path'] is not None:
                    rel_clean = str(updates['source_relative_path']).strip()
                    if rel_clean:
                        validate_path(rel_clean)
                    cur_rel_path = rel_clean

            if 'page' in updates:
                cur_page = _validate_positive_int_or_none(updates['page'], 'Página')
            if 'excerpt' in updates:
                excerpt_clean = str(updates['excerpt'] if updates['excerpt'] is not None else '').strip()
                if not excerpt_clean:
                    raise ValueError('Trecho da citação é obrigatório.')
                cur_excerpt = excerpt_clean
            if 'context' in updates:
                cur_context = _normalize_context(updates['context'])
            if 'ocr' in updates and updates['ocr'] is not None:
                cur_ocr = 1 if bool(updates['ocr']) else 0
            if 'extraction_mode' in updates and updates['extraction_mode'] is not None:
                mode_clean = str(updates['extraction_mode']).strip()
                if mode_clean:
                    cur_mode = mode_clean
            if 'anchor_prefix' in updates and updates['anchor_prefix'] is not None:
                cur_prefix = str(updates['anchor_prefix'])
            if 'anchor_suffix' in updates and updates['anchor_suffix'] is not None:
                cur_suffix = str(updates['anchor_suffix'])
            if 'anchor_sentence' in updates and updates['anchor_sentence'] is not None:
                cur_sentence = str(updates['anchor_sentence'])
            if 'anchor_offset' in updates and updates['anchor_offset'] is not None:
                cur_offset = _validate_non_negative_int(updates['anchor_offset'], 'Deslocamento da âncora')
            if 'anchor_occurrence' in updates and updates['anchor_occurrence'] is not None:
                cur_occurrence = _validate_non_negative_int(updates['anchor_occurrence'], 'Índice de ocorrência')

            with db:
                db.execute(
                    """UPDATE citation_occurrence SET
                        source_item_id=?, source_revision_id=?, source_revision=?,
                        source_kind=?, source_title=?, source_relative_path=?,
                        page=?, excerpt=?, context=?, ocr=?, extraction_mode=?,
                        anchor_prefix=?, anchor_suffix=?, anchor_sentence=?,
                        anchor_offset=?, anchor_occurrence=?,
                        updated_at=CURRENT_TIMESTAMP
                    WHERE id=?""",
                    (
                        cur_item_id, cur_rev_id, cur_rev,
                        cur_kind, cur_title, cur_rel_path,
                        cur_page, cur_excerpt, cur_context, cur_ocr, cur_mode,
                        cur_prefix, cur_suffix, cur_sentence,
                        cur_offset, cur_occurrence,
                        occ_id,
                    ),
                )
            row = db.execute(
                f'{_CITATION_SELECT_SQL} WHERE co.id=?', (occ_id,)
            ).fetchone()
            return _serialize_citation_row(row)

    def delete_citation_occurrence(self, occurrence_id):
        occ_id = (occurrence_id or '').strip()
        if not occ_id:
            raise ValueError('Identificador da ocorrência inválido.')
        with self._open() as lib:
            with lib.db:
                cur = lib.db.execute('DELETE FROM citation_occurrence WHERE id=?', (occ_id,))
            if cur.rowcount == 0:
                raise NotFoundError('Ocorrência de citação não encontrada.')
            return {'deleted': True, 'id': occ_id}
