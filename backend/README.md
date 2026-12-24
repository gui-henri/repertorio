# Biblioteca pessoal · esquema v1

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

O segundo comando cria ou reabre library.db e objects/. Não publica serviços. O esquema 001.sql só é aplicado a um banco vazio. Migrações posteriores devem preservar os arquivos e avançar user_version.

## Contrato da importação

- register cria uma pasta em um dispositivo novo ou já cadastrado. ingest recebe pasta, nome relativo, bytes, SHA-256 e número da última revisão confirmada (zero para criação). O retorno contém o ID do item e a revisão que o cliente deve memorizar.
- A mesma pasta e caminho normalizado identificam um item. Letras maiúsculas e minúsculas são equivalentes. Uma renomeação cria outro item. Conteúdo igual compartilha um objeto no disco. Exclusões locais não são propagadas.
- Reenvios da versão atual conferem o objeto e devolvem a confirmação existente. Uma edição baseada em versão antiga é rejeitada. A resolução do conflito caberá ao cliente. Uma restauração usa read_version e um novo ingest com a revisão atual como base.
- O arquivo local é a origem da edição. No servidor, cada revisão aponta para bytes imutáveis em objects/. A escrita do objeto antecede o commit. Uma falha pode deixar um objeto órfão. Faça backup do banco e dos objetos juntos com as escritas pausadas.
- A busca de frase usa FTS5 na última versão. Por enquanto cada nota tem um único fragmento. PDF e BibTeX entram como pendentes. work guarda entradas bibliográficas individuais após tratamento futuro. Vetores ficam reservados como float32, sem índice vetorial nesta etapa.
- O limite inicial por arquivo é 32 MiB. A verificação básica de tipo não valida PDFs completos ou a sintaxe BibTeX. Antes de expor a API faltam autenticação, TLS, limites de requisição antes da leitura, validação e isolamento do processamento. O diretório de dados deve ser administrado exclusivamente pelo serviço.
- O backend ainda não é chamado pela extensão nem pelo protótipo anterior. A entrada web futura pode cadastrar itens sem sync_file.
