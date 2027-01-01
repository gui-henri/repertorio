# Repertório

Biblioteca pessoal com busca multilíngue e assistente de escrita para VS Code. O fluxo começa com uma nota Markdown, um PDF ou uma referência BibTeX. A extensão envia mudanças ao serviço, que registra versões, extrai texto e mantém índices para consulta. Ao selecionar uma frase, é possível pesquisar passagens e inserir citações em Markdown, Typst e LaTeX mantendo a sintaxe padrão — cada ocorrência inserida fica vinculada no banco à revisão, página, trecho, contexto e origem OCR do PDF ou nota, permitindo ver a passagem no hover, abrir o PDF na página exata e sinalizar vínculos incertos após edições. A conferência de evidência ainda exige leitura humana e respeita cada chave citada na afirmação (ampliando para outras obras apenas a pedido).

- [Atualizar a instalação local](docs/atualizacao.md)
- [Conferência de afirmações com escopo](docs/conferencia-afirmacoes.md)
- [Avaliação ampliada de relevância](docs/avaliacao-relevancia.md)
- [Rascunhos para o GitHub Issues](docs/README.md)
- [Backend e persistência](backend/README.md) · [Extensão](extensao/package.json) · [Implantação](deploy/README.md)

## Desenvolvimento

Use Python 3.12 e Node.js 22 ou superior. No PowerShell, a partir da raiz do repositório, prepare um ambiente isolado.

```powershell
python -m venv .venv
$py = (Resolve-Path .venv/Scripts/python.exe).Path
& $py -m pip install -r backend/requirements.txt
$env:REPERTORIO_TEST_PYTHON = $py
& $py -B -X utf8 -m unittest discover -s backend
node --test extensao/test_extension.js
& $py -B -X utf8 empacotar.py
```

O VSIX inclui o backend local. Python, dependências, modelos ONNX e OCR são externos. Configure `repertorio.pythonPath` para o Python do ambiente virtual em uma instalação nova. Veja também [dependências de OCR](backend/requirements-ocr.txt). Para busca semântica e reordenação configure `repertorio.modelsDir` com os subdiretórios `e5` e `cross` compatíveis com os carregadores em [semantic.py](backend/semantic.py) e [reranker.py](backend/reranker.py).

## Dados e escopo

Mantenha a biblioteca fora do clone. A pasta escolhida em `repertorio.libraryDir` contém `notas/`, `artigos/`, `referencias/` e `.repertorio/`. O Git não faz backup do acervo. Arquivos movidos ou renomeados (correspondência única por conteúdo) preservam identidade, revisões e vínculos; arquivos removidos são arquivados sem apagar o histórico, ficam ocultos da busca por padrão e podem ser restaurados.

O diretório `prototipos/` contém clientes auxiliares usados em testes. O carregador histórico `backend/seed.py` e as avaliações originais dependem do acervo piloto externo. Não execute o carregador para atualizar a biblioteca. Os arquivos JSON de avaliação contêm classificações, sem os documentos originais.
