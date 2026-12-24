"""Protótipo de sincronização recursiva de pasta autorizada via API HTTP local."""
import argparse
import json
import os
from pathlib import Path
import stat
import sys
import tempfile

from entrada import MAX, capture, digest, regular

ROOT = Path(__file__).resolve().parents[1]
DEPS = ROOT / 'data' / 'runtime'
if DEPS.is_dir() and str(DEPS) not in sys.path:
    sys.path.append(str(DEPS))

ALLOWED_EXTS = {'.md', '.pdf', '.bib'}


def _is_reparse(info):
    return bool(getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _iter_authorized(folder: Path):
    root_info = folder.lstat()
    if not stat.S_ISDIR(root_info.st_mode) or _is_reparse(root_info):
        raise ValueError('Pasta autorizada inválida')
    for current_root, dirs, files in os.walk(folder, followlinks=False):
        current_path = Path(current_root)
        valid_dirs = []
        for d in sorted(dirs):
            if d.startswith(('.', '~')):
                continue
            dpath = current_path / d
            try:
                info = dpath.lstat()
            except OSError:
                continue
            if stat.S_ISDIR(info.st_mode) and not _is_reparse(info):
                valid_dirs.append(d)
        dirs[:] = valid_dirs
        for fname in sorted(files):
            if fname.startswith(('.', '~')):
                continue
            fpath = current_path / fname
            if fpath.suffix.lower() not in ALLOWED_EXTS:
                continue
            rel = fpath.relative_to(folder).as_posix()
            yield rel, fpath


class FolderSyncClient:
    """Envia arquivos estáveis de uma pasta autorizada para a API sem propagar exclusões."""

    def __init__(self, folder, api_url, device_name='pc-local', label='pasta-autorizada',
                 state_file=None, client=None):
        self.folder = Path(folder).resolve()
        self.api_url = api_url.rstrip('/')
        self.device_name = device_name
        self.label = label
        self.state_file = Path(state_file).resolve() if state_file is not None else None
        if self.state_file is not None:
            try:
                self.state_file.relative_to(self.folder)
            except ValueError:
                pass
            else:
                raise ValueError('O arquivo de estado deve ficar fora da pasta autorizada.')
        self._client = client
        self.previous = {}
        self.state = {'device_id': None, 'folder_id': None, 'files': {}}
        self._load_state()

    def _load_state(self):
        if self.state_file and self.state_file.is_file():
            raw = json.loads(self.state_file.read_text('utf-8'))
            self.state = {
                'device_id': raw.get('device_id'),
                'folder_id': raw.get('folder_id'),
                'files': dict(raw.get('files') or {}),
            }

    def _save_state(self):
        if not self.state_file:
            return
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

    def _http(self):
        if self._client is not None:
            return self._client, False
        import httpx
        return httpx.Client(base_url=self.api_url, timeout=30.0), True

    def ensure_folder(self, http):
        if self.state['folder_id']:
            return self.state['folder_id']
        payload = {'device_name': self.device_name, 'label': self.label}
        if self.state.get('device_id'):
            payload['device_id'] = self.state['device_id']
        resp = http.post('/v1/folders', json=payload)
        resp.raise_for_status()
        body = resp.json()
        self.state['device_id'] = body['device_id']
        self.state['folder_id'] = body['folder_id']
        self._save_state()
        return self.state['folder_id']

    def scan(self, require_stability=True):
        """Executa um ciclo de varredura. Com require_stability=True exige 2 leituras iguais."""
        current = {}
        results = {}
        import httpx
        http_errors = (OSError, ValueError, httpx.HTTPError, TimeoutError, ConnectionError)
        http, must_close = self._http()
        try:
            folder_id = None
            for rel, path in _iter_authorized(self.folder):
                try:
                    data = capture(path)
                    if data is None:
                        results[rel] = {'status': 'ignorado'}
                        continue
                    sha = digest(data)
                    current[rel] = sha
                    known = self.state['files'].get(rel)
                    if known and known['sha256'] == sha:
                        results[rel] = {'status': 'inalterado', 'revision': known['revision']}
                        continue
                    if require_stability and self.previous.get(rel) != sha:
                        results[rel] = {'status': 'aguardando_estabilidade'}
                        continue
                    if folder_id is None:
                        folder_id = self.ensure_folder(http)
                    base_version = known['revision'] if known else 0
                    resp = http.post(
                        '/v1/imports',
                        data={
                            'folder_id': folder_id,
                            'relative_path': rel,
                            'sha256': sha,
                            'base_version': str(base_version),
                        },
                        files={'file': (path.name, data, 'application/octet-stream')},
                    )
                    if resp.status_code == 409:
                        results[rel] = {'status': 'conflito', 'detail': resp.json()}
                        continue
                    resp.raise_for_status()
                    body = resp.json()
                    self.state['files'][rel] = {
                        'item_id': body['item_id'],
                        'revision': body['revision'],
                        'sha256': body['sha256'],
                    }
                    self._save_state()
                    results[rel] = {
                        'status': 'enviado' if body['created'] else 'ja_confirmado',
                        'item_id': body['item_id'],
                        'revision': body['revision'],
                    }
                except http_errors as exc:
                    results[rel] = {'status': 'erro', 'detail': str(exc)}
        finally:
            self.previous = current
            if must_close:
                http.close()
        return results


def main():
    parser = argparse.ArgumentParser(description='Envia uma pasta autorizada para a API local')
    parser.add_argument('folder', type=Path, help='Pasta autorizada a enviar')
    parser.add_argument('--url', default='http://127.0.0.1:8765', help='URL base da API')
    parser.add_argument('--device', default='pc-local', help='Nome do dispositivo')
    parser.add_argument('--label', default='pasta-autorizada', help='Rótulo da pasta')
    parser.add_argument('--state', type=Path, required=True, help='Arquivo JSON de estado fora da pasta')
    parser.add_argument('--once', action='store_true', help='Envia em um único ciclo sem esperar segunda leitura')
    args = parser.parse_args()
    client = FolderSyncClient(
        folder=args.folder,
        api_url=args.url,
        device_name=args.device,
        label=args.label,
        state_file=args.state,
    )
    if args.once:
        output = client.scan(require_stability=False)
    else:
        client.scan(require_stability=True)
        output = client.scan(require_stability=True)
    print(json.dumps(output, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
