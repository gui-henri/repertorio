# Atualizar a extensão instalada

O clone contém os fontes. O VS Code executa a cópia instalada pelo VSIX. O acervo fica em outra pasta e continua no mesmo lugar. A atualização é manual. Antes de instalar, revise as alterações recebidas, especialmente migrações.

## PowerShell na máquina atual

Execute por blocos. Pare se algum comando falhar. Ajuste os caminhos se a instalação mudar. A primeira linha de atualização pressupõe uma cópia limpa com a branch main acompanhando origin/main.

```powershell
Set-Location E:/repertorio
git status --short
git pull --ff-only
$py = "$HOME/.cache/codex-runtimes/codex-primary-runtime/dependencies/python/python.exe"
$lib = 'E:/Biblioteca'
$env:REPERTORIO_DEPS_DIR = "$lib/.repertorio/models/runtime"
$env:REPERTORIO_OCR_DIR = "$lib/.repertorio/models/ocr"
$env:REPERTORIO_TEST_PYTHON = $py
```

Faça uma cópia separada das pastas editáveis e guarde o pacote anterior para eventual reversão. Gere o backup do banco e dos objetos a partir do clone. O utilitário de backup não integra o VSIX atual.

```powershell
$destino = Join-Path $HOME ("Repertorio-backup-" + (Get-Date -Format yyyyMMdd-HHmmss))
New-Item -ItemType Directory -Path $destino
foreach ($pasta in 'notas','artigos','referencias') {
  Copy-Item -LiteralPath "$lib/$pasta" -Destination $destino -Recurse
}
if (Test-Path ./repertorio.vsix) { Copy-Item ./repertorio.vsix $destino }
& $py -B -X utf8 backend/backup.py criar "$destino/acervo.zip" --data "$lib/.repertorio"
```

Valide os testes e gere o pacote. Mantenha o VSIX anterior identificado pela versão instalada. O pacote encontrado no clone pode corresponder a outra compilação.

```powershell
& $py -B -X utf8 -m unittest discover -s backend
node --test extensao/test_extension.js
& $py -B -X utf8 empacotar.py
```

Após conferir os resultados, instale o pacote.

```powershell
code --install-extension ./repertorio.vsix --force
```

Recarregue as janelas do VS Code, confira a versão e a pasta em `repertorio.libraryDir`. Use o comando de status da biblioteca e busque uma nota conhecida e um PDF. Se falhar, reinstale o VSIX anterior compatível. Se houve mudança de esquema, valide o backup com `backend/backup.py restaurar` em uma pasta vazia antes de trocar a base. Nunca restaure sobre a biblioteca em uso.

> **Migração v1 → v2 (`backend/002.sql`):** bancos v1 existentes são migrados automaticamente ao abrir com o novo backend, adicionando `item.archived_at` e `sync_file.active` (com índice único parcial para caminhos ativos) e preservando integralmente revisões, objetos, tags e vínculos. Faça backup antes de atualizar.

> **Migração v2 → v3 (`backend/003.sql`):** bancos v2 são migrados automaticamente para v3 adicionando a tabela `citation_occurrence` e seus índices, sem alterar revisões, objetos, tags ou vínculos existentes. O backup (`backend/backup.py`) preserva integralmente os vínculos de citação por ocorrência.
