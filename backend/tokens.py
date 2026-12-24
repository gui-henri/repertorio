"""CLI administrativo para emitir, listar e revogar tokens por dispositivo."""
import argparse
import json
from pathlib import Path

from auth import AuthStore
from config import get_settings


def main():
    parser = argparse.ArgumentParser(description='Gerencia credenciais revogáveis da API Repertório')
    parser.add_argument('--data', type=Path, default=None, help='Diretório de dados da biblioteca')
    sub = parser.add_subparsers(dest='cmd', required=True)

    create = sub.add_parser('criar', help='Emite um novo token para um dispositivo')
    create.add_argument('dispositivo', help='Nome legível do dispositivo')
    create.add_argument('--device-id', default=None, help='Reutiliza um device_id existente')

    sub.add_parser('listar', help='Lista tokens cadastrados (sem exibir o segredo)')

    revoke = sub.add_parser('revogar', help='Revoga um token pelo token_id')
    revoke.add_argument('token_id')

    args = parser.parse_args()
    data_dir = args.data if args.data is not None else get_settings().data_dir
    store = AuthStore(data_dir)
    if args.cmd == 'criar':
        issued = store.issue_token(args.dispositivo, device_id=args.device_id)
        print(json.dumps(issued, ensure_ascii=False, indent=2))
        print('\nGuarde o token fora do projeto (ex.: gerenciador de senhas, SecretStorage ou REPERTORIO_TOKEN).')
    elif args.cmd == 'listar':
        print(json.dumps(store.list_tokens(), ensure_ascii=False, indent=2))
    elif args.cmd == 'revogar':
        ok = store.revoke_token(args.token_id)
        if not ok:
            raise SystemExit('Token não encontrado ou já revogado.')
        print('Token revogado:', args.token_id)


if __name__ == '__main__':
    main()
