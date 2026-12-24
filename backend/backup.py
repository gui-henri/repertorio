"""Backup consistente (SQLite online backup + objetos) e verificação de restauração."""
import argparse
import hashlib
import json
from pathlib import Path, PurePosixPath
import sqlite3
import tempfile
import zipfile


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open('rb') as handle:
        while chunk := handle.read(1024 * 1024):
            h.update(chunk)
    return h.hexdigest()


def _sqlite_backup(src: Path, dst: Path):
    src_conn = sqlite3.connect(src, timeout=10.0)
    dst_conn = sqlite3.connect(dst)
    try:
        src_conn.execute('PRAGMA busy_timeout=10000')
        src_conn.backup(dst_conn)
    finally:
        dst_conn.close()
        src_conn.close()


def create_backup(data_dir, output_zip):
    root = Path(data_dir).expanduser().resolve()
    out = Path(output_zip).expanduser().resolve()
    library_db = root / 'library.db'
    if not library_db.is_file():
        raise FileNotFoundError(f'Banco não encontrado: {library_db}')

    out.parent.mkdir(parents=True, exist_ok=True)
    files_meta = []

    with tempfile.TemporaryDirectory(prefix='repertorio_bkp_') as tmp_str:
        stage = Path(tmp_str)
        staged_lib = stage / 'library.db'
        _sqlite_backup(library_db, staged_lib)

        entries = [('library.db', staged_lib)]
        auth_db = root / 'auth.db'
        if auth_db.is_file():
            staged_auth = stage / 'auth.db'
            _sqlite_backup(auth_db, staged_auth)
            entries.append(('auth.db', staged_auth))

        objects_dir = root / 'objects'
        if objects_dir.is_dir():
            for obj in sorted(objects_dir.iterdir()):
                if obj.is_file():
                    entries.append((f'objects/{obj.name}', obj))

        with zipfile.ZipFile(out, 'w', compression=zipfile.ZIP_DEFLATED) as zf:
            for arc_name, path in entries:
                sha = _sha256_file(path)
                size = path.stat().st_size
                files_meta.append({'path': arc_name, 'sha256': sha, 'size': size})
                zf.write(path, arcname=arc_name)
            manifest = {'format': 'repertorio-backup-v1', 'files': files_meta}
            zf.writestr('manifest.json', json.dumps(manifest, ensure_ascii=False, indent=2))

    return {'output': str(out), 'files': len(files_meta)}


def _safe_arc_path(target_root: Path, arc_name: str) -> Path:
    if not arc_name or arc_name.startswith('/') or '\\' in arc_name or ':' in arc_name:
        raise ValueError(f'Caminho inseguro no backup: {arc_name}')
    parts = PurePosixPath(arc_name).parts
    if any(p in ('', '.', '..') for p in parts):
        raise ValueError(f'Caminho inseguro no backup: {arc_name}')
    resolved = (target_root / Path(*parts)).resolve()
    try:
        resolved.relative_to(target_root.resolve())
    except ValueError as exc:
        raise ValueError(f'Caminho fora do destino: {arc_name}') from exc
    return resolved


def restore_and_verify(backup_zip, target_dir):
    archive = Path(backup_zip).expanduser().resolve()
    target = Path(target_dir).expanduser().resolve()
    if target.exists() and any(target.iterdir()):
        raise ValueError('O diretório de restauração deve estar vazio ou não existir.')
    target.mkdir(parents=True, exist_ok=True)

    with zipfile.ZipFile(archive, 'r') as zf:
        names = set(zf.namelist())
        if 'manifest.json' not in names:
            raise ValueError('Backup inválido: manifest.json ausente.')
        manifest = json.loads(zf.read('manifest.json').decode('utf-8'))
        if manifest.get('format') != 'repertorio-backup-v1':
            raise ValueError('Formato de backup incompatível.')

        for info in zf.infolist():
            if info.filename == 'manifest.json':
                continue
            dest = _safe_arc_path(target, info.filename)
            dest.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info, 'r') as src, dest.open('wb') as dst:
                while chunk := src.read(1024 * 1024):
                    dst.write(chunk)

    files_meta = manifest.get('files', [])
    for entry in files_meta:
        dest = _safe_arc_path(target, entry['path'])
        if not dest.is_file():
            raise ValueError(f"Arquivo ausente na restauração: {entry['path']}")
        actual_size = dest.stat().st_size
        actual_sha = _sha256_file(dest)
        if actual_size != entry['size'] or actual_sha != entry['sha256']:
            raise ValueError(f"Integridade divergente em: {entry['path']}")

    lib_path = target / 'library.db'
    if not lib_path.is_file():
        raise ValueError('Backup inválido: library.db ausente.')

    conn = sqlite3.connect(lib_path)
    try:
        integrity = conn.execute('PRAGMA integrity_check').fetchone()[0]
        if integrity != 'ok':
            raise ValueError(f'Falha no integrity_check: {integrity}')
        fk_errors = conn.execute('PRAGMA foreign_key_check').fetchall()
        if fk_errors:
            raise ValueError(f'Falha no foreign_key_check: {fk_errors}')
        digests = conn.execute('SELECT digest, byte_count FROM object_store').fetchall()
    finally:
        conn.close()

    objects_dir = target / 'objects'
    for digest, expected_size in digests:
        obj_path = objects_dir / digest
        if not obj_path.is_file():
            raise ValueError(f'Objeto ausente em objects/: {digest}')
        if obj_path.stat().st_size != expected_size or _sha256_file(obj_path) != digest:
            raise ValueError(f'Objeto corrompido em objects/: {digest}')

    return {
        'target': str(target),
        'files_verified': len(files_meta),
        'objects_verified': len(digests),
        'auth_db_restored': (target / 'auth.db').is_file(),
    }


def main():
    parser = argparse.ArgumentParser(description='Backup e restauração verificada da biblioteca Repertório')
    sub = parser.add_subparsers(dest='cmd', required=True)

    bkp = sub.add_parser('criar', help='Gera um arquivo .zip consistente com manifesto SHA-256')
    bkp.add_argument('saida', type=Path)
    bkp.add_argument('--data', type=Path, required=True)

    res = sub.add_parser('restaurar', help='Restaura e valida integridade em um diretório vazio')
    res.add_argument('arquivo', type=Path)
    res.add_argument('destino', type=Path)

    args = parser.parse_args()
    if args.cmd == 'criar':
        print(json.dumps(create_backup(args.data, args.saida), ensure_ascii=False, indent=2))
    elif args.cmd == 'restaurar':
        print(json.dumps(restore_and_verify(args.arquivo, args.destino), ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
