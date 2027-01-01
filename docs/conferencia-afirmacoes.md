# Conferência de afirmações com escopo

O comando **Repertório: Conferir afirmação na biblioteca** (`repertorio.verifyClaim`) respeita explicitamente as chaves citadas na frase selecionada (ou digitada). Em vez de considerar apenas a primeira chave ou ampliar a busca automaticamente para todo o acervo, o fluxo:

1. **Extrai todas as chaves citadas** em Markdown (`[@a; @b, p. 4]`), Typst (`@a`, `@b`) e LaTeX (`\cite{a, b}`, `\citep`, `\citet`, `\parencite`, `\textcite`, `\autocite`, `\footcite`), preservando a ordem e removendo duplicatas (ignorando emails, URLs, código e comentários).
2. **Consulta cada chave separadamente**, mantendo o filtro `citation_key` inclusive quando há fallback de modo estruturado (`refined`/`paragraphs`) para `hybrid`.
3. **Nunca amplia automaticamente** para outras obras quando alguma (ou todas) não retorna trechos, não possui PDF vinculado, está com o índice indisponível ou não existe no acervo.
4. **Permite ampliação somente a pedido do usuário**, pelo botão **Ampliar para outras obras** na notificação, pelo CodeLens no topo do relatório virtual ou pelo comando **Repertório: Ampliar última conferência de afirmação para outras obras** (`repertorio.expandClaimVerification`). Resultados adicionais excluem obras já citadas e aparecem identificados em seção separada como **Sugestão fora do escopo**.
5. **Nunca trata ausência como contradição:** chave desconhecida, índice indisponível, obra sem documento vinculado, lista vazia de trechos e possível falta de apoio (`insufficient_evidence`) são relatados explicitamente como ausência/limitação de evidência — nunca como contradição explícita.

## Como reproduzir via testes automatizados

Execute na raiz do repositório usando o `.venv` local (dados sintéticos em diretórios temporários):

```bash
.venv/bin/python -B -X utf8 -m unittest discover -s backend
PATH="$PWD/.venv/bin:$PATH" REPERTORIO_TEST_PYTHON="$PWD/.venv/bin/python" node --test extensao/test_extension.js
.venv/bin/python -B -X utf8 empacotar.py
```

Os testes cobrem:

- **`extensao/test_extension.js`**:
  - Extração, deduplicação e limpeza de citações em Markdown, Typst e LaTeX (`claim verification scoping tests`).
  - Múltiplas obras conferidas separadamente sem ampliação automática.
  - Chave desconhecida isolada e combinada com chave conhecida.
  - Índice indisponível e preservação do `citationKey` no fallback para `hybrid`.
  - Ausência de apoio (`results: []`), obra cadastrada sem PDF vinculado (`items_count: 0`) e `insufficient_evidence: true` sem apresentar ausência como contradição.
  - Ampliação explícita via `expandClaimVerification` com filtragem das chaves citadas e identificação visual como sugestão fora do escopo (incluindo casos sem apoio adicional e índice indisponível).
  - Teste de integração contra servidor `uvicorn` temporário com múltiplas chaves (`@compdf2026`, `@sempdf2026`, `@desconhecida2026`).
- **`backend/test_api.py`**:
  - `test_claim_scope_isolation_multiple_works_unknown_key_and_unavailable_index`: valida isolamento entre `obraA`, `obraB`, `obraC`, `sempdf` e chave desconhecida nos modos `refined`, `paragraphs` e `hybrid`, além de `index_ready: false` em instância sem índice.

## Como reproduzir manualmente no VS Code (biblioteca sintética)

> Use **sempre** uma pasta temporária sintética em `repertorio.libraryDir`. Nunca teste sobre o acervo real.

1. Crie uma pasta temporária com `referencias/teste.bib` (contendo `obraA`, `obraB` e `sempdf`), `artigos/obraA.pdf` e `artigos/obraB.pdf`, e aponte `repertorio.libraryDir` para ela.
2. **Múltiplas obras:** em um arquivo `.md`, selecione `A política reduz a latência [@obraA; @obraB].` e execute **Repertório: Conferir afirmação na biblioteca**. O relatório deve listar `@obraA` e `@obraB` separadamente (com resumo por chave) e **não** exibir sugestões de outras obras.
3. **Chave desconhecida:** confira `Afirmação [@obraA; @naoexiste2026].`. A chave `@naoexiste2026` deve aparecer como **Chave desconhecida**, sem ampliar automaticamente a busca e deixando claro que ausência da obra não significa contradição.
4. **Ausência de apoio / obra sem PDF:** confira `Afirmação [@sempdf].` (ou uma obra sem trechos relevantes para a frase). O relatório deve indicar **Sem apoio encontrado** e explicitar que isso **não** significa contradição explícita.
5. **Índice indisponível:** em uma biblioteca sem modelos/embeddings indexados para PDFs, confira `Afirmação [@obraA].`. O relatório deve indicar **Índice indisponível** sem apresentar o resultado como apoio ou contradição.
6. **Ampliação a pedido:** clique em **Ampliar para outras obras** (na notificação ou no CodeLens no topo do relatório virtual) ou execute **Repertório: Ampliar última conferência de afirmação para outras obras**. Trechos de outras obras do acervo (excluindo as chaves citadas) serão exibidos em **Sugestões em outras obras (fora do escopo citado)**.
