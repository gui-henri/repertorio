"""Inicializa a API HTTP da Biblioteca Repertório com Uvicorn e travas de segurança."""
import argparse
import os
from pathlib import Path

from config import bootstrap_paths

bootstrap_paths()

import uvicorn

from api import create_app

LOOPBACK_HOSTS = {'127.0.0.1', 'localhost', '::1'}


def validate_server_config(host: str, require_auth: bool, ssl_certfile=None,
                           ssl_keyfile=None, behind_https_proxy: bool = False):
    """Impede expor a API fora do loopback sem autenticação e sem HTTPS."""
    has_tls = bool(ssl_certfile and ssl_keyfile) or bool(behind_https_proxy)
    if bool(ssl_certfile) != bool(ssl_keyfile):
        raise ValueError('Informe --ssl-certfile e --ssl-keyfile juntos.')
    if host.strip().lower() not in LOOPBACK_HOSTS:
        if not require_auth:
            raise ValueError(
                'Recusando iniciar fora de localhost sem --require-auth (ou REPERTORIO_REQUIRE_AUTH=1).'
            )
        if not has_tls:
            raise ValueError(
                'Recusando iniciar fora de localhost sem TLS (--ssl-certfile/--ssl-keyfile ou --behind-https-proxy).'
            )


def main():
    parser = argparse.ArgumentParser(description='Servidor HTTP da biblioteca Repertório')
    parser.add_argument('--host', default='127.0.0.1', help='Endereço de escuta (padrão: 127.0.0.1)')
    parser.add_argument('--port', type=int, default=8765, help='Porta HTTP (padrão: 8765)')
    parser.add_argument('--data', type=Path, default=None, help='Diretório de dados da biblioteca')
    parser.add_argument('--models', type=Path, default=None, help='Diretório dos modelos ONNX/OCR')
    parser.add_argument('--require-auth', action='store_true', help='Exige token Bearer em /v1/*')
    parser.add_argument('--ssl-certfile', type=Path, default=None, help='Certificado TLS (.pem)')
    parser.add_argument('--ssl-keyfile', type=Path, default=None, help='Chave privada TLS (.pem)')
    parser.add_argument('--behind-https-proxy', action='store_true', help='Indica TLS terminado em proxy reverso')
    parser.add_argument('--rate-limit', type=int, default=180, help='Limite de requisições por minuto')
    args = parser.parse_args()

    env_auth = os.environ.get('REPERTORIO_REQUIRE_AUTH', '').strip().lower() in ('1', 'true', 'yes', 'sim', 'on')
    auth_enabled = args.require_auth or env_auth
    validate_server_config(
        host=args.host,
        require_auth=auth_enabled,
        ssl_certfile=args.ssl_certfile,
        ssl_keyfile=args.ssl_keyfile,
        behind_https_proxy=args.behind_https_proxy,
    )

    app = create_app(
        data_dir=args.data,
        models_dir=args.models,
        require_auth=auth_enabled,
        rate_limit_per_minute=args.rate_limit,
    )
    kwargs = {'host': args.host, 'port': args.port}
    if args.ssl_certfile and args.ssl_keyfile:
        kwargs['ssl_certfile'] = str(args.ssl_certfile)
        kwargs['ssl_keyfile'] = str(args.ssl_keyfile)
    uvicorn.run(app, **kwargs)


if __name__ == '__main__':
    try:
        main()
    except ValueError as exc:
        raise SystemExit(str(exc))
