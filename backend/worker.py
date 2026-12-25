"""Processamento assíncrono por revisão de PDF com proteção contra revisões obsoletas."""
from collections import deque
from contextlib import nullcontext
import json
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import threading

from config import get_settings
from library import Library
from semantic import DIM, MODEL, MODEL_ID, VERSION, clean, fragments
from structured import FORMAT, segment_pages

DEFAULT_PDF_TIMEOUT = 120


def _extract_in_subprocess(src_path, cache_dir, models_dir=None, timeout=DEFAULT_PDF_TIMEOUT):
    child = Path(__file__).with_name('pdf_extract_child.py')
    resolved_models = Path(models_dir) if models_dir is not None else get_settings().models_dir
    cmd = [
        sys.executable, '-B', '-X', 'utf8', str(child),
        str(src_path), str(cache_dir), '--models', str(resolved_models),
    ]
    try:
        proc = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding='utf-8',
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f'Extração do PDF excedeu o tempo limite de {timeout}s') from exc
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or '').strip().splitlines()
        msg = detail[-1] if detail else f'código {proc.returncode}'
        raise RuntimeError(f'Falha no subprocesso de extração de PDF: {msg[:300]}')
    lines = [line.strip() for line in (proc.stdout or '').splitlines() if line.strip()]
    if not lines:
        raise RuntimeError('Subprocesso de extração não retornou metadados')
    info = json.loads(lines[-1])
    count = int(info.get('pages', 0))
    if count < 0:
        raise RuntimeError('Contagem de páginas inválida')
    extracted = []
    for i in range(1, count + 1):
        out = Path(cache_dir) / f'{i:04}.json'
        mode, text = json.loads(out.read_text(encoding='utf-8'))
        extracted.append((i, mode, text))
    return extracted


def _record_error(data_dir, revision_id, message):
    lib = Library(data_dir)
    try:
        with lib.db:
            lib.db.execute(
                "UPDATE extraction SET status='error', error=? WHERE revision_id=?",
                (str(message)[:1000], revision_id),
            )
    finally:
        lib.db.close()


def _write_structured(data_dir, digest, structured_blocks, passage_vectors):
    if not structured_blocks:
        return
    db = sqlite3.connect(Path(data_dir) / 'structured.db', timeout=10.0)
    try:
        db.execute('PRAGMA busy_timeout=10000')
        with db:
            db.execute('''CREATE TABLE IF NOT EXISTS passages(
                digest TEXT, fmt TEXT, pos INTEGER, page INTEGER, mode TEXT, heading TEXT,
                body TEXT, before_text TEXT, after_text TEXT, vector BLOB,
                PRIMARY KEY(digest,fmt,pos))''')
            db.execute('DELETE FROM passages WHERE digest=? AND fmt=?', (digest, FORMAT))
            db.executemany(
                'INSERT INTO passages VALUES(?,?,?,?,?,?,?,?,?,?)',
                [
                    (digest, FORMAT, i, *b, v.tobytes())
                    for i, (b, v) in enumerate(zip(structured_blocks, passage_vectors, strict=True))
                ],
            )
    finally:
        db.close()


