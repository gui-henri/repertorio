# Biblioteca pessoal · esquema v3

A biblioteca é individual. Cada dispositivo pode cadastrar várias pastas. A pasta cadastrada recebe um identificador opaco e o cliente transmite apenas caminhos relativos. O identificador não é uma credencial.

```mermaid
flowchart LR
    device --> folder --> sync_file --> item
    item --> revision --> object_store
    revision --> extraction --> chunk
    chunk --> search
    chunk --> embedding --> embedding_model
    item --> item_work --> work
    item --> item_tag --> tag
    item --> item_link --> item
```

## Uso local

A partir da raiz do projeto, com Python 3.10+ e SQLite 3.38+ com FTS5 e JSON, execute os testes e, se quiser criar um acervo vazio, indique um diretório privado fora das pastas observadas.

```powershell
python -B repertorio/backend/test_library.py -v
python -B repertorio/backend/library.py "$HOME/repertorio-dados"
```

O segundo comando cria ou reabre library.db e objects/. Não publica serviços. O esquema `001.sql` só é aplicado a um banco vazio, `002.sql` migra bancos v1 para v2 e `003.sql` migra bancos v2 para v3 (adicionando `citation_occurrence`), preservando histórico, objetos, vínculos e avançando `user_version`.

## Contrato da importação

- register cria uma pasta em um dispositivo novo ou já cadastrado. ingest recebe pasta, nome relativo, bytes, SHA-256 e número da última revisão confirmada (zero para criação). O retorno contém o ID do item e a revisão que o cliente deve memorizar.
- A mesma pasta e caminho normalizado identificam um item ativo. Letras maiúsculas e minúsculas são equivalentes. Conteúdo igual compartilha um objeto no disco.
- A reconciliação (`POST /v1/folders/{folder_id}/reconcile`) preserva identidade, revisões e vínculos em movimentações/renomeações estritamente 1-para-1 por `(kind, sha256)` e em renomeações apenas de maiúsculas/minúsculas. Cópias ambíguas nunca são unidas automaticamente.
- Arquivos ausentes são arquivados (`item.archived_at` preenchido, `sync_file.active=0`) sem apagar revisões ou vínculos, ficando ocultos por padrão em buscas, tags e listagens. A restauração pode ocorrer via `POST /v1/items/{item_id}/restore` (ou comando `Repertório: Restaurar item arquivado`) ou automaticamente quando o arquivo reaparece com mesmo conteúdo. Pastas desconectadas, trocadas ou com remoção em massa bloqueiam arquivamento em massa.
- Reenvios da versão atual conferem o objeto e devolvem a confirmação existente. Uma edição baseada em versão antiga é rejeitada. A resolução do conflito caberá ao cliente. Uma restauração de revisão usa read_version e um novo ingest com a revisão atual como base.
- O arquivo local é a origem da edição. No servidor, cada revisão aponta para bytes imutáveis em objects/. A escrita do objeto antecede o commit. Uma falha pode deixar um objeto órfão. Faça backup do banco e dos objetos juntos com as escritas pausadas.
- A busca de frase usa FTS5 na última versão. Por enquanto cada nota tem um único fragmento. PDF e BibTeX entram como pendentes. work guarda entradas bibliográficas individuais após tratamento futuro. Vetores ficam reservados como float32, sem índice vetorial nesta etapa.
- O limite inicial por arquivo é 32 MiB. A verificação básica de tipo não valida PDFs completos ou a sintaxe BibTeX. Antes de expor a API faltam autenticação, TLS, limites de requisição antes da leitura, validação e isolamento do processamento. O diretório de dados deve ser administrado exclusivamente pelo serviço.
- O backend é consumido pela extensão do VS Code, pelo sincronizador local e pela interface web. A entrada web pode cadastrar itens em uma pasta separada (`web-upload`).

## Como reproduzir a reconciliação (testes de regressão)

Execute os testes automatizados com dados sintéticos em diretórios temporários:

```bash
.venv/bin/python -B -X utf8 -m unittest backend.test_library backend.test_api backend.test_security_sync -v
PATH="$PWD/.venv/bin:$PATH" REPERTORIO_TEST_PYTHON="$PWD/.venv/bin/python" node --test extensao/test_extension.js
```

Os testes cobrem migração v1 → v2 (`002.sql`), mover/renomear preservando identidade/versões/vínculos, rejeição de cópias ambíguas, arquivamento ocultando da busca sem apagar histórico, restauração manual e automática, isolamento por dispositivo e bloqueio de arquivamento em massa em pastas desconectadas ou esvaziadas.

## Busca conjunta (notas e PDFs) e filtros pré-corte

Nos modos `refined`, `paragraphs`, `hybrid`, `rerank` e `semantic`, notas indexadas e passagens de PDFs são classificadas **em conjunto** na mesma escala comparável (cosseno E5 + BM25/RRF e, quando o Cross-Encoder está disponível, mesmo pool de reordenação).

Parâmetros aceitos por `POST /v1/search`:

- `scope`: `all` (padrão), `documents` ou `notes`.
- `citation_key` e `doi`: restringem a PDFs e notas vinculados à obra (relações `identifies` e `related`).
- `author` e `year`: filtram obras (ignorando acentos e chaves BibTeX em `author`/`editor`) e os itens vinculados a elas.
- `tag` ou `tags`: exigem itens com **todas** as tags informadas (lógica AND, normalizadas sem `#`).

