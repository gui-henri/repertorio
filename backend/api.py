"""API HTTP da Biblioteca Repertório (FastAPI) com autenticação opcional, limites e UI web."""
from collections import deque
from contextlib import asynccontextmanager
import math
import os
from pathlib import Path
import threading
import time
from typing import Literal, Optional
from urllib.parse import quote

from config import bootstrap_paths

bootstrap_paths()

from fastapi import FastAPI, File, Form, Query, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, Response
from pydantic import BaseModel, Field

from auth import AuthStore
from library import VersionConflictError
from service import (
    ConflictError,
    LibraryService,
    MAX_BYTES,
    NotFoundError,
    PayloadTooLargeError,
)

CHUNK_SIZE = 64 * 1024
MAX_IMPORT_CONTENT_LENGTH = 33 * 1024 * 1024
MAX_DEFAULT_CONTENT_LENGTH = 1 * 1024 * 1024
WEB_HTML_PATH = Path(__file__).with_name('web.html')


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name, '').strip().lower()
    if not raw:
        return default
    return raw in ('1', 'true', 'yes', 'sim', 'on')


class SlidingWindowLimiter:
    """Limitador simples de requisições por janela deslizante de 60 segundos."""

    def __init__(self, limit_per_minute: int, window_seconds: float = 60.0):
        self.limit = limit_per_minute
        self.window = window_seconds
        self._lock = threading.Lock()
        self._hits = {}

    def check(self, key: str) -> tuple[bool, int]:
        if self.limit <= 0:
            return True, 0
        now = time.monotonic()
        cutoff = now - self.window
        with self._lock:
            bucket = self._hits.get(key)
            if bucket is None:
                bucket = deque()
                self._hits[key] = bucket
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if len(bucket) >= self.limit:
                retry_after = max(1, math.ceil(self.window - (now - bucket[0])))
                return False, retry_after
            bucket.append(now)
            return True, 0


class FolderCreateRequest(BaseModel):
    device_name: str = Field(min_length=1, max_length=200)
    label: str = Field(min_length=1, max_length=200)
    device_id: Optional[str] = None


class WorkLinkRequest(BaseModel):
    citation_key: str = Field(min_length=1, max_length=200)


class ItemMoveRequest(BaseModel):
    relative_path: str = Field(min_length=1, max_length=512)
    expected_sha256: Optional[str] = None


class ItemRestoreRequest(BaseModel):
    relative_path: Optional[str] = Field(default=None, max_length=512)


class ReconcileFileEntry(BaseModel):
    relative_path: str = Field(min_length=1, max_length=512)
    sha256: str = Field(min_length=64, max_length=64)


class FolderReconcileRequest(BaseModel):
    files: list[ReconcileFileEntry] = Field(default_factory=list)
    root_available: bool = True
    allow_mass_archive: bool = False


class SearchRequest(BaseModel):
    query: str = Field(min_length=1, max_length=2000)
    mode: Literal['hybrid', 'paragraphs', 'semantic', 'rerank', 'refined', 'notes'] = 'hybrid'
    scope: Literal['all', 'documents', 'notes'] = 'all'
    tag: Optional[str] = None
    tags: Optional[list[str]] = None
    author: Optional[str] = None
    year: Optional[int] = Field(default=None, ge=1, le=9999)
    citation_key: Optional[str] = None
    doi: Optional[str] = None
    limit: int = Field(default=5, ge=1, le=20)


class CitationOccurrenceCreateRequest(BaseModel):
    doc_path: str = Field(min_length=1, max_length=1024)
    citation_key: str = Field(min_length=1, max_length=200)
    source_item_id: Optional[str] = None
    source_revision: Optional[int] = Field(default=None, ge=1)
    source_kind: Optional[Literal['document', 'note']] = None
    source_title: str = ''
    source_relative_path: str = ''
    page: Optional[int] = Field(default=None, ge=1)
    excerpt: str = Field(min_length=1)
    context: Optional[dict] = None
    ocr: bool = False
    extraction_mode: Optional[str] = None
    anchor_prefix: str = ''
    anchor_suffix: str = ''
    anchor_sentence: str = ''
    anchor_offset: int = Field(default=0, ge=0)
    anchor_occurrence: int = Field(default=0, ge=0)