def index_pdf_revision(data_dir, revision_id, get_encoder, models_dir=None,
                       page_extractor=None, model_lock=None, pdf_timeout=DEFAULT_PDF_TIMEOUT):
    """Processa uma revisão de PDF em três fases sem segurar lock do SQLite durante OCR/ONNX."""
    root = Path(data_dir)
    try:
        # Fase 1: claim rápido da revisão e verificação de integridade.
        lib = Library(root)
        try:
            row = lib.db.execute("""SELECT r.item_id, r.number, r.digest, i.kind, i.archived_at,
                (SELECT c.id FROM current_revision c WHERE c.item_id=r.item_id)
                FROM revision r JOIN item i ON i.id=r.item_id
                WHERE r.id=?""", (revision_id,)).fetchone()
            if not row:
                return 'skipped'
            item_id, number, digest, kind, archived_at, current_rev_id = row
            if kind != 'document' or archived_at is not None:
                return 'skipped'
            if current_rev_id != revision_id:
                with lib.db:
                    lib.db.execute(
                        """UPDATE extraction SET status='error',
                        error='Revisão substituída por versão mais recente'
                        WHERE revision_id=? AND status IN ('pending','working')""",
                        (revision_id,),
                    )
                return 'superseded'
            with lib.db:
                lib.db.execute('BEGIN IMMEDIATE')
                lib.db.execute(
                    "UPDATE extraction SET status='working', error=NULL WHERE revision_id=?",
                    (revision_id,),
                )
            lib.read_version(item_id, number)
        finally:
            lib.db.close()

        # Fase 2: extração, fragmentação e geração de embeddings fora do SQLite.
        src_path = root / 'objects' / digest
        cache_dir = root / 'pages' / digest
        if page_extractor is not None:
            extracted = page_extractor(src_path, cache_dir, models_dir)
        else:
            extracted = _extract_in_subprocess(
                src_path, cache_dir, models_dir=models_dir, timeout=pdf_timeout
            )

        blocks = []
        whole = ''
        for page_num, mode, raw in extracted:
            text = clean(raw)
            for start, part in fragments(text):
                offset = len(whole) + start
                blocks.append((revision_id, len(blocks), part, mode, page_num, page_num, offset, offset + len(part)))
            whole += text + '\n'
        if not blocks:
            raise ValueError('PDF sem texto recuperável')

        structured_blocks = list(segment_pages([(m, raw) for _, m, raw in extracted]))

        lock_ctx = model_lock if model_lock is not None else nullcontext()
        with lock_ctx:
            encoder = get_encoder()
            chunk_vectors = encoder.encode([b[2] for b in blocks], 'passage')
            passage_vectors = (
                encoder.encode([(' '.join([b[2], b[3]])).strip() for b in structured_blocks], 'passage')
                if structured_blocks else []
            )

        # Fase 3: checagem de revisão atual antes de publicar structured.db e library.db.
        lib = Library(root)
        try:
            cur = lib.db.execute(
                'SELECT id FROM current_revision WHERE item_id=?', (item_id,)
            ).fetchone()
            if not cur or cur[0] != revision_id:
                with lib.db:
                    lib.db.execute(
                        """UPDATE extraction SET status='error',
                        error='Revisão substituída durante o processamento'
                        WHERE revision_id=?""",
                        (revision_id,),
                    )
                return 'superseded'
        finally:
            lib.db.close()

        _write_structured(root, digest, structured_blocks, passage_vectors)

        lib = Library(root)
        try:
            with lib.db:
                lib.db.execute('BEGIN IMMEDIATE')
                cur = lib.db.execute(
                    'SELECT id FROM current_revision WHERE item_id=?', (item_id,)
                ).fetchone()
                if not cur or cur[0] != revision_id:
                    lib.db.execute(
                        """UPDATE extraction SET status='error',
                        error='Revisão substituída durante o processamento'
                        WHERE revision_id=?""",
                        (revision_id,),
                    )
                    return 'superseded'
                lib.db.execute(
                    'INSERT OR IGNORE INTO embedding_model VALUES(?,?,?,?)',
                    (MODEL_ID, MODEL, VERSION, DIM),
                )
                lib.db.execute('DELETE FROM chunk WHERE revision_id=?', (revision_id,))
                for values, vector in zip(blocks, chunk_vectors, strict=True):
                    cid = lib.db.execute(
                        '''INSERT INTO chunk(revision_id,position,content,section,page_start,
                        page_end,start_offset,end_offset) VALUES(?,?,?,?,?,?,?,?)''',
                        values,
                    ).lastrowid
                    lib.db.execute(
                        'INSERT INTO embedding VALUES(?,?,?,?)',
                        (cid, MODEL_ID, DIM, vector.tobytes()),
                    )
                lib.db.execute(
                    "UPDATE extraction SET text_content=?, status='ready', error=NULL WHERE revision_id=?",
                    (whole, revision_id),
                )
            return 'ready'
        finally:
            lib.db.close()
    except Exception as exc:
        try:
            _record_error(root, revision_id, exc)
        except Exception:
            pass
        return 'error'


