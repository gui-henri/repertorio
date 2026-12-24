"""Sincronizador local contínuo com fila persistente, reconciliação e backoff exponencial."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import stat
import tempfile
import threading
import time

from config import ROOT, bootstrap_paths

bootstrap_paths()

MAX_FILE_BYTES = 32 * 1024 * 1024
ALLOWED_EXTS = {'.md', '.pdf', '.bib'}
TEMP_SUFFIXES = ('.tmp', '.part', '.swp', '.crdownload')


def _is_reparse(info):
    return bool(getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _is_regular(info):
    return stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and not _is_reparse(info)


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _capture(path: Path):
    before = path.lstat()
    if not _is_regular(before) or before.st_size > MAX_FILE_BYTES:
        return None
    with path.open('rb') as handle:
        if not os.path.samestat(before, os.fstat(handle.fileno())):
            return None
        data = handle.read(MAX_FILE_BYTES + 1)
    after = path.lstat()
    if (not os.path.samestat(before, after)
            or before.st_mtime_ns != after.st_mtime_ns
            or before.st_size != len(data)
            or not data
            or len(data) > MAX_FILE_BYTES):
        return None
    if path.suffix.lower() == '.pdf':
        if not data.startswith(b'%PDF-'):
            return None
    elif b'\0' in data or not data.decode('utf-8-sig').strip():
        return None
    return data, (before.st_size, before.st_mtime_ns, _digest(data))


def validate_watch_dir(folder: Path, forbidden_ancestors=()) -> Path:
    """Garante que apenas uma pasta explícita e segura seja monitorada."""
    raw = Path(folder).expanduser()
    if not raw.exists():
        raise ValueError(f'Pasta autorizada não encontrada: {raw}')
    info = raw.lstat()
    if not stat.S_ISDIR(info.st_mode) or _is_reparse(info) or raw.is_symlink():
        raise ValueError(f'Pasta autorizada inválida (não pode ser link/atalho): {raw}')
    resolved = raw.resolve()
    if resolved == resolved.parent:
        raise ValueError('Não é permitido monitorar a raiz de uma unidade ou sistema.')
    home = Path.home().resolve()
    if resolved == home:
        raise ValueError('Não é permitido monitorar diretamente a pasta pessoal ($HOME).')
    for target in (ROOT.resolve(), *(Path(p).resolve() for p in forbidden_ancestors)):
        if resolved == target or target.is_relative_to(resolved):
            raise ValueError(
                'Não é permitido monitorar a raiz do projeto ou a pasta repertorio/. '
                'Escolha uma subpasta exclusiva para sincronização.'
            )
    return resolved


def _iter_files(folder: Path):
    for current_root, dirs, files in os.walk(folder, followlinks=False):
        current_path = Path(current_root)
        kept_dirs = []
        for name in sorted(dirs):
            if name.startswith(('.', '~')):
                continue
            dpath = current_path / name
            try:
                info = dpath.lstat()
            except OSError:
                continue
            if stat.S_ISDIR(info.st_mode) and not _is_reparse(info):
                kept_dirs.append(name)
        dirs[:] = kept_dirs
        for fname in sorted(files):
            low = fname.lower()
            if fname.startswith(('.', '~')) or low.endswith(TEMP_SUFFIXES):
                continue
            fpath = current_path / fname
            if fpath.suffix.lower() not in ALLOWED_EXTS:
                continue
            rel = fpath.relative_to(folder).as_posix()
            yield rel, fpath


class SyncAgent:
    """Agente contínuo de sincronização unidirecional (computador -> biblioteca)."""

    def __init__(self, folder, api_url, state_file, device_name='pc-local',
                 label='pasta-autorizada', token=None, client=None,
                 base_backoff=2.0, max_backoff=300.0, clock=time.time,
                 forbidden_ancestors=()):
        self.folder = validate_watch_dir(Path(folder), forbidden_ancestors=forbidden_ancestors)
        self.state_file = Path(state_file).expanduser().resolve()
        try:
            self.state_file.relative_to(self.folder)
        except ValueError:
            pass
        else:
            raise ValueError('O arquivo de estado deve ficar fora da pasta autorizada.')
        self.api_url = api_url.rstrip('/')
        self.device_name = device_name
        self.label = label
        self._token = token
        self._client = client
        self.base_backoff = float(base_backoff)
        self.max_backoff = float(max_backoff)
        self._clock = clock
        self._observed = {}
        self.state = {'device_id': None, 'folder_id': None, 'confirmed': {}, 'queue': {}}
        self._load_state()

    def _headers(self):
        return {'Authorization': f'Bearer {self._token}'} if self._token else {}

    def _http(self):
        if self._client is not None:
            return self._client, False
        import httpx
        return httpx.Client(base_url=self.api_url, headers=self._headers(), timeout=30.0), True

    def _req_kwargs(self, kwargs):
        if self._client is not None and self._token:
            headers = dict(kwargs.pop('headers', None) or {})
            headers.setdefault('Authorization', f'Bearer {self._token}')
            kwargs['headers'] = headers
        return kwargs

    def _load_state(self):
        if not self.state_file.is_file():
            return
        raw = json.loads(self.state_file.read_text(encoding='utf-8'))
        self.state = {
            'device_id': raw.get('device_id'),
            'folder_id': raw.get('folder_id'),
            'confirmed': dict(raw.get('confirmed') or {}),
            'queue': dict(raw.get('queue') or {}),
        }

    def _save_state(self):
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = tempfile.NamedTemporaryFile(
            mode='w', encoding='utf-8', dir=self.state_file.parent, delete=False
        )
        try:
            with tmp:
                json.dump(self.state, tmp, ensure_ascii=False, indent=2)
                tmp.flush()
                os.fsync(tmp.fileno())
            os.replace(tmp.name, self.state_file)
        finally:
            Path(tmp.name).unlink(missing_ok=True)

    def ensure_folder(self, http):
        if self.state['folder_id']:
            return self.state['folder_id']
        payload = {'device_name': self.device_name, 'label': self.label}
        if self.state.get('device_id'):
            payload['device_id'] = self.state['device_id']
        resp = http.post('/v1/folders', **self._req_kwargs({'json': payload}))
        resp.raise_for_status()
        body = resp.json()
        self.state['device_id'] = body['device_id']
        self.state['folder_id'] = body['folder_id']
        self._save_state()
        return self.state['folder_id']

    def reconcile(self):
        """Alinha revisões confirmadas com o servidor quando a pasta já está registrada."""
        folder_id = self.state.get('folder_id')
        if not folder_id:
            return {'status': 'sem_pasta_registrada'}
        import httpx
        http, must_close = self._http()
        updated = 0
        offset = 0
        try:
            while True:
                resp = http.get(
                    '/v1/items',
                    **self._req_kwargs({'params': {'folder_id': folder_id, 'limit': 500, 'offset': offset}}),
                )
                resp.raise_for_status()
                body = resp.json()
                for item in body.get('items', []):
                    rel = item.get('relative_path')
                    if not rel:
                        continue
                    self.state['confirmed'][rel] = {
                        'item_id': item['item_id'],
                        'revision': item['current_version'],
                        'sha256': item['sha256'],
                    }
                    updated += 1
                offset += len(body.get('items', []))
                if offset >= body.get('total', 0) or not body.get('items'):
                    break
            self._save_state()
            return {'status': 'reconciliado', 'items': updated}
        except (OSError, ValueError, httpx.HTTPError) as exc:
            return {'status': 'offline', 'detail': str(exc)}
        finally:
            if must_close:
                http.close()

    def _schedule_retry(self, entry, error_msg, now):
        attempts = int(entry.get('attempts', 0)) + 1
        delay = min(self.max_backoff, self.base_backoff * (2 ** (attempts - 1)))
        entry['status'] = 'retry'
        entry['attempts'] = attempts
        entry['last_error'] = str(error_msg)[:500]
        entry['next_retry_at'] = now + delay
        return delay

    def run_once(self, require_stability=True):
        import httpx
        now = float(self._clock())
        current_obs = {}
        report = {}
        dirty = False

        # 1) Descobre arquivos estáveis e atualiza a fila persistente
        for rel, fpath in _iter_files(self.folder):
            try:
                captured = _capture(fpath)
            except (OSError, ValueError):
                report[rel] = {'status': 'ignorado'}
                continue
            if captured is None:
                report[rel] = {'status': 'ignorado'}
                continue
            _, signature = captured
            sha = signature[2]
            current_obs[rel] = signature

            confirmed = self.state['confirmed'].get(rel)
            if confirmed and confirmed['sha256'] == sha:
                if rel in self.state['queue']:
                    del self.state['queue'][rel]
                    dirty = True
                report[rel] = {'status': 'inalterado', 'revision': confirmed['revision']}
                continue

            if require_stability and self._observed.get(rel) != signature:
                report[rel] = {'status': 'aguardando_estabilidade'}
                continue

            queued = self.state['queue'].get(rel)
            if queued is None or queued.get('sha256') != sha:
                self.state['queue'][rel] = {
                    'sha256': sha,
                    'status': 'pending',
                    'attempts': 0,
                    'next_retry_at': now,
                    'last_error': None,
                }
                dirty = True

        self._observed = current_obs
        if dirty:
            self._save_state()

        # 2) Processa itens elegíveis da fila persistente
        http, must_close = self._http()
        try:
            for rel, entry in list(self.state['queue'].items()):
                if entry.get('status') == 'conflict':
                    report[rel] = {'status': 'conflito', 'detail': entry.get('last_error')}
                    continue
                if now < float(entry.get('next_retry_at', 0.0)):
                    report[rel] = {
                        'status': 'aguardando_backoff',
                        'next_retry_at': entry['next_retry_at'],
                        'attempts': entry.get('attempts', 0),
                    }
                    continue
                fpath = self.folder / Path(*rel.split('/'))
                if not fpath.is_file():
                    # Arquivo apagado localmente: remove apenas da fila pendente sem apagar remoto.
                    del self.state['queue'][rel]
                    self._save_state()
                    report[rel] = {'status': 'removido_da_fila_local'}
                    continue
                try:
                    captured = _capture(fpath)
                    if captured is None:
                        report[rel] = {'status': 'ignorado'}
                        continue
                    data, (_, _, sha) = captured
                    if sha != entry['sha256']:
                        entry['sha256'] = sha
                        entry['attempts'] = 0
                        entry['next_retry_at'] = now
                    folder_id = self.ensure_folder(http)
                    confirmed = self.state['confirmed'].get(rel)
                    base_version = confirmed['revision'] if confirmed else 0
                    resp = http.post(
                        '/v1/imports',
                        **self._req_kwargs({
                            'data': {
                                'folder_id': folder_id,
                                'relative_path': rel,
                                'sha256': sha,
                                'base_version': str(base_version),
                            },
                            'files': {'file': (fpath.name, data, 'application/octet-stream')},
                        }),
                    )
                    if resp.status_code == 409:
                        detail = resp.json()
                        entry['status'] = 'conflict'
                        entry['last_error'] = detail
                        self._save_state()
                        report[rel] = {'status': 'conflito', 'detail': detail}
                        continue
                    if resp.status_code == 429 or resp.status_code >= 500:
                        delay = self._schedule_retry(entry, f'HTTP {resp.status_code}', now)
                        self._save_state()
                        report[rel] = {'status': 'retry', 'delay': delay, 'detail': f'HTTP {resp.status_code}'}
                        continue
                    resp.raise_for_status()
                    body = resp.json()
                    self.state['confirmed'][rel] = {
                        'item_id': body['item_id'],
                        'revision': body['revision'],
                        'sha256': body['sha256'],
                    }
                    del self.state['queue'][rel]
                    self._save_state()
                    report[rel] = {
                        'status': 'enviado' if body['created'] else 'ja_confirmado',
                        'item_id': body['item_id'],
                        'revision': body['revision'],
                    }
                except (OSError, ValueError, httpx.HTTPError, TimeoutError, ConnectionError) as exc:
                    delay = self._schedule_retry(entry, exc, now)
                    self._save_state()
                    report[rel] = {'status': 'retry', 'delay': delay, 'detail': str(exc)}
        finally:
            if must_close:
                http.close()
        return report

    def watch(self, interval=2.0, stop_event=None):
        event = stop_event or threading.Event()
        self.reconcile()
        while not event.is_set():
            self.run_once(require_stability=True)
            event.wait(interval)


def _read_token(token_file=None):
    env_tok = os.environ.get('REPERTORIO_TOKEN', '').strip()
    if env_tok:
        return env_tok
    if token_file is not None:
        return Path(token_file).expanduser().read_text(encoding='utf-8').strip()
    return None


def main():
    parser = argparse.ArgumentParser(description='Sincronizador local da biblioteca Repertório')
    parser.add_argument('folder', type=Path, help='Pasta explicitamente autorizada')
    parser.add_argument('--url', default='http://127.0.0.1:8765', help='URL da API')
    parser.add_argument('--state', type=Path, required=True, help='Arquivo JSON de estado (fora da pasta)')
    parser.add_argument('--device', default='pc-local', help='Nome do dispositivo')
    parser.add_argument('--label', default='pasta-autorizada', help='Rótulo da pasta')
    parser.add_argument('--token-file', type=Path, default=None, help='Arquivo com o token Bearer (fora do projeto)')
    parser.add_argument('--interval', type=float, default=2.0, help='Intervalo de varredura em segundos')
    parser.add_argument('--once', action='store_true', help='Executa uma única varredura após reconciliar')
    args = parser.parse_args()

    agent = SyncAgent(
        folder=args.folder,
        api_url=args.url,
        state_file=args.state,
        device_name=args.device,
        label=args.label,
        token=_read_token(args.token_file),
    )
    if args.once:
        print(json.dumps({'reconcile': agent.reconcile(), 'scan': agent.run_once(require_stability=False)},
                         ensure_ascii=False, indent=2))
    else:
        print(f'Vigiando exclusivamente: {agent.folder} -> {agent.api_url}', flush=True)
        try:
            agent.watch(interval=args.interval)
        except KeyboardInterrupt:
            print('Sincronizador encerrado.')


if __name__ == '__main__':
    try:
        main()
    except ValueError as exc:
        raise SystemExit(str(exc))