class CitationOccurrenceUpdateRequest(BaseModel):
    source_item_id: Optional[str] = None
    source_revision: Optional[int] = Field(default=None, ge=1)
    source_kind: Optional[Literal['document', 'note']] = None
    source_title: Optional[str] = None
    source_relative_path: Optional[str] = None
    page: Optional[int] = Field(default=None, ge=1)
    excerpt: Optional[str] = Field(default=None, min_length=1)
    context: Optional[dict] = None
    ocr: Optional[bool] = None
    extraction_mode: Optional[str] = None
    anchor_prefix: Optional[str] = None
    anchor_suffix: Optional[str] = None
    anchor_sentence: Optional[str] = None
    anchor_offset: Optional[int] = Field(default=None, ge=0)
    anchor_occurrence: Optional[int] = Field(default=None, ge=0)


async def _read_bounded(upload: UploadFile, max_bytes: int) -> bytes:
    chunks = []
    total = 0
    while True:
        chunk = await upload.read(CHUNK_SIZE)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise PayloadTooLargeError(f'Arquivo excede o limite de {max_bytes // (1024 * 1024)} MiB')
        chunks.append(chunk)
    return b''.join(chunks)


def _extract_bearer(request: Request) -> Optional[str]:
    header = request.headers.get('authorization', '')
    if not header:
        return None
    parts = header.split(' ', 1)
    if len(parts) != 2 or parts[0].lower() != 'bearer':
        return None
    token = parts[1].strip()
    return token or None


