'use strict';

const assert = require('node:assert/strict');
const { execFileSync, spawn } = require('node:child_process');
const crypto = require('node:crypto');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { after, before, describe, it } = require('node:test');

const { ApiError, RepertorioClient } = require('./apiClient');
const {
  buildNoteTemplate,
  expandClaimVerification,
  extractClaimCitationKeys,
  formatCitation,
  formatClaimVerificationMarkdown,
  formatEvidenceMarkdown,
  formatLocalDate,
  formatWorkHover,
  isFreeWritingPath,
  rules,
  slugifyTitle,
  stripCitationsFromClaim,
  verifyClaimWithClient,
} = require('./core');
const {
  buildCitationAnchor,
  buildPdfPageOpenTarget,
  extractCitationOccurrences,
  findCitationAtOffset,
  formatCitationHoverParts,
  resolveDocumentCitations,
} = require('./citations');
const { extractCitations, extractSentenceAt, lintDocument, maskNonProse } = require('./linter');
const { LocalEngine, resolvePaths } = require('./localServer');
const { syncFolder, validateWatchDir } = require('./sync');

const REPO_ROOT = path.resolve(__dirname, '..');
const PROJECT_ROOT = path.resolve(REPO_ROOT, '..');
const CODEX_PY = path.join(
  os.homedir(),
  '.cache', 'codex-runtimes', 'codex-primary-runtime', 'dependencies', 'python', 'python.exe',
);
const PYTHON = process.env.REPERTORIO_TEST_PYTHON || (fs.existsSync(CODEX_PY) ? CODEX_PY : 'python');

function wait(ms) {
  return new Promise(resolve => setTimeout(resolve, ms));
}

describe('core.js unit tests', () => {
  it('formats citations for Markdown, Typst and LaTeX', () => {
    assert.equal(formatCitation('cavalcanti2025', 'texto.tex'), '\\cite{cavalcanti2025}');
    assert.equal(formatCitation('cavalcanti2025', 'texto.typ'), '@cavalcanti2025');
    assert.equal(formatCitation('cavalcanti2025', 'texto.md'), '[@cavalcanti2025]');
    assert.equal(formatCitation('', 'texto.md'), '');
  });

  it('formats evidence markdown with context and warning', () => {
    const md = formatEvidenceMarkdown({
      title: 'Midd4VC',
      citation_key: 'cavalcanti2025',
      page: 5,
      ocr: true,
      revision: 1,
      doi: '10.1109/ISC266238.2025.11293262',
      logit: 1.087,
      text: 'Main passage text.',
      warning: 'Possível evidência insuficiente.',
      context: {
        section: '3.1 Load Balancing',
        before: 'Sentence before.',
        after: 'Sentence after.',
      },
    }, 'balanceamento?', 'refined');
    assert.match(md, /# Midd4VC/);
    assert.match(md, /`@cavalcanti2025`/);
    assert.match(md, /p\. 5/);
    assert.match(md, /OCR/);
    assert.match(md, /3\.1 Load Balancing/);
    assert.match(md, /Main passage text\./);
    assert.match(md, /Sentence before\./);
    assert.match(md, /Sentence after\./);
    assert.match(md, /Possível evidência insuficiente/);
  });

  it('formats work hover and detects free-writing paths', () => {
    const hover = formatWorkHover({
      citation_key: 'gong2023',
      title: 'Edge Vehicular Cloud',
      year: 2023,
      entry_type: 'article',
      doi: '10.1/gong',
      metadata: { author: 'Alice and Bob', journal: 'IEEE IoT' },
    });
    assert.match(hover, /\*\*Edge Vehicular Cloud\*\*/);
    assert.match(hover, /2023 · IEEE IoT/);
    assert.match(hover, /Alice · Bob/);
    assert.match(hover, /DOI: 10\.1\/gong/);

    assert.equal(isFreeWritingPath('E:/mestrado/repertorio/notas/ideia.md'), true);
    assert.equal(isFreeWritingPath('E:/mestrado/repertorio/piloto/01.md'), true);
    assert.equal(isFreeWritingPath('E:/mestrado/projeto/dissertacao.typ'), false);
    assert.ok(rules.length >= 4);
  });

  it('builds new note template with local date, slug and tags', () => {
    const fixedDate = new Date(2026, 11, 24, 23, 30, 0);
    assert.deepEqual(formatLocalDate(fixedDate), { iso: '2026-12-24', br: '24/12/2026' });
    assert.equal(slugifyTitle('Ideia: Latência de Cauda!'), 'ideia-latencia-de-cauda');
    const tpl = buildNoteTemplate({
      title: 'Ideia para o blog',
      tags: ['Blog', '#sistemas', 'blog'],
      date: fixedDate,
    });
    assert.match(tpl, /^---\ndata: 2026-12-24\ntags: \[blog, sistemas\]\n---/);
    assert.match(tpl, /# Ideia para o blog/);
    assert.match(tpl, /_24\/12\/2026_/);

    const noteMd = formatEvidenceMarkdown({
      kind: 'note',
      title: 'Minha reflexão',
      relative_path: 'notas/blog/reflexao.md',
      tags: ['blog'],
      text: 'Texto livre.',
    }, 'reflexão', 'hybrid');
    assert.match(noteMd, /Nota pessoal/);
    assert.match(noteMd, /não uma fonte publicada/);
  });

  it('resolves self-contained .repertorio/models layout', () => {
    const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'rep-paths-'));
    try {
      fs.mkdirSync(path.join(tmp, '.repertorio', 'models', 'e5'), { recursive: true });
      fs.mkdirSync(path.join(tmp, '.repertorio', 'models', 'runtime'), { recursive: true });
      fs.mkdirSync(path.join(tmp, '.repertorio', 'models', 'ocr'), { recursive: true });
      fs.writeFileSync(path.join(tmp, '.repertorio', 'models', 'e5', 'model.onnx'), 'mock');
      const p = resolvePaths({ libraryDir: tmp, workspaceFolders: [] });
      assert.equal(p.libraryRoot, tmp);
      assert.equal(p.dataDir, path.join(tmp, '.repertorio'));
      assert.equal(p.modelsDir, path.join(tmp, '.repertorio', 'models'));
      assert.equal(p.depsDir, path.join(tmp, '.repertorio', 'models', 'runtime'));
      assert.equal(p.ocrDir, path.join(tmp, '.repertorio', 'models', 'ocr'));
    } finally {
      fs.rmSync(tmp, { recursive: true, force: true });
    }
  });
});

