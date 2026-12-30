# Avaliação ampliada de relevância

Este guia descreve como reproduzir a avaliação ampliada do Repertório preservando as 13 consultas originais como referência, separando avaliação automática de avaliação humana e mantendo o acervo privado fora do Git.

## Referência preservada (13 consultas originais)

As 13 consultas originais do domínio piloto permanecem intactas e independentes:

- `backend/passage_eval.py` (`MODES`, `RUBRIC`, `stats`, `report`)
- `backend/refined_eval.py` (`ALL`, `LABELS`, `summarize`, `alerts`, `report`)
- `backend/judgments.json` e `backend/refined_grades.json` (apenas hashes opacos e notas 0/1/2)

Os relatórios das 13 consultas (`relevancia.json` / `refinado.json`) podem ser anexados ao relatório ampliado com `--reference-report`, ficando em seção própria (`reference_13.report`) sem alterar os números do conjunto ampliado.

## Conjunto ampliado (`ampliado-v1`)

- `backend/eval_expanded.json`: corpus 100% sintético (5 documentos acadêmicos multi-página em inglês + 6 notas pessoais em português com `#tags` e vínculos `@citation_key`) e 16 consultas divididas em:
  - `evidencia` (6 consultas, `scope="documents"`): epidemiologia clínica (ITT/atrito), hidrologia urbana (pavimentos permeáveis), sistemas distribuídos (Raft) e psicologia cognitiva (prática de recuperação ativa);
  - `nota` (4 consultas, `scope="notes"`): protocolos, decisões e cronogramas pessoais;
  - `misto` (2 consultas, `scope="all"`): recuperação conjunta de nota entre PDFs e de PDF entre notas;
  - `sem_resposta` (4 consultas, `answerable=false`): fora do domínio, falsa premissa, detalhe inexistente e rascunho sem evidência.
- `backend/eval_expanded_human.json`: julgamentos humanos separados (rubrica 0/1/2) contendo **somente** hashes SHA-256 truncados de 16 caracteres e notas inteiras, validado automaticamente por `validate_judgments_privacy`.

## Separação entre avaliação automática e humana

- **Automática** (`automatic`): confere correspondência com fontes e termos-alvo definidos em `targets` e abstenção em consultas `sem_resposta`. Útil para regressão rápida, mas **não** substitui leitura humana.
- **Humana** (`human`): usa apenas notas 0 (sem apoio), 1 (apoio parcial) e 2 (resposta direta) fornecidas via `--judgments`. Arquivos marcados com `evaluation_type: "automatic"` são rejeitados, e notas ausentes nunca são preenchidas com resultados automáticos.
- **Privacidade**: `stable_passage_id` gera um hash determinístico sem depender do UUID do banco e sem expor texto nem caminho. Planilhas de revisão com textos completos devem ser gravadas fora do repositório e higienizadas com `--strip-judgments` antes de qualquer versionamento.

## Como reproduzir

### 1. Benchmark sintético offline (sem modelos ONNX)

Executa os 4 modos (`semantic`, `hybrid`, `cross`, `refined`) com codificador e ranqueador sintéticos determinísticos em diretório temporário:

```bash
PYTHONPATH=backend .venv/bin/python -B -X utf8 backend/relevance_eval.py \
  --synthetic \
  --judgments backend/eval_expanded_human.json \
  --repeats 3 --warmup 1 \
  --output /tmp/repertorio-eval-sintetico
```

Opcionalmente inclua `fts` em `--modes semantic,hybrid,cross,refined,fts`. O relatório final é salvo em `avaliacao_ampliada.json` e `avaliacao_ampliada.html`.

### 2. Benchmark sintético com modelos ONNX reais

Quando os modelos `e5` e `cross` estiverem disponíveis localmente:

```bash
PYTHONPATH=backend .venv/bin/python -B -X utf8 backend/relevance_eval.py \
  --synthetic --real-models \
  --models-dir /caminho/para/modelos \
  --repeats 3 --warmup 1 \
  --output /tmp/repertorio-eval-onnx
```

### 3. Avaliação em acervo privado externo (fora do Git)

Passe o diretório `.repertorio` externo em `--data` e um arquivo de consultas privado em `--dataset`. Se `--output` for omitido, os relatórios são gravados em `<data>/eval_reports` (fora do Git):

```bash
PYTHONPATH=backend .venv/bin/python -B -X utf8 backend/relevance_eval.py \
  --data /caminho/fora/do/git/.repertorio \
  --dataset /caminho/fora/do/git/consultas_privadas.json \
  --models-dir /caminho/para/modelos \
  --reference-report /caminho/fora/do/git/refinado.json \
  --export-template
```

Nunca commite PDFs, bancos, `revisao_humana_template.json` ou relatórios gerados sobre acervos privados.

### 4. Fluxo de revisão humana separada

1. Gere o template local fora do Git com `--export-template`.
2. Preencha `"grade": 0`, `1` ou `2` em cada passagem avaliada conforme o campo `criterion`.
3. Remova textos e caminhos privados antes de versionar ou compartilhar:

```bash
PYTHONPATH=backend .venv/bin/python -B -X utf8 backend/relevance_eval.py \
  --strip-judgments /caminho/fora/do/git/revisao_preenchida.json /caminho/saida/notas_humanas.json
```

4. Reexecute a avaliação passando `--judgments /caminho/saida/notas_humanas.json`.

### 5. Testes de regressão

```bash
.venv/bin/python -B -X utf8 -m unittest discover -s backend -p test_relevance_eval.py -v
```

## Métricas reportadas

- **Acerto@1 e Acerto@5** (`top1`, `top5`): consultas respondíveis com alvo (automática) ou nota 2 (humana) na primeira posição / nas cinco primeiras.
- **Precisão@5** (`precision`): fração dos 5 resultados exibidos que são alvo direto (automática) ou nota 2 (humana).
- **MRR@5** (`mrr`): média do inverso da posição do primeiro acerto direto.
- **nDCG@5** (`ndcg`, apenas humana): ganho `2^g - 1` sobre a união das passagens avaliadas entre os modos.
- **Abstenção e falsos confiantes** (`Sem resposta`): consultas sem resposta que retornaram lista vazia ou alerta `insufficient=True` versus resultados sem alerta.
- **Latência por modo** (`mean_ms`, `median_ms`, `p95_ms`, `min_ms`, `max_ms`): tempo em milissegundos por consulta (mediana das repetições por consulta quando `--repeats > 1`).

> **Nota de reprodução em CI:** o ambiente de CI executa o modo `--synthetic` com adaptadores determinísticos para validar métricas, separação humana/automática, privacidade e latência. A validação de qualidade semântica com modelos ONNX reais (`Xenova/multilingual-e5-small` e `mmarco-mMiniLMv2-L12-H384-v1`) exige os arquivos `.onnx` externos fora da CI.