def create_app(data_dir=None, models_dir=None, encoder=None, reranker=None,
               page_extractor=None, auto_worker=True, require_auth=None,
               rate_limit_per_minute=180, import_rate_limit_per_minute=60,
               pdf_timeout=120) -> FastAPI:
    auth_required = _env_bool('REPERTORIO_REQUIRE_AUTH', False) if require_auth is None else bool(require_auth)
    service = LibraryService(
        data_dir=data_dir,
        models_dir=models_dir,
        encoder=encoder,
        reranker=reranker,
        page_extractor=page_extractor,
        pdf_timeout=pdf_timeout,
    )
    auth_store = AuthStore(service.data_dir)
    general_limiter = SlidingWindowLimiter(rate_limit_per_minute)
    import_limiter = SlidingWindowLimiter(import_rate_limit_per_minute)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if auto_worker:
            service.start_worker()
        try:
            yield
        finally:
            service.stop_worker()

    app = FastAPI(title='Repertório — API da Biblioteca', version='0.1.0', lifespan=lifespan)
    app.state.service = service
    app.state.auth_store = auth_store
    app.state.require_auth = auth_required

    @app.middleware('http')
    async def security_middleware(request: Request, call_next):
        path = request.url.path
        content_length = request.headers.get('content-length')
        if content_length is not None:
            try:
                declared = int(content_length)
            except ValueError:
                return JSONResponse(status_code=400, content={'detail': 'Cabeçalho Content-Length inválido'})
            max_len = MAX_IMPORT_CONTENT_LENGTH if path == '/v1/imports' else MAX_DEFAULT_CONTENT_LENGTH
            if declared > max_len:
                return JSONResponse(status_code=413, content={'detail': 'Requisição excede o limite de tamanho'})

        auth_device = None
        if path.startswith('/v1/'):
            if auth_required:
                raw_token = _extract_bearer(request)
                auth_device = auth_store.verify_token(raw_token) if raw_token else None
                if auth_device is None:
                    return JSONResponse(
                        status_code=401,
                        headers={'WWW-Authenticate': 'Bearer'},
                        content={'detail': 'Credencial ausente, inválida ou revogada'},
                    )
            client_host = request.client.host if request.client else 'unknown'
            bucket_key = f"tok:{auth_device['token_id']}" if auth_device else f'ip:{client_host}'
            allowed, retry_after = general_limiter.check(bucket_key)
            if not allowed:
                return JSONResponse(
                    status_code=429,
                    headers={'Retry-After': str(retry_after)},
                    content={'detail': 'Limite de requisições excedido. Tente novamente em breve.'},
                )
            if path == '/v1/imports' and request.method == 'POST':
                allowed_imp, retry_imp = import_limiter.check(bucket_key)
                if not allowed_imp:
                    return JSONResponse(
                        status_code=429,
                        headers={'Retry-After': str(retry_imp)},
                        content={'detail': 'Limite de envios excedido. Tente novamente em breve.'},
                    )
        request.state.auth_device = auth_device
        return await call_next(request)

    @app.exception_handler(VersionConflictError)
    async def handle_version_conflict(_request: Request, exc: VersionConflictError):
        return JSONResponse(
            status_code=409,
            content={
                'detail': str(exc),
                'item_id': exc.item_id,
                'current_version': exc.current_version,
                'base_version': exc.base_version,
            },
        )

    @app.exception_handler(ConflictError)
    async def handle_conflict(_request: Request, exc: ConflictError):
        return JSONResponse(status_code=409, content={'detail': str(exc)})

    @app.exception_handler(PayloadTooLargeError)
    async def handle_too_large(_request: Request, exc: PayloadTooLargeError):
        return JSONResponse(status_code=413, content={'detail': str(exc)})

    @app.exception_handler(NotFoundError)
    async def handle_not_found(_request: Request, exc: NotFoundError):
        return JSONResponse(status_code=404, content={'detail': str(exc)})

    @app.exception_handler(PermissionError)
    async def handle_permission(_request: Request, exc: PermissionError):
        return JSONResponse(status_code=403, content={'detail': str(exc)})

    @app.exception_handler(ValueError)
    async def handle_value_error(_request: Request, exc: ValueError):
        return JSONResponse(status_code=400, content={'detail': str(exc)})

    @app.get('/', response_class=HTMLResponse)
    def web_ui():
        return HTMLResponse(content=WEB_HTML_PATH.read_text(encoding='utf-8'))

    @app.get('/health')
    def health(request: Request):
        if auth_required:
            raw_token = _extract_bearer(request)
            if not (raw_token and auth_store.verify_token(raw_token)):
                return {'status': 'ok'}
        return service.health()

    @app.post('/v1/folders', status_code=201)
    def create_folder(payload: FolderCreateRequest, request: Request):
        auth_device = request.state.auth_device
        if auth_device is not None:
            if payload.device_id is not None and payload.device_id != auth_device['device_id']:
                raise PermissionError('Dispositivo informado não corresponde à credencial.')
            return service.register_folder(
                device_name=auth_device['device_name'],
                label=payload.label,
                device_id=auth_device['device_id'],
            )
        return service.register_folder(
            device_name=payload.device_name,
            label=payload.label,
            device_id=payload.device_id,
        )

    @app.get('/v1/folders')
    def list_folders(request: Request):
        auth_device = request.state.auth_device
        device_id = auth_device['device_id'] if auth_device is not None else None
        return {'folders': service.list_folders(device_id=device_id)}

    @app.post('/v1/imports')
    async def import_upload(
        request: Request,
        file: UploadFile = File(...),
        folder_id: str = Form(...),
        relative_path: str = Form(...),
        sha256: str = Form(...),
        base_version: int = Form(0),
        citation_keys: list[str] = Form(default=[]),
    ):
        auth_device = request.state.auth_device
        if auth_device is not None:
            owner = service.get_folder_owner(folder_id)
            if owner is None or owner != auth_device['device_id']:
                await file.close()
                raise PermissionError('Pasta desconhecida ou não autorizada para este dispositivo.')
        try:
            data = await _read_bounded(file, MAX_BYTES)
        finally:
            await file.close()
        result = service.import_file(
            folder_id=folder_id,
            relative_path=relative_path,
            data=data,
            sha256=sha256,
            base_version=base_version,
            citation_keys=citation_keys,
        )
        status_code = 201 if result['created'] else 200
        return JSONResponse(status_code=status_code, content=result)

    @app.get('/v1/items')
    def list_items(
        folder_id: Optional[str] = Query(default=None),
        kind: Optional[str] = Query(default=None),
        citation_key: Optional[str] = Query(default=None),
        tag: Optional[str] = Query(default=None),
        q: Optional[str] = Query(default=None),
        include_archived: bool = Query(default=False),
        archived_only: bool = Query(default=False),
        limit: int = Query(default=100, ge=1, le=500),
        offset: int = Query(default=0, ge=0),
    ):
        return service.list_items(
            folder_id=folder_id,
            kind=kind,
            citation_key=citation_key,
            tag=tag,
            q=q,
            include_archived=include_archived,
            archived_only=archived_only,
            limit=limit,
            offset=offset,
        )

    @app.get('/v1/tags')
    def list_tags():
        return service.list_tags()

    @app.get('/v1/items/{item_id}/versions')
    def item_versions(item_id: str):
        return service.get_item_versions(item_id)

    @app.get('/v1/items/{item_id}/versions/{version_number}/content')
    def version_content(item_id: str, version_number: int):
        data, meta = service.get_version_content(item_id, version_number)
        encoded_name = quote(meta['filename'], safe='')
        headers = {
            'ETag': f'"{meta["sha256"]}"',
            'X-Content-SHA256': meta['sha256'],
            'Content-Disposition': f"inline; filename*=UTF-8''{encoded_name}",
        }
        return Response(content=data, media_type=meta['media_type'], headers=headers)

    @app.get('/v1/works')
    def list_works(q: Optional[str] = Query(default=None)):
        return service.list_works(q=q)

    @app.post('/v1/items/{item_id}/works')
    def link_work(item_id: str, payload: WorkLinkRequest):
        return service.associate_work(item_id=item_id, citation_key=payload.citation_key)

    @app.delete('/v1/items/{item_id}/works/{citation_key}')
    def unlink_work(item_id: str, citation_key: str):
        return service.disassociate_work(item_id=item_id, citation_key=citation_key)

    @app.post('/v1/items/{item_id}/reindex', status_code=202)
    def reindex_item(item_id: str):
        return service.reindex_item(item_id=item_id)

    def _check_item_auth(request: Request, item_id: str):
        auth_device = request.state.auth_device
        if auth_device is not None:
            owner = service.get_item_folder_owner(item_id)
            if owner is None or owner != auth_device['device_id']:
                raise PermissionError('Item desconhecido ou não autorizado para este dispositivo.')

    @app.post('/v1/items/{item_id}/move')
    def move_item(item_id: str, payload: ItemMoveRequest, request: Request):
        _check_item_auth(request, item_id)
        return service.move_item(
            item_id=item_id,
            relative_path=payload.relative_path,
            expected_sha256=payload.expected_sha256,
        )

    @app.post('/v1/items/{item_id}/archive')
    def archive_item(item_id: str, request: Request):
        _check_item_auth(request, item_id)
        return service.archive_item(item_id=item_id)

    @app.post('/v1/items/{item_id}/restore')
    def restore_item(item_id: str, request: Request, payload: Optional[ItemRestoreRequest] = None):
        _check_item_auth(request, item_id)
        return service.restore_item(
            item_id=item_id,
            relative_path=payload.relative_path if payload else None,
        )

    @app.post('/v1/folders/{folder_id}/reconcile')
    def reconcile_folder(folder_id: str, payload: FolderReconcileRequest, request: Request):
        auth_device = request.state.auth_device
        if auth_device is not None:
            owner = service.get_folder_owner(folder_id)
            if owner is None or owner != auth_device['device_id']:
                raise PermissionError('Pasta desconhecida ou não autorizada para este dispositivo.')
        return service.reconcile_folder(
            folder_id=folder_id,
            files=[entry.model_dump() for entry in payload.files],
            root_available=payload.root_available,
            allow_mass_archive=payload.allow_mass_archive,
        )

    @app.post('/v1/search')
    def search(payload: SearchRequest):
        return service.search(
            query=payload.query,
            mode=payload.mode,
            scope=payload.scope,
            tag=payload.tag,
            tags=payload.tags,
            author=payload.author,
            year=payload.year,
            citation_key=payload.citation_key,
            doi=payload.doi,
            limit=payload.limit,
        )

    @app.post('/v1/citations', status_code=201)
    def create_citation(payload: CitationOccurrenceCreateRequest):
        return service.create_citation_occurrence(
            doc_path=payload.doc_path,
            citation_key=payload.citation_key,
            excerpt=payload.excerpt,
            source_item_id=payload.source_item_id,
            source_revision=payload.source_revision,
            source_kind=payload.source_kind,
            source_title=payload.source_title,
            source_relative_path=payload.source_relative_path,
            page=payload.page,
            context=payload.context,
            ocr=payload.ocr,
            extraction_mode=payload.extraction_mode,
            anchor_prefix=payload.anchor_prefix,
            anchor_suffix=payload.anchor_suffix,
            anchor_sentence=payload.anchor_sentence,
            anchor_offset=payload.anchor_offset,
            anchor_occurrence=payload.anchor_occurrence,
        )

    @app.get('/v1/citations')
    def list_citations(
        doc_path: Optional[str] = Query(default=None),
        citation_key: Optional[str] = Query(default=None),
        source_item_id: Optional[str] = Query(default=None),
    ):
        return service.list_citation_occurrences(
            doc_path=doc_path,
            citation_key=citation_key,
            source_item_id=source_item_id,
        )

    @app.patch('/v1/citations/{occurrence_id}')
    def update_citation(occurrence_id: str, payload: CitationOccurrenceUpdateRequest):
        updates = payload.model_dump(exclude_unset=True)
        return service.update_citation_occurrence(occurrence_id, updates)

    @app.delete('/v1/citations/{occurrence_id}')
    def delete_citation(occurrence_id: str):
        return service.delete_citation_occurrence(occurrence_id)

    return app


def get_app() -> FastAPI:
    return create_app()
