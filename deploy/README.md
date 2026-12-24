# Implantação em VPS — Repertório

Este diretório contém exemplos prontos para publicar a **Biblioteca** em uma VPS Linux com HTTPS, credenciais revogáveis por dispositivo e armazenamento privado.

## 1. Preparar ambiente

1. Crie um usuário dedicado sem privilégios administrativos (`repertorio`) e diretórios privados com permissão `0700`:
   - `/opt/repertorio/backend` (código do backend)
   - `/var/lib/repertorio/data` (`library.db`, `auth.db`, `objects/`, `pages/`, `structured.db`)
   - `/var/lib/repertorio/models` (`e5/`, `cross/`, `eng.traineddata`)
2. Crie o ambiente virtual Python e instale as dependências:
   ```bash
   python3 -m venv /opt/repertorio/.venv
   /opt/repertorio/.venv/bin/pip install -r /opt/repertorio/backend/requirements.txt
   # Opcional (OCR para PDFs digitalizados):
   /opt/repertorio/.venv/bin/pip install -r /opt/repertorio/backend/requirements-ocr.txt
   ```

## 2. Emitir e revogar credenciais

Nunca grave tokens dentro do repositório ou da pasta sincronizada. Emita um token por dispositivo:

```bash
REPERTORIO_DATA_DIR=/var/lib/repertorio/data \
  /opt/repertorio/.venv/bin/python -B /opt/repertorio/backend/tokens.py criar notebook-guilherme
```

Para listar ou revogar:

```bash
REPERTORIO_DATA_DIR=/var/lib/repertorio/data \
  /opt/repertorio/.venv/bin/python -B /opt/repertorio/backend/tokens.py listar

REPERTORIO_DATA_DIR=/var/lib/repertorio/data \
  /opt/repertorio/.venv/bin/python -B /opt/repertorio/backend/tokens.py revogar <token_id>
```

## 3. HTTPS e serviço `systemd`

1. Copie `repertorio.service.example` para `/etc/systemd/system/repertorio.service`, ajuste caminhos e ative com `systemctl enable --now repertorio`.
2. Copie `Caddyfile.example` para `/etc/caddy/Caddyfile`, substitua o domínio e recarregue o Caddy (`systemctl reload caddy`).
3. O servidor Python escuta apenas em `127.0.0.1:8765`, exigindo `Authorization: Bearer <token>` em todas as rotas `/v1/*`.

## 4. Backup e teste de restauração

Gere um backup consistente (usando a API online de backup do SQLite + `objects/` + `manifest.json` SHA-256):

```bash
/opt/repertorio/.venv/bin/python -B /opt/repertorio/backend/backup.py criar \
  /var/backups/repertorio-$(date +%F).zip --data /var/lib/repertorio/data
```

Teste a restauração regularmente em um diretório vazio:

```bash
/opt/repertorio/.venv/bin/python -B /opt/repertorio/backend/backup.py restaurar \
  /var/backups/repertorio-AAAA-MM-DD.zip /tmp/repertorio-restore-check
```