def chunk_markdown_note(text):
    """Divide uma nota Markdown em trechos por seção/parágrafo para FTS5 e embeddings."""
    raw = text.lstrip('\ufeff')
    body = raw
    if raw.startswith('---'):
        match = re.match(r'^---[ \t]*\r?\n[\s\S]*?\r?\n---[ \t]*(?:\r?\n|$)', raw)
        if match:
            body = raw[match.end():]
    body = body.replace('\r\n', '\n').strip()
    if not body:
        body = raw.strip()
    if not body:
        return []

    chunks = []
    section = ''
    buffer = []

    def flush():
        piece = '\n\n'.join(buffer).strip()
        buffer.clear()
        if not piece:
            return
        if len(piece) <= 850:
            chunks.append((section, piece))
        else:
            start = 0
            while start < len(piece):
                end = min(len(piece), start + 760)
                if end < len(piece):
                    stop = max(piece.rfind(p, start + 420, end) for p in ('. ', '? ', '! ', '\n'))
                    if stop >= 0:
                        end = stop + 1
                part = piece[start:end].strip()
                if part:
                    chunks.append((section, part))
                if end >= len(piece):
                    break
                start = end

    for block in re.split(r'\n{2,}', body):
        stripped = block.strip()
        if not stripped:
            continue
        heading_match = re.match(r'^(#{1,3})[ \t]+(.+)$', stripped)
        if heading_match and '\n' not in stripped:
            flush()
            section = heading_match.group(2).strip()
            continue
        if buffer and sum(len(x) for x in buffer) + len(stripped) > 700:
            flush()
        buffer.append(stripped)
    flush()

    if not chunks:
        return [('', body)]
    return chunks


def index_note_revision(data_dir, revision_id, get_encoder, model_lock=None):
    """Gera embeddings E5 para a revisão atual de uma nota Markdown sem bloquear FTS5."""
    root = Path(data_dir)
    lib = Library(root)
    try:
        row = lib.db.execute("""SELECT r.item_id, i.kind, i.archived_at, x.text_content,
            (SELECT c.id FROM current_revision c WHERE c.item_id=r.item_id)
            FROM revision r JOIN item i ON i.id=r.item_id
            LEFT JOIN extraction x ON x.revision_id=r.id
            WHERE r.id=?""", (revision_id,)).fetchone()
        if not row:
            return 'skipped'
        item_id, kind, archived_at, text_content, current_rev_id = row
        if kind != 'note' or archived_at is not None:
            return 'skipped'
        if current_rev_id != revision_id:
            return 'superseded'
        if not text_content or not text_content.strip():
            return 'skipped'
    finally:
        lib.db.close()

    blocks = chunk_markdown_note(text_content)
    if not blocks:
        return 'skipped'

    lock_ctx = model_lock if model_lock is not None else nullcontext()
    try:
        with lock_ctx:
            encoder = get_encoder()
            texts = [f'{sec}\n{part}'.strip() if sec else part for sec, part in blocks]
            vectors = encoder.encode(texts, 'passage')
    except (FileNotFoundError, OSError, ValueError):
        return 'skipped'

    lib = Library(root)
    try:
        with lib.db:
            lib.db.execute('BEGIN IMMEDIATE')
            cur = lib.db.execute(
                'SELECT id FROM current_revision WHERE item_id=?', (item_id,)
            ).fetchone()
            if not cur or cur[0] != revision_id:
                return 'superseded'
            lib.db.execute(
                'INSERT OR IGNORE INTO embedding_model VALUES(?,?,?,?)',
                (MODEL_ID, MODEL, VERSION, DIM),
            )
            lib.db.execute('DELETE FROM chunk WHERE revision_id=?', (revision_id,))
            for pos, ((sec, part), vector) in enumerate(zip(blocks, vectors, strict=True)):
                cid = lib.db.execute(
                    'INSERT INTO chunk(revision_id,position,content,section) VALUES(?,?,?,?)',
                    (revision_id, pos, part, sec or None),
                ).lastrowid
                lib.db.execute(
                    'INSERT INTO embedding VALUES(?,?,?,?)',
                    (cid, MODEL_ID, DIM, vector.tobytes()),
                )
            lib.db.execute(
                "UPDATE extraction SET status='ready', error=NULL WHERE revision_id=?",
                (revision_id,),
            )
        return 'ready'
    finally:
        lib.db.close()