describe('apiClient.js + sync.js integration tests against live uvicorn', () => {
  let tmpDir;
  let dataDir;
  let serverProc;
  let baseUrl;
  let token;
  let tokenId;

  before(async () => {
    tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'repertorio-ext-test-'));
    dataDir = path.join(tmpDir, 'data');

    const tokenOut = execFileSync(
      PYTHON,
      ['-B', '-X', 'utf8', path.join(REPO_ROOT, 'backend', 'tokens.py'), '--data', dataDir, 'criar', 'vscode-teste'],
      { encoding: 'utf8' },
    );
    const jsonBlock = tokenOut.slice(tokenOut.indexOf('{'), tokenOut.lastIndexOf('}') + 1);
    const issued = JSON.parse(jsonBlock);
    token = issued.token;
    tokenId = issued.token_id;

    const port = 18771;
    baseUrl = `http://127.0.0.1:${port}`;
    serverProc = spawn(
      PYTHON,
      [
        '-B', '-X', 'utf8',
        path.join(REPO_ROOT, 'backend', 'server.py'),
        '--host', '127.0.0.1',
        '--port', String(port),
        '--data', dataDir,
        '--require-auth',
      ],
      { stdio: ['ignore', 'pipe', 'pipe'] },
    );

    const deadline = Date.now() + 15000;
    while (Date.now() < deadline) {
      try {
        const res = await fetch(`${baseUrl}/health`);
        if (res.ok) return;
      } catch {
        // Ainda iniciando
      }
      await wait(150);
    }
    throw new Error('Servidor temporário não respondeu em /health dentro do prazo.');
  });

  after(async () => {
    if (serverProc && !serverProc.killed) {
      serverProc.kill();
      await wait(400);
    }
    if (tmpDir) {
      try {
        fs.rmSync(tmpDir, { recursive: true, force: true });
      } catch {
        // Windows pode liberar handles alguns ms depois
      }
    }
  });

  it('handles unauthenticated health, auth enforcement, CRUD, conflict and sync', async () => {
    const anon = new RepertorioClient({ baseUrl });
    const hAnon = await anon.health();
    assert.deepEqual(hAnon, { status: 'ok' });
    await assert.rejects(() => anon.listWorks(), err => err instanceof ApiError && err.status === 401);

    const client = new RepertorioClient({ baseUrl, getToken: async () => token });
    const hAuth = await client.health();
    assert.equal(hAuth.items, 0);

    // Escopo de sync bloqueia raiz do projeto e repertorio/
    assert.throws(() => validateWatchDir(REPO_ROOT));
    assert.throws(() => validateWatchDir(PROJECT_ROOT));

    // Sincronização de pasta autorizada com subpastas
    const watchDir = path.join(tmpDir, 'pasta-autorizada');
    const stateFile = path.join(tmpDir, 'sync-state.json');
    fs.mkdirSync(path.join(watchDir, 'notas'), { recursive: true });
    fs.mkdirSync(path.join(watchDir, 'referencias'), { recursive: true });
    fs.mkdirSync(path.join(watchDir, 'artigos'), { recursive: true });

    const notePath = path.join(watchDir, 'notas', 'ideia.md');
    const v1 = Buffer.from('# Ideia v1\nPrimeira versao da nota.\n', 'utf8');
    fs.writeFileSync(notePath, v1);
    fs.writeFileSync(
      path.join(watchDir, 'referencias', 'base.bib'),
      '@article{obra2026,title={Obra Integracao},year=2026,doi={10.1000/obra}}',
    );
    fs.writeFileSync(path.join(watchDir, 'artigos', 'mock.pdf'), '%PDF-1.4 mock content');
    fs.writeFileSync(path.join(watchDir, '.oculta.md'), 'ignorar');
    fs.writeFileSync(path.join(watchDir, 'temp.tmp'), 'ignorar');

    const cycle1 = await syncFolder(watchDir, client, stateFile, {
      deviceName: 'vscode-teste',
      label: 'pasta-ext',
      requireStability: true,
    });
    assert.equal(cycle1.report['notas/ideia.md'].status, 'aguardando_estabilidade');
    assert.equal(cycle1.report['.oculta.md'], undefined);
    assert.equal(cycle1.report['temp.tmp'], undefined);

    const cycle2 = await syncFolder(watchDir, client, stateFile, {
      deviceName: 'vscode-teste',
      label: 'pasta-ext',
      requireStability: true,
      previous: cycle1.current,
    });
    assert.equal(cycle2.report['notas/ideia.md'].status, 'enviado');
    assert.equal(cycle2.report['referencias/base.bib'].status, 'enviado');
    assert.equal(cycle2.report['artigos/mock.pdf'].status, 'enviado');
    const noteItemId = cycle2.report['notas/ideia.md'].item_id;
    const folderId = cycle2.state.folder_id;

    // Works endpoint retorna obra cadastrada via BibTeX
    const works = await client.listWorks('obra');
    assert.equal(works.total, 1);
    assert.equal(works.works[0].citation_key, 'obra2026');

    // Reenvio sem mudanças não duplica
    const cycle3 = await syncFolder(watchDir, client, stateFile, {
      deviceName: 'vscode-teste',
      label: 'pasta-ext',
      requireStability: true,
      previous: cycle2.current,
    });
    assert.equal(cycle3.report['notas/ideia.md'].status, 'inalterado');

    // Edição gera revisão 2
    const v2 = Buffer.from('# Ideia v2\nSegunda versao editada.\n', 'utf8');
    fs.writeFileSync(notePath, v2);
    const cycle4 = await syncFolder(watchDir, client, stateFile, {
      deviceName: 'vscode-teste',
      label: 'pasta-ext',
      requireStability: false,
    });
    assert.equal(cycle4.report['notas/ideia.md'].revision, 2);

    // Conflito com base antiga retorna 409
    const badBytes = Buffer.from('# Conflito\n', 'utf8');
    await assert.rejects(
      () => client.importFile({
        folderId,
        relativePath: 'notas/ideia.md',
        bytes: badBytes,
        sha256: crypto.createHash('sha256').update(badBytes).digest('hex'),
        baseVersion: 1,
      }),
      err => err instanceof ApiError && err.status === 409,
    );

    // Histórico e conteúdo de v1 e v2 preservados
    const versions = await client.getItemVersions(noteItemId);
    assert.deepEqual(versions.versions.map(v => v.revision), [1, 2]);
    const c1 = await client.getVersionContent(noteItemId, 1);
    assert.deepEqual(c1.bytes, v1);

    // Exclusão local não apaga a cópia remota
    fs.unlinkSync(notePath);
    await syncFolder(watchDir, client, stateFile, {
      deviceName: 'vscode-teste',
      label: 'pasta-ext',
      requireStability: false,
    });
    const c2 = await client.getVersionContent(noteItemId, 2);
    assert.deepEqual(c2.bytes, v2);

    // Revogação do token bloqueia imediatamente
    execFileSync(
      PYTHON,
      ['-B', '-X', 'utf8', path.join(REPO_ROOT, 'backend', 'tokens.py'), '--data', dataDir, 'revogar', tokenId],
      { encoding: 'utf8' },
    );
    await assert.rejects(() => client.listWorks(), err => err instanceof ApiError && err.status === 401);
  });

  it('reconciles moves, ambiguous copies, archive/restore and disconnected folders', async () => {
    const tokenOut = execFileSync(
      PYTHON,
      ['-B', '-X', 'utf8', path.join(REPO_ROOT, 'backend', 'tokens.py'), '--data', dataDir, 'criar', 'vscode-reconcile'],
      { encoding: 'utf8' },
    );
    const jsonBlock = tokenOut.slice(tokenOut.indexOf('{'), tokenOut.lastIndexOf('}') + 1);
    const issued = JSON.parse(jsonBlock);
    const client = new RepertorioClient({ baseUrl, getToken: async () => issued.token });

    const watchDir = path.join(tmpDir, 'pasta-reconcile');
    const stateFile = path.join(tmpDir, 'reconcile-state.json');
    fs.mkdirSync(path.join(watchDir, 'notas'), { recursive: true });
    fs.mkdirSync(path.join(watchDir, 'referencias'), { recursive: true });

    const bibPath = path.join(watchDir, 'referencias', 'refs.bib');
    fs.writeFileSync(bibPath, '@article{rec2026,title={Obra Rec},year=2026,doi={10.1000/rec2026}}');

    const origPath = path.join(watchDir, 'notas', 'orig.md');
    const v1 = Buffer.from('# Nota Reconciliada\nPrimeira versao unica de reconciliacao.\n', 'utf8');
    const v2 = Buffer.from('# Nota Reconciliada\nSegunda versao unica de reconciliacao.\n', 'utf8');
    fs.writeFileSync(origPath, v1);

    const s1 = await syncFolder(watchDir, client, stateFile, {
      deviceName: 'vscode-reconcile',
      label: 'pasta-rec',
      requireStability: false,
    });
    const noteId = s1.report['notas/orig.md'].item_id;
    const folderId = s1.state.folder_id;
    assert.ok(noteId);

    // Vincula obra e cria segunda revisão
    await client.importFile({
      folderId,
      relativePath: 'notas/orig.md',
      bytes: v2,
      sha256: crypto.createHash('sha256').update(v2).digest('hex'),
      baseVersion: 1,
      citationKeys: ['rec2026'],
    });
    fs.writeFileSync(origPath, v2);
    // Sincroniza estado local com revisão 2
    await syncFolder(watchDir, client, stateFile, {
      deviceName: 'vscode-reconcile',
      label: 'pasta-rec',
      requireStability: false,
    });

    // Mover/renomear preserva identidade, versões e vínculo
    const movedDir = path.join(watchDir, 'notas', 'sub');
    fs.mkdirSync(movedDir, { recursive: true });
    const movedPath = path.join(movedDir, 'movida.md');
    fs.renameSync(origPath, movedPath);

    const sMove = await syncFolder(watchDir, client, stateFile, {
      deviceName: 'vscode-reconcile',
      label: 'pasta-rec',
      requireStability: false,
    });
    assert.equal(sMove.report['notas/sub/movida.md'].status, 'movido');
    assert.equal(sMove.report['notas/sub/movida.md'].item_id, noteId);
    const vers = await client.getItemVersions(noteId);
    assert.deepEqual(vers.versions.map(v => v.revision), [1, 2]);
    assert.equal(vers.relative_path, 'notas/sub/movida.md');
    const byWork = await client.listItems({ folder_id: folderId, citation_key: 'rec2026' });
    assert.equal(byWork.total, 1);
    assert.equal(byWork.items[0].item_id, noteId);

    // Exclusão local arquiva, oculta da busca e listagem padrão, mas preserva histórico
    fs.unlinkSync(movedPath);
    const sDel = await syncFolder(watchDir, client, stateFile, {
      deviceName: 'vscode-reconcile',
      label: 'pasta-rec',
      requireStability: false,
    });
    assert.equal(sDel.report['notas/sub/movida.md'].status, 'arquivado');
    const hiddenItems = await client.listItems({ folder_id: folderId });
    assert.equal(hiddenItems.items.some(i => i.item_id === noteId), false);
    const allItems = await client.listItems({ folder_id: folderId, include_archived: true });
    assert.equal(allItems.items.some(i => i.item_id === noteId && i.archived), true);
    const searchHidden = await client.search({ query: 'reconciliacao', mode: 'notes' });
    assert.equal(searchHidden.results.some(r => r.item_id === noteId), false);
    const keptV1 = await client.getVersionContent(noteId, 1);
    assert.deepEqual(keptV1.bytes, v1);

    // Restauração automática quando o arquivo retorna com mesmo conteúdo
    fs.writeFileSync(movedPath, v2);
    const sRest = await syncFolder(watchDir, client, stateFile, {
      deviceName: 'vscode-reconcile',
      label: 'pasta-rec',
      requireStability: false,
    });
    assert.equal(sRest.report['notas/sub/movida.md'].status, 'restaurado');
    assert.equal(sRest.report['notas/sub/movida.md'].item_id, noteId);
    const searchBack = await client.search({ query: 'reconciliacao', mode: 'notes' });
    assert.equal(searchBack.results.some(r => r.item_id === noteId), true);

    // Pasta desconectada (removida) não arquiva nada
    const backupDir = path.join(tmpDir, 'pasta-reconcile-backup');
    fs.renameSync(watchDir, backupDir);
    const sMissing = await syncFolder(watchDir, client, stateFile, {
      deviceName: 'vscode-reconcile',
      label: 'pasta-rec',
      requireStability: false,
    });
    assert.equal(sMissing.status, 'pasta_indisponivel');
    assert.equal(sMissing.reconciliation.mass_archive_blocked, true);
    assert.equal((await client.listItems({ folder_id: folderId })).total, 2);

    // Diretório vazio no lugar (novo inode / volume desmontado) não arquiva nada
    fs.mkdirSync(watchDir, { recursive: true });
    const sEmptyMount = await syncFolder(watchDir, client, stateFile, {
      deviceName: 'vscode-reconcile',
      label: 'pasta-rec',
      requireStability: false,
    });
    assert.equal(sEmptyMount.status, 'pasta_indisponivel');
    assert.equal(sEmptyMount.reconciliation.mass_archive_blocked, true);
    assert.equal((await client.listItems({ folder_id: folderId })).total, 2);

    // Restaura pasta original e confirma arquivamento/restauração via API explícita
    fs.rmSync(watchDir, { recursive: true, force: true });
    fs.renameSync(backupDir, watchDir);
    await client.archiveItem(noteId);
    assert.equal((await client.listItems({ folder_id: folderId, archived_only: true })).items[0].item_id, noteId);
    await client.restoreItem(noteId);
    assert.equal((await client.listItems({ folder_id: folderId })).total, 2);

    // Cópias ambíguas (2 ausentes -> 1 nova) não são unidas pelo syncFolder
    const dupContent = Buffer.from('# Copia Ambigua\nMesmo conteudo exato.\n', 'utf8');
    const c1Path = path.join(watchDir, 'notas', 'dup1.md');
    const c2Path = path.join(watchDir, 'notas', 'dup2.md');
    fs.writeFileSync(c1Path, dupContent);
    fs.writeFileSync(c2Path, dupContent);
    const sDup = await syncFolder(watchDir, client, stateFile, {
      deviceName: 'vscode-reconcile',
      label: 'pasta-rec',
      requireStability: false,
    });
    const dup1Id = sDup.report['notas/dup1.md'].item_id;
    const dup2Id = sDup.report['notas/dup2.md'].item_id;
    assert.notEqual(dup1Id, dup2Id);

    fs.unlinkSync(c1Path);
    fs.unlinkSync(c2Path);
    const cNewPath = path.join(watchDir, 'notas', 'dup-novo.md');
    fs.writeFileSync(cNewPath, dupContent);
    const sAmb = await syncFolder(watchDir, client, stateFile, {
      deviceName: 'vscode-reconcile',
      label: 'pasta-rec',
      requireStability: false,
    });
    assert.equal(sAmb.reconciliation.ambiguous.length, 1);
    assert.equal(sAmb.report['notas/dup-novo.md'].status, 'enviado');
    assert.ok(![dup1Id, dup2Id].includes(sAmb.report['notas/dup-novo.md'].item_id));
    assert.equal(sAmb.report['notas/dup1.md'].status, 'arquivado');
    assert.equal(sAmb.report['notas/dup2.md'].status, 'arquivado');

    // Arquivo confirmado temporariamente vazio (0 bytes) não deve ser arquivado
    fs.writeFileSync(cNewPath, '');
    const sEmptyFile = await syncFolder(watchDir, client, stateFile, {
      deviceName: 'vscode-reconcile',
      label: 'pasta-rec',
      requireStability: false,
    });
    assert.equal(sEmptyFile.report['notas/dup-novo.md'].status, 'ignorado');
    assert.equal(sEmptyFile.reconciliation.mass_archive_blocked, true);
    assert.equal(sEmptyFile.reconciliation.block_reason, 'incomplete_snapshot');
    assert.equal((await client.listItems({ folder_id: folderId })).items.some(i => i.relative_path === 'notas/dup-novo.md'), true);
    fs.writeFileSync(cNewPath, dupContent);

    // Garante que extension.js escuta onDidDelete nos dois observadores e respeita folder_id na restauração
    const extSrc = fs.readFileSync(path.join(__dirname, 'extension.js'), 'utf8');
    assert.match(extSrc, /libWatcher\.onDidDelete\(/);
    assert.match(extSrc, /syncWatcher\.onDidDelete\(/);
    assert.match(extSrc, /folder_id === restored\.folder_id/);
    assert.match(extSrc, /isInsideOrEqual\(resolvedRoot, dest\)/);
  });

  it('forwards tags, author, year, scope and citationKey filters in search()', async () => {
    const tokenOut2 = execFileSync(
      PYTHON,
      ['-B', '-X', 'utf8', path.join(REPO_ROOT, 'backend', 'tokens.py'), '--data', dataDir, 'criar', 'vscode-search'],
      { encoding: 'utf8' },
    );
    const issued2 = JSON.parse(tokenOut2.slice(tokenOut2.indexOf('{'), tokenOut2.lastIndexOf('}') + 1));
    const client = new RepertorioClient({ baseUrl, getToken: async () => issued2.token });
    const folder = await client.registerFolder('vscode-search', 'filtros');

    await client.importFile({
      folderId: folder.folder_id,
      relativePath: 'referencias/filtros.bib',
      bytes: Buffer.from('@article{dias2023,title={Latencia Urbana},author={Marina Dias},year=2023,doi={10.1/dias2023}}', 'utf8'),
      baseVersion: 0,
    });
    const noteMatch = await client.importFile({
      folderId: folder.folder_id,
      relativePath: 'notas/match.md',
      bytes: Buffer.from('---\ntags: [mestrado, redes]\n---\n\n# Match\n\nAnalise de latencia urbana.\n', 'utf8'),
      baseVersion: 0,
      citationKeys: ['dias2023'],
    });
    await client.importFile({
      folderId: folder.folder_id,
      relativePath: 'notas/other.md',
      bytes: Buffer.from('---\ntags: [geral]\n---\n\n# Outra\n\nAnalise de latencia urbana.\n', 'utf8'),
      baseVersion: 0,
    });

    const resp = await client.search({
      query: 'latencia urbana',
      mode: 'notes',
      scope: 'notes',
      tags: ['mestrado', 'redes'],
      author: 'Marina Dias',
      year: 2023,
      citationKey: 'dias2023',
      limit: 5,
    });
    assert.deepEqual(resp.tags, ['mestrado', 'redes']);
    assert.equal(resp.author, 'Marina Dias');
    assert.equal(resp.year, 2023);
    assert.deepEqual(resp.results.map(r => r.item_id), [noteMatch.item_id]);
  });

  it('persists, distinguishes, detects uncertainty and opens PDF URL for two citations of the same work', async () => {
    const tokenOut = execFileSync(
      PYTHON,
      ['-B', '-X', 'utf8', path.join(REPO_ROOT, 'backend', 'tokens.py'), '--data', dataDir, 'criar', 'vscode-citations'],
      { encoding: 'utf8' },
    );
    const issued = JSON.parse(tokenOut.slice(tokenOut.indexOf('{'), tokenOut.lastIndexOf('}') + 1));
    const client = new RepertorioClient({ baseUrl, getToken: async () => issued.token });
    const folder = await client.registerFolder('vscode-citations', 'artigos-citacao');

    await client.importFile({
      folderId: folder.folder_id,
      relativePath: 'referencias/cit.bib',
      bytes: Buffer.from('@article{mendes2025,title={Escalonamento Veicular},author={Ana Mendes},year=2025,doi={10.1/mendes2025}}', 'utf8'),
      baseVersion: 0,
    });
    const pdfBytes = Buffer.from('%PDF-1.4 mendes v1 content');
    const docItem = await client.importFile({
      folderId: folder.folder_id,
      relativePath: 'artigos/mendes2025.pdf',
      bytes: pdfBytes,
      baseVersion: 0,
      citationKeys: ['mendes2025'],
    });

    const docPath = path.join(tmpDir, 'dissertacao.typ');
    const originalText = [
      'O escalonamento preditivo reduz filas na borda veicular @mendes2025.',
      '',
      'Nos experimentos urbanos, o consumo de banda caiu em 18% @mendes2025.',
    ].join('\n');

    const occs = extractCitationOccurrences(originalText, docPath);
    assert.equal(occs.length, 2);

    const anchor1 = buildCitationAnchor(originalText, docPath, occs[0].offset, 'mendes2025');
    const anchor2 = buildCitationAnchor(originalText, docPath, occs[1].offset, 'mendes2025');

    const rec1 = await client.createCitationOccurrence({
      docPath,
      citationKey: 'mendes2025',
      anchor: anchor1,
      hit: {
        item_id: docItem.item_id,
        revision: 1,
        kind: 'document',
        title: 'Escalonamento Veicular',
        relative_path: 'artigos/mendes2025.pdf',
        page: 2,
        ocr: true,
        extraction_mode: 'OCR',
        text: 'Predictive scheduling reduces queues at vehicular edge nodes.',
        context: { section: '2. Architecture', before: 'Edge nodes coordinate locally.', after: 'Queue delay drops.' },
      },
    });
    const rec2 = await client.createCitationOccurrence({
      docPath,
      citationKey: 'mendes2025',
      anchor: anchor2,
      hit: {
        item_id: docItem.item_id,
        revision: 1,
        kind: 'document',
        title: 'Escalonamento Veicular',
        relative_path: 'artigos/mendes2025.pdf',
        page: 7,
        ocr: false,
        extraction_mode: 'texto',
        text: 'Urban evaluations measured an 18% bandwidth reduction.',
        context: { section: '5. Results', before: 'Baseline uses flooding.', after: 'Latency remained stable.' },
      },
    });
    assert.equal(rec1.page, 2);
    assert.equal(rec1.ocr, true);
    assert.equal(rec2.page, 7);
    assert.equal(rec2.ocr, false);

    // Simula reabrir arquivo após inserir parágrafo novo e inverter ordem das frases
    const editedText = [
      'Novo parágrafo introdutório adicionado antes das citações.',
      '',
      'Nos experimentos urbanos, o consumo de banda caiu em 18% @mendes2025.',
      '',
      'O escalonamento preditivo reduz filas na borda veicular @mendes2025.',
    ].join('\n');
    const fetched = await client.listCitationOccurrences({ docPath });
    assert.equal(fetched.total, 2);
    const resolved = resolveDocumentCitations(editedText, docPath, fetched.citations);
    assert.equal(resolved.occurrences.length, 2);
    assert.equal(resolved.occurrences[0].record.page, 7);
    assert.equal(resolved.occurrences[0].record.ocr, false);
    assert.equal(resolved.occurrences[0].uncertain, false);
    assert.equal(resolved.occurrences[1].record.page, 2);
    assert.equal(resolved.occurrences[1].record.ocr, true);
    assert.equal(resolved.occurrences[1].uncertain, false);

    // Verifica que URL gerada para abrir PDF na página responde HTTP 200 com os bytes exatos
    const target = buildPdfPageOpenTarget({
      mode: 'local',
      baseUrl,
      itemId: rec1.source_item_id,
      revision: rec1.source_revision,
      page: rec1.page,
    });
    assert.match(target.url, /\/v1\/items\/.+\/versions\/1\/content#page=2$/);
    const pdfRes = await fetch(target.url, { headers: { Authorization: `Bearer ${issued.token}` } });
    assert.equal(pdfRes.status, 200);
    const downloaded = Buffer.from(await pdfRes.arrayBuffer());
    assert.deepEqual(downloaded, pdfBytes);

    // Atualiza PDF para v2 -> ambas ocorrências devem sinalizar revisão desatualizada
    await client.importFile({
      folderId: folder.folder_id,
      relativePath: 'artigos/mendes2025.pdf',
      bytes: Buffer.from('%PDF-1.4 mendes v2 content'),
      baseVersion: 1,
    });
    const afterV2 = await client.listCitationOccurrences({ docPath });
    const resolvedV2 = resolveDocumentCitations(editedText, docPath, afterV2.citations);
    assert.equal(resolvedV2.occurrences[0].uncertain, true);
    assert.equal(resolvedV2.occurrences[0].reason, 'source_revision_changed');
    assert.equal(resolvedV2.occurrences[1].uncertain, true);
    assert.equal(resolvedV2.occurrences[1].reason, 'source_revision_changed');
  });

  it('verifies multiple cited keys, work without PDF, unknown key and unavailable index against live uvicorn', async () => {
    const tokenOut = execFileSync(
      PYTHON,
      ['-B', '-X', 'utf8', path.join(REPO_ROOT, 'backend', 'tokens.py'), '--data', dataDir, 'criar', 'vscode-claim-scope'],
      { encoding: 'utf8' },
    );
    const issued = JSON.parse(tokenOut.slice(tokenOut.indexOf('{'), tokenOut.lastIndexOf('}') + 1));
    const client = new RepertorioClient({ baseUrl, getToken: async () => issued.token });
    const folder = await client.registerFolder('vscode-claim-scope', 'conferencia-escopo');

    await client.importFile({
      folderId: folder.folder_id,
      relativePath: 'referencias/escopo.bib',
      bytes: Buffer.from([
        '@article{compdf2026,title={Obra Com PDF},year=2026,doi={10.1/compdf2026}}',
        '@article{sempdf2026,title={Obra Sem PDF},year=2026,doi={10.1/sempdf2026}}',
      ].join('\n'), 'utf8'),
      baseVersion: 0,
    });
    await client.importFile({
      folderId: folder.folder_id,
      relativePath: 'artigos/compdf2026.pdf',
      bytes: Buffer.from('%PDF-1.4 compdf sem indice'),
      baseVersion: 0,
      citationKeys: ['compdf2026'],
    });

    const report = await verifyClaimWithClient(client, {
      claim: 'O protocolo reduz a fila [@compdf2026; @sempdf2026; @desconhecida2026].',
      fileName: 'artigo.md',
      limit: 5,
    });
    assert.deepEqual(report.citedKeys, ['compdf2026', 'sempdf2026', 'desconhecida2026']);
    assert.equal(report.checks[0].status, 'index_unavailable');
    assert.equal(report.checks[1].status, 'no_support');
    assert.equal(report.checks[1].noSupportReason, 'no_linked_documents');
    assert.equal(report.checks[2].status, 'unknown_key');
    assert.equal(report.expanded, null);

    const md = formatClaimVerificationMarkdown(report);
    assert.match(md, /Índice indisponível/);
    assert.match(md, /não possui documento \(PDF\) vinculado/);
    assert.match(md, /Chave desconhecida/);
    assert.match(md, /Escopo respeitado/);
    assert.doesNotMatch(md, /Sugestões em outras obras/);

    const expandedReport = await expandClaimVerification(client, report, { limit: 5 });
    assert.equal(expandedReport.expanded.requested, true);
    assert.equal(expandedReport.expanded.status, 'index_unavailable');
    const expandedMd = formatClaimVerificationMarkdown(expandedReport);
    assert.match(expandedMd, /Sugestões em outras obras \(fora do escopo citado\)/);
    assert.match(expandedMd, /Índice indisponível/);
  });
});

describe('LocalEngine automatic lifecycle tests', () => {
  it('starts on a free port, serves requests, and stops cleanly', async () => {
    const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'repertorio-local-eng-'));
    const dataDir = path.join(tmp, 'lib');
    const engine = new LocalEngine({
      getOptions: () => ({
        extensionPath: REPO_ROOT,
        workspaceFolders: [PROJECT_ROOT],
        libraryDir: dataDir,
        modelsDir: path.join(tmp, 'no-models'),
      }),
    });
    try {
      const info = await engine.ensureRunning();
      assert.ok(engine.isRunning());
      assert.ok(info.port > 0);
      assert.equal(info.dataDir, path.join(dataDir, '.repertorio'));

      const client = new RepertorioClient({ baseUrl: info.url });
      const h = await client.health();
      assert.equal(h.status, 'ok');
      assert.equal(h.models.e5, false);
      assert.equal(h.models.cross, false);

      const folder = await client.registerFolder('pc-local', 'notas');
      const body = Buffer.from('# Local\nMotor iniciado automaticamente.\n', 'utf8');
      const imp = await client.importFile({
        folderId: folder.folder_id,
        relativePath: 'notas/local.md',
        bytes: body,
        baseVersion: 0,
      });
      assert.equal(imp.revision, 1);

      const got = await client.getVersionContent(imp.item_id, 1);
      assert.deepEqual(got.bytes, body);
    } finally {
      await engine.stop();
      assert.equal(engine.isRunning(), false);
      await wait(300);
      try {
        fs.rmSync(tmp, { recursive: true, force: true });
      } catch {
        // Liberação tardia de handle no Windows
      }
    }
  });

  it('handles stop/restart during startup quickly without 20s hang', async () => {
    const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'repertorio-local-rst-'));
    const dataDir = path.join(tmp, 'lib');
    const engine = new LocalEngine({
      getOptions: () => ({
        extensionPath: REPO_ROOT,
        workspaceFolders: [PROJECT_ROOT],
        libraryDir: dataDir,
        modelsDir: path.join(tmp, 'no-models'),
      }),
    });
    const t0 = Date.now();
    try {
      const firstAttempt = engine.ensureRunning().catch(err => err);
      await wait(120);
      const restarted = await engine.restart();
      const firstResult = await firstAttempt;
      const elapsed = Date.now() - t0;

      assert.ok(firstResult instanceof Error);
      assert.equal(firstResult.cancelled, true);
      assert.ok(restarted && restarted.port > 0);
      assert.ok(engine.isRunning());
      assert.ok(elapsed < 10000, `Restart demorou demais: ${elapsed}ms`);

      const h = await new RepertorioClient({ baseUrl: restarted.url }).health();
      assert.equal(h.status, 'ok');
    } finally {
      await engine.stop();
      await wait(250);
      try { fs.rmSync(tmp, { recursive: true, force: true }); } catch { /* noop */ }
    }
  });
});