Todos os filtros são aplicados **antes** do limite (`limit`), da fusão RRF e do pool do Cross-Encoder (inclusive no fallback FTS5 de notas). Duplicatas com texto normalizado idêntico (`>= 24` caracteres) entre itens distintos são removidas, mantendo o limite de até 2 trechos por página de PDF em `refined`/`paragraphs` (1 por página em `hybrid`/`rerank`/`semantic`) e até 2 trechos por nota. Em modos vetoriais com `scope='all'`, o fallback FTS5 para notas ainda sem embedding é acionado quando nenhum item vetorizado retorna resultados (evitando misturar escalas BM25 e vetorial).

### Como reproduzir os testes de regressão

```bash
.venv/bin/python -B -X utf8 -m unittest backend.test_structured backend.test_api.JointRankingTests -v
PATH="$PWD/.venv/bin:$PATH" REPERTORIO_TEST_PYTHON="$PWD/.venv/bin/python" node --test extensao/test_extension.js
```

Os testes cobrem: uma nota diretamente relevante contra cinco PDFs tangenciais (e o caso inverso), filtragem por `scope`, `author`, `year`, `citation_key`, `doi` e múltiplas `tags` antes do corte (incluindo fallback FTS5 com mais de 30 notas) e redução de duplicatas entre itens.

Exemplo de consulta HTTP combinando filtros:

```bash
curl -s -X POST http://127.0.0.1:8765/v1/search \
  -H "Content-Type: application/json" \
  -d '{"query":"balanceamento de carga","mode":"refined","scope":"all","author":"joao mendes","year":2022,"tags":["mestrado","sistemas"],"limit":5}'
```

## Avaliação ampliada de relevância

As 13 consultas originais (`backend/passage_eval.py`, `backend/refined_eval.py`, `backend/judgments.json` e `backend/refined_grades.json`) permanecem preservadas como referência. O conjunto ampliado (`backend/relevance_eval.py`, `backend/relevance_report_view.py`, `backend/eval_expanded.json` e `backend/eval_expanded_human.json`) avalia outros temas, notas pessoais, busca mista e consultas sem resposta, separando métricas automáticas, notas humanas (somente hashes opacos) e latência por modo.

```bash
.venv/bin/python -B -X utf8 -m unittest discover -s backend -p test_relevance_eval.py -v
PYTHONPATH=backend .venv/bin/python -B -X utf8 backend/relevance_eval.py --synthetic --judgments backend/eval_expanded_human.json --output /tmp/repertorio-eval
```

Consulte [docs/avaliacao-relevancia.md](../docs/avaliacao-relevancia.md) para execução com modelos ONNX reais, acervos privados fora do Git e fluxo de revisão humana.

## Vínculos de citação por ocorrência (`citation_occurrence`)

Ao inserir uma citação em Markdown (`[@chave]`), Typst (`@chave`) ou LaTeX (`\cite{chave}`), a extensão preserva a sintaxe padrão no texto e persiste os metadados da passagem escolhida na tabela `citation_occurrence` (`backend/003.sql`), incluindo revisão (`source_revision` / `source_revision_id`), página física (`page`), trecho (`excerpt`), contexto (`context` JSON), origem OCR (`ocr` e `extraction_mode`) e âncora textual (`anchor_prefix`, `anchor_suffix`, `anchor_sentence`, `anchor_offset`, `anchor_occurrence`).

Endpoints autenticáveis em `/v1/citations`:

- `POST /v1/citations`: cria uma ocorrência vinculada (normalizando `doc_path` em `doc_key` para tolerar barras/caixa).
- `GET /v1/citations`: lista ocorrências filtrando por `doc_path`, `citation_key` e/ou `source_item_id`, refletindo ao vivo `source_current_revision`, `source_archived` e `source_relative_path`.
- `PATCH /v1/citations/{occurrence_id}`: reconfirma âncora ou revincula a ocorrência a outra revisão/trecho.
- `DELETE /v1/citations/{occurrence_id}`: remove o vínculo da ocorrência.

No VS Code, o hover exibe metadados da obra e do trecho vinculado (com conteúdo externo isolado em `MarkdownString` não confiável e links de ação restritos aos comandos explícitos), permite abrir o PDF na página exata (`#page=N` da revisão vinculada) e sinaliza vínculos incertos como diagnóstico (`vinculo-citacao-incerto`) quando o contexto muda, duplica, fica ambíguo, a fonte é arquivada ou recebe revisão mais nova.

### Como reproduzir os testes de regressão

```bash
.venv/bin/python -B -X utf8 -m unittest backend.test_library backend.test_api.CitationOccurrenceApiTests -v
PATH="$PWD/.venv/bin:$PATH" REPERTORIO_TEST_PYTHON="$PWD/.venv/bin/python" node --test extensao/test_extension.js
```

Os testes cobrem migração v1 → v3 e v2 → v3 com backup/restauração, CRUD/normalização/auth em `/v1/citations`, distinção de duas citações da mesma obra após reabrir/editar/trocar ordem, preservação da sintaxe padrão em Markdown/Typst/LaTeX, detecção de vínculos incertos e abertura de URL de PDF com `#page=N`.