class IndexingWorker:
    """Fila serializada em segundo plano para indexação de PDFs e notas."""

    def __init__(self, data_dir, get_encoder, models_dir=None, page_extractor=None,
                 model_lock=None, pdf_timeout=DEFAULT_PDF_TIMEOUT, can_embed=None):
        self.data_dir = Path(data_dir)
        self.get_encoder = get_encoder
        self.models_dir = models_dir
        self.page_extractor = page_extractor
        self.model_lock = model_lock
        self.pdf_timeout = pdf_timeout
        self.can_embed = can_embed or (lambda: True)
        self._cond = threading.Condition()
        self._queue = deque()
        self._queued_set = set()
        self._active_rev = None
        self._stop = False
        self._thread = None

    def _recover_pending(self):
        lib = Library(self.data_dir)
        try:
            with lib.db:
                lib.db.execute("""UPDATE extraction SET status='pending', error=NULL
                    WHERE status='working' AND revision_id IN (
                        SELECT r.id FROM current_revision r
                        JOIN item i ON i.id=r.item_id WHERE i.kind='document'
                    )""")
                lib.db.execute("""UPDATE extraction SET status='error',
                    error='Interrompida após substituição por revisão mais recente'
                    WHERE status='working' AND revision_id NOT IN (
                        SELECT r.id FROM current_revision r
                        JOIN item i ON i.id=r.item_id WHERE i.kind='document'
                    )""")
            pending_docs = [
                rev_id for (rev_id,) in lib.db.execute("""SELECT r.id
                    FROM current_revision r
                    JOIN item i ON i.id=r.item_id
                    JOIN extraction x ON x.revision_id=r.id
                    WHERE i.kind='document' AND i.archived_at IS NULL AND x.status='pending'
                    ORDER BY r.id ASC""").fetchall()
            ]
            pending_notes = []
            if self.can_embed():
                pending_notes = [
                    rev_id for (rev_id,) in lib.db.execute("""SELECT r.id
                        FROM current_revision r
                        JOIN item i ON i.id=r.item_id
                        WHERE i.kind='note' AND i.archived_at IS NULL AND NOT EXISTS (
                            SELECT 1 FROM embedding e JOIN chunk c ON c.id=e.chunk_id
                            WHERE c.revision_id=r.id AND e.model_id=?
                        )
                        ORDER BY r.id ASC""", (MODEL_ID,)).fetchall()
                ]
        finally:
            lib.db.close()
        with self._cond:
            for rev_id in pending_docs + pending_notes:
                if rev_id not in self._queued_set and rev_id != self._active_rev:
                    self._queue.append(rev_id)
                    self._queued_set.add(rev_id)
            self._cond.notify_all()

    def start(self):
        with self._cond:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop = False
        self._recover_pending()
        with self._cond:
            if self._thread is not None and self._thread.is_alive():
                return
            self._thread = threading.Thread(target=self._run, name='repertorio-indexer', daemon=True)
            self._thread.start()

    def enqueue(self, revision_id):
        with self._cond:
            if revision_id not in self._queued_set and revision_id != self._active_rev:
                self._queue.append(revision_id)
                self._queued_set.add(revision_id)
                self._cond.notify_all()

    def wait_for_idle(self, timeout=30.0):
        with self._cond:
            return self._cond.wait_for(
                lambda: not self._queue and self._active_rev is None,
                timeout=timeout,
            )

    def stop(self, timeout=10.0):
        with self._cond:
            self._stop = True
            self._cond.notify_all()
            thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout)
        with self._cond:
            self._thread = None

    def status(self):
        with self._cond:
            running = self._thread is not None and self._thread.is_alive() and not self._stop
            return {
                'running': running,
                'queued': len(self._queue),
                'active_revision_id': self._active_rev,
            }

    def _run(self):
        while True:
            with self._cond:
                while not self._queue and not self._stop:
                    self._cond.wait()
                if self._stop:
                    self._active_rev = None
                    self._cond.notify_all()
                    return
                rev_id = self._queue.popleft()
                self._queued_set.discard(rev_id)
                self._active_rev = rev_id
            try:
                kind = None
                lib = Library(self.data_dir)
                try:
                    row = lib.db.execute(
                        'SELECT i.kind FROM revision r JOIN item i ON i.id=r.item_id WHERE r.id=?',
                        (rev_id,),
                    ).fetchone()
                    kind = row[0] if row else None
                finally:
                    lib.db.close()

                if kind == 'note':
                    index_note_revision(
                        data_dir=self.data_dir,
                        revision_id=rev_id,
                        get_encoder=self.get_encoder,
                        model_lock=self.model_lock,
                    )
                elif kind == 'document':
                    index_pdf_revision(
                        data_dir=self.data_dir,
                        revision_id=rev_id,
                        get_encoder=self.get_encoder,
                        models_dir=self.models_dir,
                        page_extractor=self.page_extractor,
                        model_lock=self.model_lock,
                        pdf_timeout=self.pdf_timeout,
                    )
            finally:
                with self._cond:
                    self._active_rev = None
                    self._cond.notify_all()