describe('linter.js scientific writing review tests', () => {
  it('masks comments, code, URLs, Typst directives and References section preserving length and newlines', () => {
    const typ = [
      '// comentario superior sempre',
      '#set page(margin: (top: 3cm, left: 3cm))',
      'Veja https://exemplo.com/sempre e `nunca`.',
      'Texto real com sempre aqui.',
      '',
      '= Referências bibliográficas',
      'OBRAS SEMPRE CITADAS AQUI.',
    ].join('\n');
    const masked = maskNonProse(typ, 'doc.typ');
    assert.equal(masked.length, typ.length);
    assert.equal(masked.split('\n').length, typ.split('\n').length);
    const hits = lintDocument(typ, { fileName: 'doc.typ', crossSection: true });
    assert.equal(hits.length, 1);
    assert.equal(hits[0].code, 'generalizacao');
    assert.equal(hits[0].snippet, 'sempre');
  });

  it('detects all scientific writing categories accurately', () => {
    const longPara = Array.from({ length: 145 }, (_, i) => `palavra${i}`).join(' ');
    const text = [
      'O sistema sempre responde em 10ms e claramente funciona.',
      'A abordagem melhora o resultado.',
      'Mas o algoritmo é 20% superior ao baseline de referência.',
      'Estudos mostram que a latência cai em 5 seg. com 4 mb de buffer.',
      'A sigla XYZPQ aparece sem explicação.',
      'O artigo alterna percentil 95 e p95 no mesmo texto.',
      'Veja também @inexistente2026 aqui.',
      '',
      longPara,
    ].join('\n');
    const hits = lintDocument(text, {
      fileName: 'artigo.md',
      knownKeys: new Set(['cavalcanti2025']),
      crossSection: true,
    });
    const codes = new Set(hits.map(h => h.code));
    assert.ok(codes.has('generalizacao'));
    assert.ok(codes.has('certeza-sem-prova'));
    assert.ok(codes.has('comparacao-sem-metrica'));
    assert.ok(codes.has('citacao-vaga'));
    assert.ok(codes.has('unidades-metricas'));
    assert.ok(codes.has('sigla-sem-definicao'));
    assert.ok(codes.has('terminologia-mista'));
    assert.ok(codes.has('paragrafo-longo'));
    assert.ok(codes.has('citacao-desconhecida'));

    // Comparação com número e baseline NÃO deve ser sinalizada
    assert.equal(hits.filter(h => h.snippet === 'superior').length, 0);
    // extractCitations e extractSentenceAt
    const cites = extractCitations('Texto com @a2025 e \\cite{b2024, c2023}.', 't.tex');
    assert.deepEqual(cites.map(c => c.key), ['a2025', 'b2024', 'c2023']);
    const sent = extractSentenceAt('Primeira. Segunda frase com @a2025. Terceira.', 20);
    assert.equal(sent, 'Segunda frase com @a2025.');
  });

  it('formats claim verification report distinguishing lack of support from contradiction', () => {
    const md = formatClaimVerificationMarkdown({
      claim: 'O protocolo reduz latência.',
      citationKey: 'cavalcanti2025',
      mode: 'refined',
      response: {
        index_ready: true,
        insufficient_evidence: true,
        warning: 'Possível evidência insuficiente.',
        results: [{
          title: 'Midd4VC',
          citation_key: 'cavalcanti2025',
          page: 5,
          ocr: true,
          logit: -1.2,
          text: 'Trecho recuperado.',
        }],
      },
    });
    assert.match(md, /Possível falta de apoio/);
    assert.match(md, /contradição explícita/);
    assert.match(md, /Checklist rápido/);
  });

  it('produces zero findings inside comments or references of synthetic samples', () => {
    const rascunho = 'Todos os sistemas são sempre melhores. Estudos mostram que isso prova que o método é superior. Veja @exemplo.';
    const rHits = lintDocument(rascunho, { fileName: 'rascunho.md', crossSection: true });
    assert.ok(rHits.length >= 3);

    const preProj = '// margens: superior/esquerda 3 cm\n= Introdução\nUm exemplo.\n= Referências bibliográficas\nTodos sempre demonstram que o método é superior.';
    const refIdx = preProj.indexOf('= Referências bibliográficas');
    assert.ok(refIdx > 0);
    const pHits = lintDocument(preProj, { fileName: 'pre-projeto.typ', crossSection: true });
    assert.equal(pHits.filter(h => h.start >= refIdx).length, 0);
    // "superior" está dentro de comentário "// margens: superior/esquerda 3 cm"
    assert.equal(pHits.filter(h => h.snippet.toLowerCase() === 'superior').length, 0);
  });
});

describe('citations.js occurrence linking and hover tests', () => {
  it('extracts standard citations in Markdown, Typst (including tables) and LaTeX while ignoring non-prose', () => {
    const md = [
      '<!-- [@ignorar] -->',
      'Veja `[@codigo]` e https://exemplo.com/@url e contato@dominio.com.',
      'Primeiro [@silva2025; @costa2024, p. 4] e depois @lima2023.',
    ].join('\n');
    const mdOccs = extractCitationOccurrences(md, 'texto.md');
    assert.deepEqual(mdOccs.map(o => o.key), ['silva2025', 'costa2024', 'lima2023']);
    assert.equal(mdOccs[0].occurrenceIndex, 0);

    const typ = [
      '// @comentado',
      '#table([Resultado], [Evidência @mendes2025])',
      'Outro parágrafo com @mendes2025.',
    ].join('\n');
    const typOccs = extractCitationOccurrences(typ, 'doc.typ');
    assert.deepEqual(typOccs.map(o => o.key), ['mendes2025', 'mendes2025']);
    assert.deepEqual(typOccs.map(o => o.occurrenceIndex), [0, 1]);
    // Em Typst, [...] é bloco de conteúdo: o texto da célula deve permanecer na âncora
    assert.match(typOccs[0].sentence, /Evidência/);

    // Emoji (não-BMP) não deve deslocar offsets UTF-16 no mascaramento
    const emojiMd = '🚀 <!-- [@oculto] --> Texto real [@visivel2025].';
    const emojiOccs = extractCitationOccurrences(emojiMd, 'emoji.md');
    assert.deepEqual(emojiOccs.map(o => o.key), ['visivel2025']);

    // Plus-addressing em email não deve ser extraído como citação
    const plusMd = 'Envie para usuario+tag@dominio.com e cite @real2025.';
    assert.deepEqual(extractCitationOccurrences(plusMd, 'mail.md').map(o => o.key), ['real2025']);

    // Crases de aspas em LaTeX não devem esconder \cite{...}
    const tex = [
      '% \\cite{comentado}',
      "Como visto em ``aspas'' \\cite[p. 4]{a2025, b2024} e ``outra'' \\citep{c2023}.",
    ].join('\n');
    const texOccs = extractCitationOccurrences(tex, 'artigo.tex');
    assert.deepEqual(texOccs.map(o => o.key), ['a2025', 'b2024', 'c2023']);

    const atPos = findCitationAtOffset(tex, 'artigo.tex', tex.indexOf('b2024') + 2);
    assert.equal(atPos.key, 'b2024');
  });

  it('distinguishes edited/swapped occurrences, leaves new unrelated citations unlinked, and flags uncertainty cases', () => {
    const initial = [
      'A política de cancelamento antecipado economiza energia nos veículos @silva2025.',
      '',
      'Nos cenários de alta densidade, a latência p95 caiu drasticamente @silva2025.',
    ].join('\n');
    const initOccs = extractCitationOccurrences(initial, 'tese.md');
    const mkRec = (id, occIdx, page, ocr, excerpt) => ({
      id,
      citation_key: 'silva2025',
      source_revision: 1,
      source_current_revision: 1,
      source_archived: false,
      source_kind: 'document',
      source_title: 'Midd4VC',
      page,
      ocr,
      extraction_mode: ocr ? 'OCR' : 'texto',
      excerpt,
      context: { section: `Seção ${page}` },
      anchor: {
        prefix: initOccs[occIdx].prefix,
        suffix: initOccs[occIdx].suffix,
        sentence: initOccs[occIdx].sentence,
        offset: initOccs[occIdx].offset,
        occurrence: occIdx,
      },
    });
    const records = [
      mkRec('r1', 0, 3, true, 'Trecho energia.'),
      mkRec('r2', 1, 9, false, 'Trecho p95.'),
    ];

    // Troca ordem, faz leve edição e adiciona uma terceira citação não relacionada
    const edited = [
      'Nos cenários de alta densidade, a latência p95 caiu bastante @silva2025.',
      '',
      'Uma frase totalmente nova sobre outro assunto aparece aqui @silva2025.',
      '',
      'A política de cancelamento antecipado economiza energia nos veículos @silva2025.',
    ].join('\n');
    const res = resolveDocumentCitations(edited, 'tese.md', records);
    assert.equal(res.occurrences[0].record.id, 'r2');
    assert.equal(res.occurrences[0].uncertain, false);
    assert.equal(res.occurrences[1].status, 'unlinked');
    assert.equal(res.occurrences[1].record, null);
    assert.equal(res.occurrences[2].record.id, 'r1');
    assert.equal(res.occurrences[2].uncertain, false);

    // Reescrita pesada -> context_changed
    const rewritten = 'Texto inteiramente reescrito com palavras bem distintas @silva2025.';
    const rwRes = resolveDocumentCitations(rewritten, 'tese.md', [records[0]]);
    assert.equal(rwRes.occurrences[0].uncertain, true);
    assert.equal(rwRes.occurrences[0].reason, 'context_changed');

    // Contexto duplicado -> duplicate_context em ambas
    const dupText = [
      'A política de cancelamento antecipado economiza energia nos veículos @silva2025.',
      '',
      'A política de cancelamento antecipado economiza energia nos veículos @silva2025.',
    ].join('\n');
    const dupRes = resolveDocumentCitations(dupText, 'tese.md', [records[0]]);
    assert.equal(dupRes.occurrences[0].uncertain, true);
    assert.equal(dupRes.occurrences[0].reason, 'duplicate_context');
    assert.equal(dupRes.occurrences[1].uncertain, true);
    assert.equal(dupRes.occurrences[1].reason, 'duplicate_context');

    // Ambíguo (dois registros idênticos para a mesma ocorrência)
    const ambRes = resolveDocumentCitations(initial.split('\n')[0], 'tese.md', [records[0], { ...records[1], anchor: records[0].anchor }]);
    assert.equal(ambRes.occurrences[0].uncertain, true);
    assert.equal(ambRes.occurrences[0].reason, 'ambiguous');

    // Fonte arquivada e revisão alterada
    const archRes = resolveDocumentCitations(initial.split('\n')[0], 'tese.md', [{ ...records[0], source_archived: true }]);
    assert.equal(archRes.occurrences[0].uncertain, true);
    assert.equal(archRes.occurrences[0].reason, 'source_archived');
    const revRes = resolveDocumentCitations(initial.split('\n')[0], 'tese.md', [{ ...records[0], source_current_revision: 2 }]);
    assert.equal(revRes.occurrences[0].uncertain, true);
    assert.equal(revRes.occurrences[0].reason, 'source_revision_changed');
  });

  it('formats hover parts separating untrusted content from trusted command links and builds PDF targets', () => {
    const parts = formatCitationHoverParts({
      work: { citation_key: 'silva2025', title: 'Obra X', year: 2025, entry_type: 'article', metadata: { author: 'Ana Silva' } },
      match: {
        status: 'uncertain',
        uncertain: true,
        warning: 'O texto mudou.',
        record: {
          source_kind: 'document',
          source_revision: 1,
          page: 5,
          ocr: true,
          extraction_mode: 'OCR',
          excerpt: 'Trecho com [link malicioso](command:foo.bar).',
          context: { section: '3. Resultados', before: 'Antes.', after: 'Depois.' },
        },
      },
      commandUris: {
        openPdf: 'command:repertorio.openCitationPdf?%5B%5D',
        preview: 'command:repertorio.previewCitationOccurrence?%5B%5D',
        rebind: 'command:repertorio.rebindCitation?%5B%5D',
      },
    });
    assert.match(parts.contentMarkdown, /Vínculo incerto/);
    assert.match(parts.contentMarkdown, /v1 · p\. 5/);
    assert.match(parts.contentMarkdown, /OCR/);
    assert.match(parts.contentMarkdown, /3\. Resultados/);
    assert.match(parts.contentMarkdown, /Antes\./);
    assert.match(parts.contentMarkdown, /Depois\./);
    assert.doesNotMatch(parts.contentMarkdown, /repertorio\.openCitationPdf/);
    assert.match(parts.actionsMarkdown, /Abrir PDF na p\. 5/);
    assert.match(parts.actionsMarkdown, /Ver trecho completo/);
    assert.match(parts.actionsMarkdown, /Reconfirmar \/ revincular trecho/);

    const fileTarget = buildPdfPageOpenTarget({
      mode: 'remote',
      localFilePath: path.join(os.tmpdir(), 'artigo.pdf'),
      page: 4,
    });
    assert.equal(fileTarget.kind, 'file');
    assert.match(fileTarget.url, /^file:\/\/.+artigo\.pdf#page=4$/);
  });

  it('keeps packaging, manifest commands and untrusted hover markdown contracts intact', () => {
    const extSrc = fs.readFileSync(path.join(__dirname, 'extension.js'), 'utf8');
    const pkg = JSON.parse(fs.readFileSync(path.join(__dirname, 'package.json'), 'utf8'));
    const packSrc = fs.readFileSync(path.join(REPO_ROOT, 'empacotar.py'), 'utf8');

    assert.match(extSrc, /contentMd\.isTrusted\s*=\s*false/);
    assert.match(extSrc, /enabledCommands:\s*HOVER_ENABLED_COMMANDS/);
    assert.match(extSrc, /replace\(\/\\\(\/g,\s*'%28'\)/);
    assert.match(extSrc, /const minimalRef = \{ docPath: doc\.fileName, occurrenceId: match\.record\.id \}/);
    assert.match(extSrc, /isInsideOrEqual\(resolvedRoot, candidate\)/);
    assert.match(extSrc, /vinculo-citacao-incerto/);
    assert.ok(pkg.contributes.commands.some(c => c.command === 'repertorio.openCitationAtCursor'));
    assert.ok(pkg.contributes.commands.some(c => c.command === 'repertorio.rebindCitation'));
    assert.match(packSrc, /'citations\.js'/);
    assert.match(packSrc, /'003\.sql'/);
  });
});

describe('claim verification scoping tests', () => {
  it('extracts unique citation keys in order across formats and strips them cleanly from the query', () => {
    assert.deepEqual(
      extractClaimCitationKeys('A latência cai [@obraA; @obraB, p. 4] e depois [@obraA].', 'tese.md'),
      ['obraA', 'obraB'],
    );
    assert.equal(
      stripCitationsFromClaim('A latência cai [@obraA; @obraB, p. 4].', 'tese.md'),
      'A latência cai.',
    );

    assert.deepEqual(
      extractClaimCitationKeys('Resultado @silva2025. e também @costa2024.', 'texto.typ'),
      ['silva2025', 'costa2024'],
    );
    assert.equal(
      stripCitationsFromClaim('Resultado @silva2025 e também @costa2024.', 'texto.typ'),
      'Resultado e também.',
    );

    assert.deepEqual(
      extractClaimCitationKeys('Segundo \\citep[p. 4]{alfa2025, beta2024} e \\cite{alfa2025}.', 'artigo.tex'),
      ['alfa2025', 'beta2024'],
    );
    assert.equal(
      stripCitationsFromClaim('Segundo \\citep[p. 4]{alfa2025, beta2024}.', 'artigo.tex'),
      'Segundo.',
    );

    // Ignora email, URL, código inline e comentários
    const noisy = 'Contato a+b@dominio.com https://exemplo.com/@url `@codigo` <!-- [@oculto] --> Texto real [@real2026].';
    assert.deepEqual(extractClaimCitationKeys(noisy, 'nota.md'), ['real2026']);
    assert.equal(stripCitationsFromClaim('[@so_chave]', 'nota.md'), '[@so_chave]');
  });

  it('checks multiple works separately and never widens scope automatically', async () => {
    const searchCalls = [];
    const client = {
      async health() { return { models: { cross: true } }; },
      async listWorks() {
        return {
          works: [
            { citation_key: 'obraA', title: 'Obra A', items_count: 1 },
            { citation_key: 'obraB', title: 'Obra B', items_count: 1 },
            { citation_key: 'obraC', title: 'Obra C', items_count: 1 },
          ],
        };
      },
      async search(params) {
        searchCalls.push(params);
        if (params.citationKey === 'obraA') {
          return {
            mode: 'refined',
            index_ready: true,
            insufficient_evidence: false,
            results: [{ title: 'Obra A', citation_key: 'obraA', page: 3, ocr: false, logit: 1.2, text: 'Trecho em A.' }],
          };
        }
        if (params.citationKey === 'obraB') {
          return { mode: 'refined', index_ready: true, insufficient_evidence: false, results: [] };
        }
        throw new Error(`Busca inesperada fora do escopo: ${JSON.stringify(params)}`);
      },
    };

    const report = await verifyClaimWithClient(client, {
      claim: 'O método reduz a latência [@obraA; @obraB].',
      fileName: 'tese.md',
      limit: 5,
    });

    assert.equal(searchCalls.length, 2);
    assert.equal(searchCalls[0].citationKey, 'obraA');
    assert.equal(searchCalls[1].citationKey, 'obraB');
    assert.equal(searchCalls[0].query, 'O método reduz a latência.');
    assert.ok(searchCalls.every(c => Boolean(c.citationKey)));

    assert.equal(report.checks[0].status, 'evidence_found');
    assert.equal(report.checks[1].status, 'no_support');
    assert.equal(report.checks[1].noSupportReason, 'no_matching_passages');

    const md = formatClaimVerificationMarkdown(report);
    assert.match(md, /## Resumo por chave citada/);
    assert.match(md, /`@obraA`.*1 trecho\(s\)/);
    assert.match(md, /`@obraB`.*sem apoio encontrado/);
    assert.match(md, /Trecho em A\./);
    assert.match(md, /não.*significa contradição explícita/i);
    assert.match(md, /Escopo respeitado/);
    assert.doesNotMatch(md, /Sugestões em outras obras/);
  });

  it('handles unknown keys alone and mixed with known keys without searching other works', async () => {
    const searchCalls = [];
    const client = {
      async health() { return { models: { cross: false } }; },
      async listWorks() {
        return { works: [{ citation_key: 'obraA', title: 'Obra A', items_count: 1 }] };
      },
      async search(params) {
        searchCalls.push(params);
        if (params.citationKey === 'obraA') {
          return {
            mode: 'paragraphs',
            index_ready: true,
            insufficient_evidence: false,
            results: [{ title: 'Obra A', citation_key: 'obraA', page: 2, text: 'Evidência A.' }],
          };
        }
        throw new Error(`Busca indevida: ${JSON.stringify(params)}`);
      },
    };

    const alone = await verifyClaimWithClient(client, {
      claim: 'Afirmação sem obra @naoexiste2026.',
      fileName: 'tese.typ',
    });
    assert.equal(searchCalls.length, 0);
    assert.equal(alone.checks[0].status, 'unknown_key');
    const aloneMd = formatClaimVerificationMarkdown(alone);
    assert.match(aloneMd, /Chave desconhecida/);
    assert.match(aloneMd, /não ampliada automaticamente|não foi ampliada automaticamente/);
    assert.match(aloneMd, /não\*\* significa contradição explícita/);

    const mixed = await verifyClaimWithClient(client, {
      claim: 'Afirmação mista [@obraA; @naoexiste2026].',
      fileName: 'tese.md',
    });
    assert.equal(searchCalls.length, 1);
    assert.equal(searchCalls[0].citationKey, 'obraA');
    assert.equal(mixed.checks[0].status, 'evidence_found');
    assert.equal(mixed.checks[1].status, 'unknown_key');
    const mixedMd = formatClaimVerificationMarkdown(mixed);
    assert.match(mixedMd, /Evidência A\./);
    assert.match(mixedMd, /Chave desconhecida/);
  });

  it('handles unavailable index and preserves citationKey during hybrid fallback', async () => {
    const callsUnavail = [];
    const clientUnavail = {
      async health() { return { models: { cross: true } }; },
      async listWorks() { return { works: [{ citation_key: 'obraA', title: 'Obra A', items_count: 1 }] }; },
      async search(params) {
        callsUnavail.push(params);
        return { mode: params.mode, index_ready: false, results: [] };
      },
    };

    const scopedUnavail = await verifyClaimWithClient(clientUnavail, {
      claim: 'Afirmação [@obraA].',
      fileName: 'tese.md',
    });
    assert.deepEqual(callsUnavail.map(c => [c.mode, c.citationKey]), [
      ['refined', 'obraA'],
      ['hybrid', 'obraA'],
    ]);
    assert.equal(scopedUnavail.checks[0].status, 'index_unavailable');
    assert.match(formatClaimVerificationMarkdown(scopedUnavail), /Índice indisponível/);
    assert.match(formatClaimVerificationMarkdown(scopedUnavail), /não\*\* indica apoio nem contradição explícita/);

    const unscopedUnavail = await verifyClaimWithClient(clientUnavail, {
      claim: 'Afirmação sem chave.',
      fileName: 'tese.md',
    });
    assert.equal(unscopedUnavail.unscoped.status, 'index_unavailable');
    assert.match(formatClaimVerificationMarkdown(unscopedUnavail), /não\*\* indica apoio nem contradição explícita/);

    const callsFallback = [];
    const clientFallback = {
      async health() { return { models: { cross: true } }; },
      async listWorks() { return { works: [{ citation_key: 'obraA', title: 'Obra A', items_count: 1 }] }; },
      async search(params) {
        callsFallback.push(params);
        if (params.mode === 'refined') {
          return { mode: 'refined', index_ready: false, results: [] };
        }
        return {
          mode: 'hybrid',
          index_ready: true,
          results: [{ title: 'Obra A', citation_key: 'obraA', page: 4, text: 'Fallback híbrido em A.' }],
        };
      },
    };
    const recovered = await verifyClaimWithClient(clientFallback, {
      claim: 'Afirmação [@obraA].',
      fileName: 'tese.md',
    });
    assert.deepEqual(callsFallback.map(c => [c.mode, c.citationKey]), [
      ['refined', 'obraA'],
      ['hybrid', 'obraA'],
    ]);
    assert.equal(recovered.checks[0].status, 'evidence_found');
    assert.equal(recovered.mode, 'hybrid');
  });

  it('distinguishes lack of support, insufficient evidence and work without linked PDF from contradiction', async () => {
    const searchCalls = [];
    const client = {
      async health() { return { models: { cross: true } }; },
      async listWorks() {
        return {
          works: [
            { citation_key: 'sempdf', title: 'Só BibTeX', items_count: 0 },
            { citation_key: 'fraco', title: 'Apoio Fraco', items_count: 1 },
            { citation_key: 'vazio', title: 'Sem Match', items_count: 1 },
          ],
        };
      },
      async search(params) {
        searchCalls.push(params);
        if (params.citationKey === 'fraco') {
          return {
            mode: 'refined',
            index_ready: true,
            insufficient_evidence: true,
            warning: 'Possível evidência insuficiente.',
            results: [{ title: 'Apoio Fraco', citation_key: 'fraco', page: 6, logit: -1.1, text: 'Tema vizinho.' }],
          };
        }
        return { mode: 'refined', index_ready: true, insufficient_evidence: false, results: [] };
      },
    };

    const report = await verifyClaimWithClient(client, {
      claim: 'Afirmação [@sempdf; @fraco; @vazio].',
      fileName: 'tese.md',
    });
    assert.deepEqual(searchCalls.map(c => c.citationKey), ['fraco', 'vazio']);
    assert.equal(report.checks[0].status, 'no_support');
    assert.equal(report.checks[0].noSupportReason, 'no_linked_documents');
    assert.equal(report.checks[1].status, 'insufficient_evidence');
    assert.equal(report.checks[2].status, 'no_support');
    assert.equal(report.checks[2].noSupportReason, 'no_matching_passages');

    const md = formatClaimVerificationMarkdown(report);
    assert.match(md, /não possui documento \(PDF\) vinculado/);
    assert.match(md, /Possível falta de apoio/);
    assert.match(md, /não\*\* equivale a contradição explícita/);
    assert.match(md, /não\*\* significa contradição explícita/);
  });

  it('expands to other works only when requested and marks suggestions as outside scope', async () => {
    const searchCalls = [];
    const client = {
      async health() { return { models: { cross: false } }; },
      async listWorks() {
        return {
          works: [
            { citation_key: 'obraA', title: 'Obra A', items_count: 1 },
            { citation_key: 'obraB', title: 'Obra B', items_count: 1 },
            { citation_key: 'obraC', title: 'Obra C', items_count: 1 },
          ],
        };
      },
      async search(params) {
        searchCalls.push(params);
        if (params.citationKey) {
          return {
            mode: 'paragraphs',
            index_ready: true,
            results: params.citationKey === 'obraA'
              ? [{ item_id: 'item-a', title: 'Obra A', citation_key: 'obraA', page: 1, text: 'Trecho citado A.' }]
              : [],
          };
        }
        return {
          mode: 'paragraphs',
          index_ready: true,
          results: [
            null,
            { item_id: 'item-a', title: 'Obra A', citation_key: 'obraA', page: 1, text: 'Trecho citado A.' },
            { item_id: 'item-a', title: 'Obra A (outra chave)', citation_key: 'aliasA', page: 2, text: 'Mesmo PDF de A.' },
            { item_id: 'item-c', title: 'Obra C', citation_key: 'obraC', page: 8, text: 'Sugestão externa C.' },
          ],
        };
      },
    };

    const initial = await verifyClaimWithClient(client, {
      claim: 'Afirmação [@obraA; @obraB].',
      fileName: 'tese.md',
      limit: 5,
    });
    assert.equal(searchCalls.filter(c => !c.citationKey).length, 0);

    const expanded = await expandClaimVerification(client, initial, { limit: 5 });
    const broadCalls = searchCalls.filter(c => !c.citationKey);
    assert.equal(broadCalls.length, 1);
    assert.equal(expanded.expanded.status, 'suggestions_found');
    assert.equal(expanded.expanded.excludedCitedCount, 3);
    assert.equal(expanded.expanded.results.length, 1);
    assert.equal(expanded.expanded.results[0].citation_key, 'obraC');
    assert.equal(expanded.expanded.results[0].outside_scope, true);

    const md = formatClaimVerificationMarkdown(expanded);
    assert.match(md, /Sugestões em outras obras \(fora do escopo citado\)/);
    assert.match(md, /Sugestão 1 \(fora do escopo\): Obra C/);
    assert.match(md, /\*\*Sugestão fora do escopo\*\*/);
    assert.match(md, /Sugestão externa C\./);

    // Ampliação sem resultados em outras obras
    const noOtherClient = {
      async search() {
        return {
          mode: 'paragraphs',
          index_ready: true,
          results: [{ title: 'Obra A', citation_key: 'obraA', page: 1, text: 'Apenas citada.' }],
        };
      },
    };
    const expEmpty = await expandClaimVerification(noOtherClient, initial, { limit: 5 });
    assert.equal(expEmpty.expanded.status, 'no_support');
    assert.match(formatClaimVerificationMarkdown(expEmpty), /Sem apoio encontrado em outras obras/);
    assert.match(formatClaimVerificationMarkdown(expEmpty), /não\*\* significa contradição explícita/);

    // Ampliação com índice indisponível
    const unavailClient = {
      async search() { return { mode: 'hybrid', index_ready: false, results: [] }; },
    };
    const expUnavail = await expandClaimVerification(unavailClient, initial, { limit: 5 });
    assert.equal(expUnavail.expanded.status, 'index_unavailable');
    assert.match(formatClaimVerificationMarkdown(expUnavail), /Índice indisponível/);
  });

  it('keeps extension.js and package.json claim verification scoping contracts intact', () => {
    const extSrc = fs.readFileSync(path.join(__dirname, 'extension.js'), 'utf8');
    const pkg = JSON.parse(fs.readFileSync(path.join(__dirname, 'package.json'), 'utf8'));

    assert.match(extSrc, /verifyClaimWithClient/);
    assert.match(extSrc, /expandClaimVerification/);
    assert.match(extSrc, /registerCodeLensProvider\(\{\s*scheme:\s*EVIDENCE_SCHEME\s*\}/);
    assert.doesNotMatch(extSrc, /let usedKey = citationKey \|\| ''/);
    assert.ok(pkg.contributes.commands.some(c => c.command === 'repertorio.expandClaimVerification'));
  });
});
