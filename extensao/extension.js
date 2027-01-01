'use strict';

const crypto = require('crypto');
const fs = require('fs');
const os = require('os');
const path = require('path');
const v = require('vscode');
const { ApiError, RepertorioClient } = require('./apiClient');
const {
  MODE_LABELS,
  buildNoteTemplate,
  expandClaimVerification,
  formatCitation,
  formatClaimVerificationMarkdown,
  formatEvidenceMarkdown,
  formatScore,
  isFreeWritingPath,
  slugifyTitle,
  verifyClaimWithClient,
} = require('./core');
const {
  buildCitationAnchor,
  buildPdfPageOpenTarget,
  docPathKey,
  findCitationAtOffset,
  formatCitationHoverParts,
  resolveDocumentCitations,
} = require('./citations');
const { extractSentenceAt, lintDocument } = require('./linter');
const { LocalEngine, resolvePaths } = require('./localServer');
const { isInsideOrEqual, loadState, syncFolder, validateWatchDir } = require('./sync');

const TOKEN_SECRET_KEY = 'repertorio.apiToken';
const EVIDENCE_SCHEME = 'repertorio-evidence';
const WORKS_TTL_MS = 60 * 1000;
const CITATIONS_TTL_MS = 30 * 1000;

let activeEngine = null;

function getConfig() {
  const cfg = v.workspace.getConfiguration('repertorio');
  return {
    mode: cfg.get('mode', 'local'),
    libraryDir: cfg.get('libraryDir', ''),
    modelsDir: cfg.get('modelsDir', ''),
    pythonPath: cfg.get('pythonPath', ''),
    apiUrl: cfg.get('apiUrl', 'http://127.0.0.1:8765'),
    defaultSearchMode: cfg.get('defaultSearchMode', 'hybrid'),
    searchLimit: cfg.get('searchLimit', 5),
    syncFolder: cfg.get('syncFolder', ''),
    syncEnabled: cfg.get('syncEnabled', false),
    lintOnType: cfg.get('lintOnType', true),
    lintOnSave: cfg.get('lintOnSave', true),
    autoIndexLibrary: cfg.get('autoIndexLibrary', true),
  };
}

function workspacePaths() {
  return (v.workspace.workspaceFolders || [])
    .filter(wf => wf.uri.scheme === 'file')
    .map(wf => wf.uri.fsPath);
}

function forbiddenRoots() {
  const out = [];
  for (const ws of workspacePaths()) {
    const candidate = path.join(ws, 'repertorio');
    if (fs.existsSync(candidate)) out.push(candidate);
  }
  return out;
}

function activate(ctx) {
  const ui = v.window;
  const sub = x => ctx.subscriptions.push(x);
  const cmd = (id, fn) => sub(v.commands.registerCommand(`repertorio.${id}`, fn));

  const output = ui.createOutputChannel('Repertório');
  sub(output);

  let suppressConfigRestart = false;
  const LAST_MODELS_KEY = 'repertorio.lastModelsDir';
  const LAST_DEPS_KEY = 'repertorio.lastDepsDir';
  const LAST_OCR_KEY = 'repertorio.lastOcrDir';

  const engine = new LocalEngine({
    getOptions: () => {
      const cfg = getConfig();
      return {
        extensionPath: ctx.extensionPath,
        workspaceFolders: workspacePaths(),
        libraryDir: cfg.libraryDir,
        modelsDir: cfg.modelsDir,
        pythonPath: cfg.pythonPath,
        globalStoragePath: ctx.globalStorageUri.fsPath,
        fallbackModelsDir: ctx.globalState.get(LAST_MODELS_KEY, ''),
        fallbackDepsDir: ctx.globalState.get(LAST_DEPS_KEY, ''),
        fallbackOcrDir: ctx.globalState.get(LAST_OCR_KEY, ''),
      };
    },
    onLog: line => {
      if (line) output.appendLine(line);
    },
  });
  activeEngine = engine;
  sub({ dispose: () => { engine.stop(); } });

  const client = new RepertorioClient({
    baseUrl: getConfig().apiUrl,
    getToken: async () => (getConfig().mode === 'remote' ? (await ctx.secrets.get(TOKEN_SECRET_KEY)) || '' : ''),
  });

  async function rememberRuntimePaths(info) {
    if (!info) return;
    if (info.modelsDir && fs.existsSync(path.join(info.modelsDir, 'e5', 'model.onnx'))) {
      await ctx.globalState.update(LAST_MODELS_KEY, info.modelsDir);
    }
    if (info.depsDir && fs.existsSync(info.depsDir)) {
      await ctx.globalState.update(LAST_DEPS_KEY, info.depsDir);
    }
    if (info.ocrDir && fs.existsSync(info.ocrDir)) {
      await ctx.globalState.update(LAST_OCR_KEY, info.ocrDir);
    }
  }

  async function ensureApiReady() {
    const cfg = getConfig();
    if (cfg.mode === 'local') {
      const info = await engine.ensureRunning();
      await rememberRuntimePaths(info);
      client.baseUrl = info.url;
      return { client, info, mode: 'local' };
    }
    client.baseUrl = String(cfg.apiUrl || 'http://127.0.0.1:8765').replace(/\/+$/, '');
    return { client, info: { url: client.baseUrl }, mode: 'remote' };
  }

  // Barra de status
  const statusBar = ui.createStatusBarItem(v.StatusBarAlignment.Right, 100);
  statusBar.command = 'repertorio.status';
  statusBar.text = '$(book) Repertório';
  statusBar.tooltip = 'Verificar status da biblioteca Repertório';
  statusBar.show();
  sub(statusBar);

  // Cache leve de obras para Hover
  let worksCache = { at: 0, byKey: new Map(), list: [] };
  async function loadWorks(force = false) {
    const now = Date.now();
    if (!force && worksCache.byKey.size && now - worksCache.at < WORKS_TTL_MS) {
      return worksCache;
    }
    const { client: c } = await ensureApiReady();
    const data = await c.listWorks();
    const list = data.works || [];
    const byKey = new Map(list.map(w => [w.citation_key, w]));
    worksCache = { at: now, byKey, list };
    return worksCache;
  }

  // Cache leve de vínculos de citações por documento
  const citationsCache = new Map();
  function invalidateCitationsCache(filePath = null) {
    if (!filePath) {
      citationsCache.clear();
      return;
    }
    citationsCache.delete(docPathKey(filePath));
  }

  async function loadDocumentCitations(filePath, force = false) {
    if (!filePath) return [];
    const cacheKey = docPathKey(filePath);
    const now = Date.now();
    const cached = citationsCache.get(cacheKey);
    if (!force && cached && now - cached.at < CITATIONS_TTL_MS) {
      return cached.list;
    }
    const { client: c } = await ensureApiReady();
    const data = await c.listCitationOccurrences({ docPath: filePath });
    const list = data.citations || [];
    citationsCache.set(cacheKey, { at: now, list });
    return list;
  }

  // Visualizador virtual somente leitura de evidências
  const evidenceStore = new Map();
  const claimReports = new Map();
  let lastClaimReportUri = null;
  let evidenceSeq = 0;
  const evidenceEmitter = new v.EventEmitter();
  const claimCodeLensEmitter = new v.EventEmitter();
  sub(evidenceEmitter);
  sub(claimCodeLensEmitter);
  sub(v.workspace.registerTextDocumentContentProvider(EVIDENCE_SCHEME, {
    onDidChange: evidenceEmitter.event,
    provideTextDocumentContent: uri => evidenceStore.get(uri.toString()) || '',
  }));
  sub(v.languages.registerCodeLensProvider({ scheme: EVIDENCE_SCHEME }, {
    onDidChangeCodeLenses: claimCodeLensEmitter.event,
    provideCodeLenses(doc) {
      const entry = claimReports.get(doc.uri.toString());
      if (
        !entry
        || !entry.report
        || !entry.report.citedKeys.length
        || entry.report.expanded
        || entry.report.checks.every(ch => ch.status === 'index_unavailable')
      ) {
        return [];
      }
      const range = new v.Range(0, 0, 0, 0);
      return [
        new v.CodeLens(range, {
          title: 'Ampliar busca para outras obras do acervo (sugestões fora do escopo)',
          command: 'repertorio.expandClaimVerification',
          arguments: [{ uri: doc.uri.toString() }],
        }),
      ];
    },
  }));

  async function openEvidencePreview(hit, query, mode) {
    evidenceSeq += 1;
    const label = hit.citation_key ? `${hit.citation_key}-p${hit.page ?? 'n'}` : `trecho-${evidenceSeq}`;
    const uri = v.Uri.parse(`${EVIDENCE_SCHEME}:/${encodeURIComponent(label)}-${evidenceSeq}.md`);
    evidenceStore.set(uri.toString(), formatEvidenceMarkdown(hit, query, mode));
    const doc = await v.workspace.openTextDocument(uri);
    await ui.showTextDocument(doc, { viewColumn: v.ViewColumn.Beside, preview: true, preserveFocus: false });
  }

  async function updateStatusBar({ silent = true } = {}) {
    const run = async () => {
      const { client: c, info, mode } = await ensureApiReady();
      const h = await c.health();
      return { h, info, mode };
    };
    try {
      const { h, info, mode } = silent
        ? await run()
        : await ui.withProgress(
            { location: v.ProgressLocation.Notification, title: 'Verificando biblioteca Repertório…' },
            run,
          );
      if (typeof h.items === 'number') {
        const models = h.models || {};
        const modelInfo = [
          models.e5 ? 'E5' : 'sem E5',
          models.cross ? 'Cross-Encoder' : 'sem Cross-Encoder',
        ].join(', ');
        const tag = mode === 'local' ? 'local' : 'remoto';
        const archivedCount = h.archived_items || 0;
        const archivedSuffix = archivedCount > 0 ? ` · ${archivedCount} arquivado(s)` : '';
        statusBar.text = `$(book) Repertório (${h.items})`;
        statusBar.tooltip = `Modo ${tag} · ${h.items} itens · ${h.works} obras${archivedSuffix} · ${h.pending_extractions || 0} pendentes · ${h.failed_extractions || 0} erros · ${modelInfo}`;
        if (!silent) {
          const where = info.dataDir ? ` em ${info.dataDir}` : ` (${info.url})`;
          ui.showInformationMessage(
            `Repertório (${tag}${where}): ${h.items} itens, ${h.works} obras${archivedSuffix}, ${h.pending_extractions || 0} pendentes, ${h.failed_extractions || 0} erros. Modelos: ${modelInfo}.`,
          );
        }
      } else {
        statusBar.text = '$(book) Repertório (auth)';
        statusBar.tooltip = 'API remota acessível, mas requer credencial configurada.';
        if (!silent) {
          ui.showWarningMessage('API remota ativa em modo autenticado. Use "Repertório: Configurar credencial da API".');
        }
      }
      return true;
    } catch (err) {
      if (err && err.cancelled) return false;
      statusBar.text = '$(book) Repertório (erro)';
      statusBar.tooltip = String(err && err.message || err);
      if (!silent) {
        const choice = await ui.showWarningMessage(
          `Biblioteca indisponível: ${err && err.message || err}`,
          'Abrir logs',
        );
        if (choice === 'Abrir logs') output.show(true);
      }
      return false;
    }
  }

  // Hover em citações @chave, [@chave] e \cite{chave} com trecho vinculado
  const selector = ['**/*.typ', '**/*.tex', '**/*.md'].map(pattern => ({ scheme: 'file', pattern }));
  const HOVER_ENABLED_COMMANDS = [
    'repertorio.openCitationPdf',
    'repertorio.previewCitationOccurrence',
    'repertorio.rebindCitation',
  ];
  const makeCommandUri = (command, args) => {
    const encoded = encodeURIComponent(JSON.stringify([args]))
      .replace(/\(/g, '%28')
      .replace(/\)/g, '%29');
    return `command:${command}?${encoded}`;
  };

  async function resolveStoredOccurrence(args) {
    if (!args) return null;
    if (args.docPath && args.occurrenceId) {
      const list = await loadDocumentCitations(args.docPath, false).catch(() => []);
      const found = list.find(r => r.id === args.occurrenceId);
      if (found) return found;
    }
    if (args.id && args.citation_key && args.excerpt) return args;
    return null;
  }

  sub(v.languages.registerHoverProvider(selector, {
    async provideHover(doc, pos) {
      const text = doc.getText();
      const occ = findCitationAtOffset(text, doc.fileName, doc.offsetAt(pos));
      if (!occ) return undefined;
      const hoverRange = new v.Range(doc.positionAt(occ.hoverStart), doc.positionAt(occ.hoverEnd));
      try {
        const [cache, storedList] = await Promise.all([
          loadWorks().catch(() => ({ byKey: new Map() })),
          loadDocumentCitations(doc.fileName).catch(() => []),
        ]);
        const work = cache.byKey.get(occ.key) || null;
        const resolved = resolveDocumentCitations(text, doc.fileName, storedList);
        const match = resolved.byKeyOffset.get(`${occ.key}:${occ.offset}`) || null;
        if (!work && !(match && match.record)) return undefined;

        const commandUris = {};
        if (match && match.record) {
          const minimalRef = { docPath: doc.fileName, occurrenceId: match.record.id };
          commandUris.openPdf = makeCommandUri('repertorio.openCitationPdf', minimalRef);
          commandUris.preview = makeCommandUri('repertorio.previewCitationOccurrence', minimalRef);
        }
        commandUris.rebind = makeCommandUri('repertorio.rebindCitation', {
          docPath: doc.fileName,
          offset: occ.offset,
          citationKey: occ.key,
          occurrenceId: match && match.record ? match.record.id : null,
        });

        const parts = formatCitationHoverParts({ work, match, commandUris });
        const contentMd = new v.MarkdownString(parts.contentMarkdown);
        contentMd.isTrusted = false;
        const contents = [contentMd];
        if (parts.actionsMarkdown) {
          const actionsMd = new v.MarkdownString(parts.actionsMarkdown);
          actionsMd.isTrusted = { enabledCommands: HOVER_ENABLED_COMMANDS };
          contents.push(actionsMd);
        }
        return new v.Hover(contents, hoverRange);
      } catch {
        return undefined;
      }
    },
  }));

  async function showStatusQuickPick() {
    let state;
    try {
      state = await ui.withProgress(
        { location: v.ProgressLocation.Notification, title: 'Verificando biblioteca Repertório…' },
        async () => {
          const { client: c, info, mode } = await ensureApiReady();
          const h = await c.health();
          return { ok: true, h, info, mode };
        },
      );
    } catch (err) {
      if (err && err.cancelled) return;
      state = { ok: false, error: String(err && err.message || err) };
    }

    const items = [];
    let placeholder = 'Status e ações rápidas da biblioteca';
    if (state.ok && typeof state.h.items === 'number') {
      const h = state.h;
      const models = h.models || {};
      const modelInfo = [
        models.e5 ? 'E5' : 'sem E5',
        models.cross ? 'Cross-Encoder' : 'sem Cross-Encoder',
      ].join(', ');
      const tag = state.mode === 'local' ? 'Local' : 'Remoto';
      const where = state.info.dataDir || state.info.url;
      const archivedCount = h.archived_items || 0;
      const archivedSuffix = archivedCount > 0 ? ` · ${archivedCount} arquivado(s)` : '';
      statusBar.text = `$(book) Repertório (${h.items})`;
      statusBar.tooltip = `Modo ${tag} · ${h.items} itens · ${h.works} obras${archivedSuffix} · ${h.pending_extractions || 0} pendentes · ${h.failed_extractions || 0} erros · ${modelInfo}`;
      placeholder = `${tag}: ${h.items} itens · ${h.works} obras${archivedSuffix} · ${h.pending_extractions || 0} pendentes · ${h.failed_extractions || 0} erros`;
      items.push({
        label: `$(check) Conectado (${tag})`,
        description: `${h.items} itens · ${h.works} obras`,
        detail: `Pasta/URL: ${where}  |  Porta: ${state.info.port || 'remota'}  |  Modelos: ${modelInfo}`,
        action: null,
      });
      items.push({ label: '$(new-file) Nova nota na biblioteca', action: 'repertorio.newNote' });
      items.push({ label: '$(search) Buscar evidências e notas na biblioteca', action: 'repertorio.search' });
      items.push({ label: '$(tag) Buscar por tag na biblioteca', action: 'repertorio.searchByTag' });
      items.push({ label: '$(add) Importar PDF, nota ou BibTeX', action: 'repertorio.importFiles' });
      if (archivedCount > 0) {
        items.push({
          label: '$(history) Restaurar item arquivado',
          description: `${archivedCount}`,
          action: 'repertorio.restoreArchived',
        });
      }
      items.push({ label: '$(folder-opened) Escolher outra pasta da biblioteca', action: 'repertorio.chooseLibrary' });
      if (getConfig().libraryDir) {
        items.push({
          label: '$(home) Voltar para o acervo padrão do workspace',
          description: 'limpa repertorio.libraryDir',
          action: 'resetLibrary',
        });
      }
      items.push({ label: '$(globe) Abrir interface web da biblioteca', action: 'repertorio.openWeb' });
      items.push({ label: '$(refresh) Reiniciar motor local', action: 'repertorio.restartEngine' });
      items.push({ label: '$(output) Abrir logs do motor', action: 'logs' });
    } else if (state.ok) {
      statusBar.text = '$(book) Repertório (auth)';
      placeholder = 'API remota ativa — autenticação necessária';
      items.push({
        label: '$(lock) Credencial necessária',
        detail: 'A API remota respondeu, mas exige token Bearer configurado.',
        action: 'repertorio.setToken',
      });
      items.push({ label: '$(output) Abrir logs do motor', action: 'logs' });
    } else {
      statusBar.text = '$(book) Repertório (erro)';
      placeholder = 'Biblioteca indisponível';
      items.push({
        label: '$(error) Falha ao conectar à biblioteca',
        detail: state.error,
        action: 'logs',
      });
      items.push({ label: '$(refresh) Tentar novamente (reiniciar motor)', action: 'repertorio.restartEngine' });
      items.push({ label: '$(output) Abrir logs do motor', action: 'logs' });
    }

    const picked = await ui.showQuickPick(items, {
      title: 'Repertório · Status da biblioteca',
      placeHolder: placeholder,
      ignoreFocusOut: false,
    });
    if (!picked || !picked.action) return;
    if (picked.action === 'logs') {
      output.show(true);
    } else if (picked.action === 'resetLibrary') {
      suppressConfigRestart = true;
      try {
        await v.workspace.getConfiguration('repertorio').update('libraryDir', '', v.ConfigurationTarget.Global);
      } finally {
        suppressConfigRestart = false;
      }
      worksCache = { at: 0, byKey: new Map(), list: [] };
      invalidateCitationsCache();
      await engine.stop();
      await showStatusQuickPick();
    } else {
      await v.commands.executeCommand(picked.action);
    }
  }

  // Comandos
  cmd('status', () => showStatusQuickPick());

  cmd('restartEngine', async () => {
    worksCache = { at: 0, byKey: new Map(), list: [] };
    invalidateCitationsCache();
    if (getConfig().mode === 'local') {
      await ui.withProgress(
        { location: v.ProgressLocation.Notification, title: 'Reiniciando motor local Repertório…' },
        async () => {
          const info = await engine.restart();
          await rememberRuntimePaths(info);
        },
      );
      await showStatusQuickPick();
    } else {
      ui.showInformationMessage('Modo remoto ativo; não há motor local em execução.');
    }
  });

  cmd('chooseLibrary', async () => {
    const picked = await ui.showOpenDialog({
      canSelectFiles: false,
      canSelectFolders: true,
      canSelectMany: false,
      openLabel: 'Usar como pasta da biblioteca',
    });
    if (!picked || !picked.length) return;
    const chosen = picked[0].fsPath;
    const cfg = v.workspace.getConfiguration('repertorio');

    suppressConfigRestart = true;
    try {
      await cfg.update('mode', 'local', v.ConfigurationTarget.Global);
      await cfg.update('libraryDir', chosen, v.ConfigurationTarget.Global);
    } finally {
      suppressConfigRestart = false;
    }

    // Se não houver library.db na raiz, mantém o banco dentro de .repertorio/ com .gitignore
    const hasRootDb = fs.existsSync(path.join(chosen, 'library.db'));
    if (!hasRootDb) {
      const dotRep = path.join(chosen, '.repertorio');
      fs.mkdirSync(dotRep, { recursive: true });
      const gi = path.join(dotRep, '.gitignore');
      if (!fs.existsSync(gi)) fs.writeFileSync(gi, '*\n', 'utf8');
    }

    worksCache = { at: 0, byKey: new Map(), list: [] };
    invalidateCitationsCache();
    await engine.stop();
    await showStatusQuickPick();
  });

  cmd('importFiles', async () => {
    const picked = await ui.showOpenDialog({
      canSelectFiles: true,
      canSelectFolders: false,
      canSelectMany: true,
      filters: { 'Documentos suportados': ['md', 'pdf', 'bib'] },
      openLabel: 'Importar para a biblioteca',
    });
    if (!picked || !picked.length) return;

    try {
      const { client: c } = await ensureApiReady();
      const foldersResp = await c.listFolders();
      let folder = (foldersResp.folders || []).find(f => f.label === 'importacoes');
      if (!folder) {
        folder = await c.registerFolder(os.hostname() || 'vscode-local', 'importacoes');
      }
      let okCount = 0;
      const errors = [];
      for (const uri of picked) {
        const full = uri.fsPath;
        const name = path.basename(full);
        const ext = path.extname(name).toLowerCase();
        const subdir = ext === '.pdf' ? 'artigos' : ext === '.bib' ? 'referencias' : 'notas';
        const data = fs.readFileSync(full);
        const sha = crypto.createHash('sha256').update(data).digest('hex');
        try {
          await c.importFile({
            folderId: folder.folder_id,
            relativePath: `${subdir}/${name}`,
            bytes: data,
            sha256: sha,
            baseVersion: 0,
          });
          okCount += 1;
        } catch (err) {
          errors.push(`${name}: ${err && err.message || err}`);
        }
      }
      worksCache = { at: 0, byKey: new Map(), list: [] };
      invalidateCitationsCache();
      await updateStatusBar({ silent: true });
      await refreshAllOpenCitationDiagnostics({ force: true });
      if (errors.length) {
        await ui.showWarningMessage(
          `Importados ${okCount}/${picked.length}. Erros: ${errors.join(' | ')}`,
          { modal: true },
        );
      } else {
        await ui.showInformationMessage(
          `${okCount} arquivo(s) importado(s). PDFs serão indexados em segundo plano.`,
          { modal: true },
        );
      }
    } catch (err) {
      ui.showErrorMessage(`Falha ao importar: ${err && err.message || err}`);
    }
  });

  cmd('setToken', async () => {
    const token = await ui.showInputBox({
      title: 'Credencial da API Repertório',
      prompt: 'Informe o token Bearer emitido para este dispositivo (guardado no SecretStorage do VS Code).',
      password: true,
      ignoreFocusOut: true,
    });
    if (!token || !token.trim()) return;
    await ctx.secrets.store(TOKEN_SECRET_KEY, token.trim());
    worksCache = { at: 0, byKey: new Map(), list: [] };
    invalidateCitationsCache();
    await updateStatusBar({ silent: false });
  });

  cmd('clearToken', async () => {
    await ctx.secrets.delete(TOKEN_SECRET_KEY);
    worksCache = { at: 0, byKey: new Map(), list: [] };
    invalidateCitationsCache();
    ui.showInformationMessage('Credencial da API removida do SecretStorage.');
    await updateStatusBar({ silent: true });
  });

  cmd('searchMode', async () => {
    const current = getConfig().defaultSearchMode;
    const picked = await ui.showQuickPick(
      Object.entries(MODE_LABELS).map(([id, label]) => ({
        label,
        description: id === current ? '(atual)' : '',
        id,
      })),
      { placeHolder: 'Escolha o modo de busca padrão da biblioteca' },
    );
    if (!picked) return;
    await v.workspace.getConfiguration('repertorio').update(
      'defaultSearchMode', picked.id, v.ConfigurationTarget.Global,
    );
    ui.showInformationMessage(`Modo de busca padrão alterado para: ${picked.label}.`);
  });

  cmd('openWeb', async () => {
    try {
      const { info } = await ensureApiReady();
      await v.env.openExternal(v.Uri.parse(info.url));
    } catch (err) {
      ui.showErrorMessage(`Não foi possível abrir a interface web: ${err && err.message || err}`);
    }
  });

  function currentLibraryPaths() {
    const cfg = getConfig();
    return resolvePaths({
      extensionPath: ctx.extensionPath,
      workspaceFolders: workspacePaths(),
      libraryDir: cfg.libraryDir,
      modelsDir: cfg.modelsDir,
      pythonPath: cfg.pythonPath,
      globalStoragePath: ctx.globalStorageUri.fsPath,
      fallbackModelsDir: ctx.globalState.get(LAST_MODELS_KEY, ''),
      fallbackDepsDir: ctx.globalState.get(LAST_DEPS_KEY, ''),
      fallbackOcrDir: ctx.globalState.get(LAST_OCR_KEY, ''),
    });
  }

  let libWatcher = null;
  let libSyncTimer = null;
  let libSyncRunning = false;

  function stopLibraryWatcher() {
    if (libSyncTimer) {
      clearTimeout(libSyncTimer);
      libSyncTimer = null;
    }
    if (libWatcher) {
      libWatcher.dispose();
      libWatcher = null;
    }
  }

  async function runLibraryAutoSync({ silent = true } = {}) {
    const cfg = getConfig();
    if (cfg.mode !== 'local' || !cfg.autoIndexLibrary || libSyncRunning) return;
    const p = currentLibraryPaths();
    if (!p.libraryRoot || !fs.existsSync(p.libraryRoot)) return;
    libSyncRunning = true;
    try {
      const { client: c } = await ensureApiReady();
      const autoStateFile = path.join(p.dataDir, 'auto-sync-state.json');
      const { report, status, reconciliation } = await syncFolder(p.libraryRoot, c, autoStateFile, {
        deviceName: 'local',
        label: 'biblioteca-local',
        requireStability: false,
        includeDirs: ['notas', 'artigos', 'referencias'],
        forbiddenAncestors: forbiddenRoots(),
      });
      if (status === 'pasta_indisponivel' || (reconciliation && reconciliation.mass_archive_blocked)) {
        const reason = (reconciliation && reconciliation.block_reason) || 'indisponivel';
        output.appendLine(`[auto-sync] arquivamento bloqueado (${reason}).`);
        if (!silent) {
          ui.showWarningMessage(`Auto-sync: arquivamento em massa bloqueado (${reason}).`);
        }
      }
      if (reconciliation && reconciliation.ambiguous && reconciliation.ambiguous.length) {
        output.appendLine(`[auto-sync] ${reconciliation.ambiguous.length} cópia(s) ambígua(s) não unida(s).`);
      }
      const values = Object.values(report);
      const sent = values.filter(r => r.status === 'enviado').length;
      const moved = values.filter(r => r.status === 'movido').length;
      const restored = values.filter(r => r.status === 'restaurado').length;
      const archived = values.filter(r => r.status === 'arquivado').length;
      if (sent + moved + restored + archived > 0) {
        worksCache = { at: 0, byKey: new Map(), list: [] };
        invalidateCitationsCache();
        await updateStatusBar({ silent: true });
        await refreshAllOpenCitationDiagnostics({ force: true });
        if (!silent) {
          ui.showInformationMessage(
            `Biblioteca: ${sent} enviado(s), ${moved} movido(s), ${restored} restaurado(s), ${archived} arquivado(s).`,
          );
        }
      }
    } catch (err) {
      output.appendLine(`[auto-sync] ${err && err.message || err}`);
    } finally {
      libSyncRunning = false;
    }
  }

  function startLibraryWatcher() {
    stopLibraryWatcher();
    const cfg = getConfig();
    if (cfg.mode !== 'local' || !cfg.autoIndexLibrary) return;
    const p = currentLibraryPaths();
    if (!p.libraryRoot || !fs.existsSync(p.libraryRoot)) return;
    libWatcher = v.workspace.createFileSystemWatcher(
      new v.RelativePattern(v.Uri.file(p.libraryRoot), '{notas,artigos,referencias}/**/*.{md,pdf,bib}'),
    );
    const schedule = () => {
      if (libSyncTimer) clearTimeout(libSyncTimer);
      libSyncTimer = setTimeout(() => { runLibraryAutoSync({ silent: true }); }, 1200);
    };
    libWatcher.onDidCreate(schedule);
    libWatcher.onDidChange(schedule);
    libWatcher.onDidDelete(schedule);
    sub(libWatcher);
    runLibraryAutoSync({ silent: true });
  }

  async function runUnifiedSearch({ tag = undefined, scope = 'all' } = {}) {
    const editor = ui.activeTextEditor;
    const prefill = editor && !editor.selection.isEmpty
      ? editor.document.getText(editor.selection).trim()
      : '';
    const cfg = getConfig();
    const tagSuffix = tag ? ` · #${tag}` : '';
    const query = await ui.showInputBox({
      title: `Repertório · Buscar evidências e notas (${MODE_LABELS[cfg.defaultSearchMode] || cfg.defaultSearchMode}${tagSuffix})`,
      value: prefill,
      prompt: 'Digite uma pergunta em português ou palavras-chave para buscar em notas e artigos.',
      placeHolder: 'Ex.: Como funciona o balanceamento de carga?',
    });
    if (!query || !query.trim()) return;

    let res;
    try {
      res = await ui.withProgress(
        { location: v.ProgressLocation.Notification, title: 'Consultando biblioteca Repertório…' },
        async () => {
          const { client: c } = await ensureApiReady();
          return c.search({
            query: query.trim(),
            mode: cfg.defaultSearchMode,
            scope,
            tag,
            limit: cfg.searchLimit,
          });
        },
      );
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) {
        ui.showWarningMessage('Credencial necessária. Execute "Repertório: Configurar credencial da API".');
      } else {
        ui.showErrorMessage(`Falha na busca: ${err && err.message || err}`);
      }
      return;
    }

    if (!res.index_ready) {
      ui.showWarningMessage('O índice ainda não está pronto para este modo.');
      return;
    }
    if (!res.results || !res.results.length) {
      await ui.showQuickPick(
        [{ label: '$(info) Nenhum trecho encontrado para essa consulta.', detail: query.trim() }],
        { title: 'Repertório · Busca' },
      );
      return;
    }
    if (res.warning) {
      ui.showWarningMessage(res.warning);
    }

    const picked = await ui.showQuickPick(
      res.results.map(hit => {
        const isNote = hit.kind === 'note';
        const icon = isNote ? '$(note)' : '$(file-pdf)';
        const meta = [isNote ? 'Nota pessoal' : 'Evidência'];
        if (hit.citation_key) meta.push(`@${hit.citation_key}`);
        if (!isNote && hit.page != null) meta.push(`p. ${hit.page}`);
        if (!isNote) meta.push(hit.ocr ? 'OCR' : (hit.extraction_mode || 'texto'));
        if (hit.tags && hit.tags.length) meta.push(hit.tags.map(t => `#${t}`).join(' '));
        const score = formatScore(hit);
        if (score) meta.push(score);
        return {
          label: `${icon} ${hit.title || 'Sem título'}`,
          description: meta.join(' · '),
          detail: String(hit.text || '').replace(/\s+/g, ' ').slice(0, 220),
          hit,
        };
      }),
      {
        title: `Repertório · ${res.results.length} resultado(s)${tagSuffix}`,
        matchOnDescription: true,
        matchOnDetail: true,
        placeHolder: res.warning || 'Selecione um resultado para abrir, inspecionar ou citar.',
      },
    );
    if (!picked) return;

    const libPaths = currentLibraryPaths();
    const isNote = picked.hit.kind === 'note';
    const noteFullPath = isNote && libPaths.libraryRoot && picked.hit.relative_path
      ? path.join(libPaths.libraryRoot, ...picked.hit.relative_path.split('/'))
      : '';
    const actions = [];
    if (noteFullPath && fs.existsSync(noteFullPath)) {
      actions.push('Abrir nota para editar');
    }
    actions.push('Ver trecho completo');
    if (editor && picked.hit.citation_key) actions.push('Inserir citação');
    if (picked.hit.citation_key) actions.push('Copiar @chave');
    const action = await ui.showQuickPick(actions, {
      placeHolder: `${picked.hit.title}${picked.hit.page != null ? ` · p. ${picked.hit.page}` : ''}`,
    });
    if (!action) return;

    if (action === 'Abrir nota para editar' && noteFullPath) {
      const doc = await v.workspace.openTextDocument(v.Uri.file(noteFullPath));
      await ui.showTextDocument(doc);
    } else if (action === 'Ver trecho completo') {
      await openEvidencePreview(picked.hit, query.trim(), res.mode || cfg.defaultSearchMode);
    } else if (action === 'Copiar @chave') {
      await v.env.clipboard.writeText(`@${picked.hit.citation_key}`);
      ui.showInformationMessage(`Copiado: @${picked.hit.citation_key}`);
    } else if (action === 'Inserir citação' && editor) {
      const cite = formatCitation(picked.hit.citation_key, editor.document.fileName);
      const pos = editor.selection.end;
      const before = editor.document.lineAt(pos.line).text.slice(0, pos.character);
      const needsSpace = Boolean(before && !/\s$/.test(before));
      const insertedOffset = editor.document.offsetAt(pos) + (needsSpace ? 1 : 0);
      const edited = await editor.edit(b => b.insert(pos, (needsSpace ? ' ' : '') + cite));
      if (edited) {
        try {
          const { client: c } = await ensureApiReady();
          const anchor = buildCitationAnchor(
            editor.document.getText(),
            editor.document.fileName,
            insertedOffset,
            picked.hit.citation_key,
          );
          await c.createCitationOccurrence({
            docPath: editor.document.fileName,
            citationKey: picked.hit.citation_key,
            hit: picked.hit,
            anchor,
          });
          invalidateCitationsCache(editor.document.fileName);
          await refreshCitationDiagnostics(editor.document, { force: true });
        } catch (err) {
          output.appendLine(`[citations] falha ao vincular trecho: ${err && err.message || err}`);
          ui.showWarningMessage(`Citação inserida, mas não foi possível persistir o vínculo com o trecho: ${err && err.message || err}`);
        }
      }
    }
  }

  cmd('search', () => runUnifiedSearch());

  cmd('searchByTag', async () => {
    try {
      const { client: c } = await ensureApiReady();
      const data = await c.listTags();
      const tags = data.tags || [];
      if (!tags.length) {
        await ui.showQuickPick(
          [{ label: '$(info) Nenhuma tag cadastrada ainda.', detail: 'Adicione tags no frontmatter YAML das suas notas (ex.: tags: [blog, estudos]).' }],
          { title: 'Repertório · Tags' },
        );
        return;
      }
      const picked = await ui.showQuickPick(
        tags.map(t => ({
          label: `$(tag) #${t.name}`,
          description: `${t.count} item(ns)`,
          name: t.name,
        })),
        { title: 'Repertório · Filtrar por tag', placeHolder: 'Escolha uma tag para buscar' },
      );
      if (!picked) return;
      await runUnifiedSearch({ tag: picked.name, scope: 'all' });
    } catch (err) {
      ui.showErrorMessage(`Falha ao listar tags: ${err && err.message || err}`);
    }
  });

  cmd('newNote', async () => {
    const p = currentLibraryPaths();
    if (!p.libraryRoot) {
      ui.showWarningMessage('Escolha primeiro uma pasta para sua biblioteca com "Repertório: Escolher pasta da biblioteca".');
      return;
    }
    const title = await ui.showInputBox({
      title: 'Repertório · Nova nota na biblioteca',
      prompt: 'Título da nota (a data de hoje será inserida automaticamente).',
      placeHolder: 'Ex.: Ideia para post sobre latência de cauda',
    });
    if (!title || !title.trim()) return;

    const notasRoot = path.join(p.libraryRoot, 'notas');
    fs.mkdirSync(notasRoot, { recursive: true });
    const subdirs = fs.readdirSync(notasRoot, { withFileTypes: true })
      .filter(d => d.isDirectory() && !d.name.startsWith('.'))
      .map(d => d.name)
      .sort((a, b) => a.localeCompare(b));

    const folderItems = [
      ...subdirs.map(name => ({ label: `$(folder) notas/${name}`, subdir: name })),
      { label: '$(folder) notas (raiz)', subdir: '' },
      { label: '$(new-folder) Criar nova subpasta…', subdir: '__new__' },
    ];
    const pickedFolder = await ui.showQuickPick(folderItems, {
      title: 'Repertório · Onde salvar a nota?',
      placeHolder: 'Escolha uma pasta dentro da biblioteca',
    });
    if (!pickedFolder) return;

    let subdir = pickedFolder.subdir;
    if (subdir === '__new__') {
      const created = await ui.showInputBox({
        title: 'Repertório · Nova subpasta em notas/',
        prompt: 'Nome da nova subpasta (ex.: livros, trabalho, projetos).',
        placeHolder: 'livros',
      });
      if (!created || !created.trim()) return;
      subdir = slugifyTitle(created.trim());
    }

    const rawTags = await ui.showInputBox({
      title: 'Repertório · Tags da nota (opcional)',
      prompt: 'Separe por vírgula (ex.: blog, sistemas-distribuidos). Deixe vazio se preferir.',
      value: subdir || '',
      placeHolder: 'blog, mestrado',
    });
    if (rawTags === undefined) return;
    const tags = rawTags.split(',').map(t => t.trim()).filter(Boolean);

    const targetDir = subdir ? path.join(notasRoot, subdir) : notasRoot;
    fs.mkdirSync(targetDir, { recursive: true });
    const baseSlug = slugifyTitle(title);
    let filePath = path.join(targetDir, `${baseSlug}.md`);
    let counter = 2;
    while (fs.existsSync(filePath)) {
      filePath = path.join(targetDir, `${baseSlug}-${counter}.md`);
      counter += 1;
    }

    fs.writeFileSync(filePath, buildNoteTemplate({ title: title.trim(), tags, date: new Date() }), 'utf8');
    const doc = await v.workspace.openTextDocument(v.Uri.file(filePath));
    const editor = await ui.showTextDocument(doc);
    const lastLine = Math.max(0, doc.lineCount - 1);
    const endPos = new v.Position(lastLine, doc.lineAt(lastLine).text.length);
    editor.selection = new v.Selection(endPos, endPos);
    editor.revealRange(new v.Range(endPos, endPos));
    runLibraryAutoSync({ silent: true });
  });

  // Sincronização explícita (apenas em workspace confiável)
  let syncWatcher = null;
  let syncTimer = null;
  let syncPrev = new Map();
  let syncRunning = false;
  const syncStateFile = path.join(ctx.globalStorageUri.fsPath, 'sync-state.json');

  function stopSyncWatcher() {
    if (syncTimer) {
      clearTimeout(syncTimer);
      syncTimer = null;
    }
    if (syncWatcher) {
      syncWatcher.dispose();
      syncWatcher = null;
    }
  }

  async function runSync({ requireStability = true, silent = false } = {}) {
    const cfg = getConfig();
    if (!cfg.syncFolder) {
      if (!silent) ui.showInformationMessage('Nenhuma pasta autorizada. Use "Repertório: Autorizar pasta e ativar sincronização".');
      return;
    }
    if (!v.workspace.isTrusted) {
      if (!silent) ui.showWarningMessage('A sincronização exige um workspace confiável.');
      return;
    }
    if (syncRunning) return;
    syncRunning = true;
    try {
      const { client: c } = await ensureApiReady();
      const { report, current, status, reconciliation } = await syncFolder(cfg.syncFolder, c, syncStateFile, {
        deviceName: os.hostname() || 'vscode-local',
        label: path.basename(cfg.syncFolder) || 'pasta-autorizada',
        requireStability,
        previous: syncPrev,
        forbiddenAncestors: forbiddenRoots(),
      });
      syncPrev = current;
      if (status === 'pasta_indisponivel') {
        const reason = (reconciliation && reconciliation.block_reason) || 'indisponivel';
        output.appendLine(`[sync] pasta indisponível (${reason}); nenhum item foi arquivado.`);
        if (!silent) {
          ui.showWarningMessage(`Pasta de sincronização indisponível (${reason}). Nenhum item foi arquivado.`);
        }
        return;
      }
      if (reconciliation && reconciliation.mass_archive_blocked) {
        const reason = reconciliation.block_reason || 'protecao';
        output.appendLine(`[sync] arquivamento em massa bloqueado (${reason}).`);
        if (!silent) {
          ui.showWarningMessage(`Arquivamento em massa bloqueado por segurança (${reason}).`);
        }
      }
      if (reconciliation && reconciliation.ambiguous && reconciliation.ambiguous.length) {
        output.appendLine(`[sync] ${reconciliation.ambiguous.length} cópia(s) ambígua(s) não unida(s).`);
      }
      const values = Object.values(report);
      const sent = values.filter(r => r.status === 'enviado').length;
      const moved = values.filter(r => r.status === 'movido').length;
      const restored = values.filter(r => r.status === 'restaurado').length;
      const archived = values.filter(r => r.status === 'arquivado').length;
      const conflicts = values.filter(r => r.status === 'conflito').length;
      const errors = values.filter(r => r.status === 'erro').length;
      const changed = sent + moved + restored + archived;
      if (!silent || changed || conflicts || errors) {
        ui.showInformationMessage(
          `Sincronização: ${sent} enviado(s), ${moved} movido(s), ${restored} restaurado(s), ${archived} arquivado(s), ${conflicts} conflito(s), ${errors} erro(s).`,
        );
      }
      if (changed) {
        worksCache = { at: 0, byKey: new Map(), list: [] };
        invalidateCitationsCache();
        await updateStatusBar({ silent: true });
        await refreshAllOpenCitationDiagnostics({ force: true });
      }
    } catch (err) {
      if (!silent) ui.showErrorMessage(`Sincronização falhou: ${err && err.message || err}`);
    } finally {
      syncRunning = false;
    }
  }

  function startSyncWatcher() {
    stopSyncWatcher();
    const cfg = getConfig();
    if (!cfg.syncEnabled || !cfg.syncFolder || !v.workspace.isTrusted) return;
    try {
      const safeDir = validateWatchDir(cfg.syncFolder, forbiddenRoots());
      syncWatcher = v.workspace.createFileSystemWatcher(new v.RelativePattern(v.Uri.file(safeDir), '**/*.{md,pdf,bib}'));
      const schedule = () => {
        if (syncTimer) clearTimeout(syncTimer);
        syncTimer = setTimeout(() => { runSync({ requireStability: false, silent: true }); }, 1500);
      };
      syncWatcher.onDidCreate(schedule);
      syncWatcher.onDidChange(schedule);
      syncWatcher.onDidDelete(schedule);
      sub(syncWatcher);
    } catch (err) {
      ui.showErrorMessage(`Pasta de sincronização recusada: ${err && err.message || err}`);
    }
  }

  cmd('enableSync', async () => {
    if (!v.workspace.isTrusted) {
      ui.showWarningMessage('Confie neste workspace antes de autorizar uma pasta para sincronização.');
      return;
    }
    const picked = await ui.showOpenDialog({
      canSelectFiles: false,
      canSelectFolders: true,
      canSelectMany: false,
      openLabel: 'Autorizar esta pasta para sincronização',
    });
    if (!picked || !picked.length) return;
    let safeDir;
    try {
      safeDir = validateWatchDir(picked[0].fsPath, forbiddenRoots());
    } catch (err) {
      ui.showErrorMessage(String(err && err.message || err));
      return;
    }
    const cfg = v.workspace.getConfiguration('repertorio');
    await cfg.update('syncFolder', safeDir, v.ConfigurationTarget.Global);
    await cfg.update('syncEnabled', true, v.ConfigurationTarget.Global);
    syncPrev = new Map();
    startSyncWatcher();
    ui.showInformationMessage(`Sincronização ativada exclusivamente para: ${safeDir}`);
    await runSync({ requireStability: false, silent: false });
  });

  cmd('disableSync', async () => {
    stopSyncWatcher();
    await v.workspace.getConfiguration('repertorio').update('syncEnabled', false, v.ConfigurationTarget.Global);
    ui.showInformationMessage('Sincronização pausada. Nenhum arquivo remoto foi alterado.');
  });

  cmd('syncNow', () => runSync({ requireStability: false, silent: false }));

  cmd('restoreArchived', async () => {
    try {
      const { client: c } = await ensureApiReady();
      const data = await c.listItems({ archived_only: true, limit: 200 });
      const archived = data.items || [];
      if (!archived.length) {
        await ui.showQuickPick(
          [{ label: '$(info) Nenhum item arquivado no acervo.' }],
          { title: 'Repertório · Itens arquivados' },
        );
        return;
      }
      const picked = await ui.showQuickPick(
        archived.map(item => ({
          label: `$(history) ${item.title || item.relative_path || item.item_id}`,
          description: `${item.kind} · v${item.current_version}`,
          detail: item.relative_path || item.item_id,
          item,
        })),
        {
          title: 'Repertório · Restaurar item arquivado',
          placeHolder: 'Escolha um item para restaurar na busca e no acervo',
          matchOnDescription: true,
          matchOnDetail: true,
        },
      );
      if (!picked) return;
      const restored = await c.restoreItem(picked.item.item_id);
      let wroteFile = false;
      const cfg = getConfig();
      if (cfg.mode === 'local' && restored.folder_id && restored.relative_path) {
        const libPaths = currentLibraryPaths();
        const candidates = [];
        if (libPaths.libraryRoot && libPaths.dataDir) {
          candidates.push({
            root: libPaths.libraryRoot,
            state: loadState(path.join(libPaths.dataDir, 'auto-sync-state.json')),
          });
        }
        if (cfg.syncFolder) {
          candidates.push({
            root: cfg.syncFolder,
            state: loadState(syncStateFile),
          });
        }
        const match = candidates.find(
          cand => cand.state && cand.state.folder_id === restored.folder_id && fs.existsSync(cand.root),
        );
        if (match) {
          const resolvedRoot = path.resolve(match.root);
          const dest = path.resolve(resolvedRoot, ...restored.relative_path.split('/'));
          if (isInsideOrEqual(resolvedRoot, dest) && !fs.existsSync(dest)) {
            const content = await c.getVersionContent(restored.item_id, restored.current_version);
            fs.mkdirSync(path.dirname(dest), { recursive: true });
            fs.writeFileSync(dest, content.bytes);
            wroteFile = true;
          }
        }
      }
      worksCache = { at: 0, byKey: new Map(), list: [] };
      invalidateCitationsCache();
      await updateStatusBar({ silent: true });
      await refreshAllOpenCitationDiagnostics({ force: true });
      const suffix = wroteFile ? ' Arquivo recriado na biblioteca local.' : '';
      ui.showInformationMessage(`Item restaurado: ${restored.title || restored.relative_path}.${suffix}`);
    } catch (err) {
      ui.showErrorMessage(`Falha ao restaurar item arquivado: ${err && err.message || err}`);
    }
  });

  // Diagnósticos de vínculos incertos de citações
  const citationDiag = v.languages.createDiagnosticCollection('repertorio-citations');
  sub(citationDiag);
  const citationDiagTimers = new Map();

  async function refreshCitationDiagnostics(doc, { force = false } = {}) {
    if (!isReviewableDoc(doc)) return [];
    let storedList;
    try {
      storedList = await loadDocumentCitations(doc.fileName, force);
    } catch {
      return [];
    }
    if (!storedList.length) {
      citationDiag.delete(doc.uri);
      return [];
    }
    const resolved = resolveDocumentCitations(doc.getText(), doc.fileName, storedList);
    const out = [];
    for (const item of resolved.occurrences) {
      if (!item.uncertain || !item.warning) continue;
      const range = new v.Range(doc.positionAt(item.occurrence.hoverStart), doc.positionAt(item.occurrence.hoverEnd));
      const d = new v.Diagnostic(range, item.warning, v.DiagnosticSeverity.Warning);
      d.source = 'Repertório';
      d.code = 'vinculo-citacao-incerto';
      out.push(d);
    }
    citationDiag.set(doc.uri, out);
    return out;
  }

  function scheduleCitationDiagnostics(doc) {
    if (!isReviewableDoc(doc)) return;
    const key = doc.uri.toString();
    const prev = citationDiagTimers.get(key);
    if (prev) clearTimeout(prev);
    citationDiagTimers.set(key, setTimeout(() => {
      citationDiagTimers.delete(key);
      refreshCitationDiagnostics(doc, { force: false });
    }, 900));
  }

  async function refreshAllOpenCitationDiagnostics({ force = true } = {}) {
    const docs = v.workspace.textDocuments || [];
    await Promise.all(docs.filter(isReviewableDoc).map(doc => refreshCitationDiagnostics(doc, { force })));
  }

  sub({
    dispose: () => {
      for (const timer of citationDiagTimers.values()) clearTimeout(timer);
      citationDiagTimers.clear();
    },
  });

  cmd('openCitationPdf', async args => {
    const record = await resolveStoredOccurrence(args);
    if (!record) {
      ui.showWarningMessage('Não foi possível localizar o vínculo desta citação.');
      return;
    }
    try {
      const libPaths = currentLibraryPaths();
      const rel = typeof record.source_relative_path === 'string' ? record.source_relative_path : '';
      let localFilePath = '';
      if (libPaths.libraryRoot && rel) {
        const resolvedRoot = path.resolve(libPaths.libraryRoot);
        const candidate = path.resolve(resolvedRoot, ...rel.split('/'));
        if (isInsideOrEqual(resolvedRoot, candidate)) {
          localFilePath = candidate;
        } else {
          output.appendLine(`[citations] caminho de origem recusado fora da biblioteca: ${rel}`);
        }
      }

      if (record.source_kind === 'note') {
        if (localFilePath && fs.existsSync(localFilePath)) {
          const doc = await v.workspace.openTextDocument(v.Uri.file(localFilePath));
          await ui.showTextDocument(doc);
          return;
        }
        await openEvidencePreview({
          kind: 'note',
          title: record.source_title || 'Nota vinculada',
          citation_key: record.citation_key,
          revision: record.source_revision,
          relative_path: rel,
          text: record.excerpt,
          context: record.context || null,
        }, '', 'notes');
        return;
      }

      const { client: c, info, mode } = await ensureApiReady();
      const pageNum = (typeof record.page === 'number' && Number.isInteger(record.page) && record.page >= 1)
        ? record.page
        : null;
      const revNum = (typeof record.source_revision === 'number' && Number.isInteger(record.source_revision) && record.source_revision >= 1)
        ? record.source_revision
        : null;
      let target = null;

      if (mode === 'local' && info && info.url && record.source_item_id && revNum != null) {
        target = buildPdfPageOpenTarget({
          mode: 'local',
          baseUrl: info.url,
          itemId: record.source_item_id,
          revision: revNum,
          page: pageNum,
          localFilePath,
        });
      }

      if (!target && record.source_item_id && revNum != null) {
        try {
          const content = await c.getVersionContent(record.source_item_id, revNum);
          const cacheDir = path.join(ctx.globalStorageUri.fsPath, 'pdf-cache');
          fs.mkdirSync(cacheDir, { recursive: true });
          const safeId = String(record.source_item_id).replace(/[^a-zA-Z0-9_-]/g, '_');
          const cachedPdf = path.join(cacheDir, `${safeId}-v${revNum}.pdf`);
          fs.writeFileSync(cachedPdf, content.bytes);
          target = buildPdfPageOpenTarget({
            mode: 'remote',
            localFilePath: cachedPdf,
            page: pageNum,
          });
        } catch (err) {
          output.appendLine(`[citations] falha ao baixar revisão do PDF: ${err && err.message || err}`);
        }
      }

      if (!target && localFilePath && fs.existsSync(localFilePath)) {
        target = buildPdfPageOpenTarget({
          mode: 'remote',
          localFilePath,
          page: pageNum,
        });
      }

      if (!target) {
        ui.showWarningMessage('Não foi possível localizar o PDF vinculado a esta citação.');
        return;
      }

      await v.env.openExternal(v.Uri.parse(target.url));
      const revText = revNum != null ? ` (v${revNum})` : '';
      const pageText = pageNum != null ? `, p. ${pageNum}` : '';
      ui.showInformationMessage(`Abrindo "${record.source_title || record.citation_key}"${revText}${pageText}.`);
    } catch (err) {
      ui.showErrorMessage(`Falha ao abrir PDF vinculado: ${err && err.message || err}`);
    }
  });

  cmd('previewCitationOccurrence', async args => {
    const record = await resolveStoredOccurrence(args);
    if (!record) {
      ui.showWarningMessage('Não foi possível localizar o vínculo desta citação.');
      return;
    }
    let warning = null;
    if (args && args.docPath) {
      try {
        const doc = await v.workspace.openTextDocument(v.Uri.file(args.docPath));
        const storedList = await loadDocumentCitations(doc.fileName, false);
        const resolved = resolveDocumentCitations(doc.getText(), doc.fileName, storedList);
        const match = resolved.occurrences.find(o => o.record && o.record.id === record.id);
        warning = match ? match.warning : null;
      } catch {
        warning = null;
      }
    }
    await openEvidencePreview({
      kind: record.source_kind || 'document',
      title: record.source_title || record.citation_key || 'Trecho vinculado',
      citation_key: record.citation_key,
      page: record.page,
      ocr: Boolean(record.ocr),
      extraction_mode: record.extraction_mode,
      revision: record.source_revision,
      relative_path: record.source_relative_path || '',
      text: record.excerpt || '',
      context: record.context || null,
      warning,
    }, '', 'hybrid');
  });

  cmd('rebindCitation', async args => {
    const editor = ui.activeTextEditor;
    const targetDocPath = (args && args.docPath) || (editor ? editor.document.fileName : '');
    if (!targetDocPath) {
      ui.showInformationMessage('Abra um arquivo .md, .typ ou .tex com uma citação para vincular.');
      return;
    }
    const doc = (editor && docPathKey(editor.document.fileName) === docPathKey(targetDocPath))
      ? editor.document
      : await v.workspace.openTextDocument(v.Uri.file(targetDocPath));
    const offset = (args && typeof args.offset === 'number')
      ? args.offset
      : (editor ? editor.document.offsetAt(editor.selection.active) : 0);
    const text = doc.getText();
    const occ = findCitationAtOffset(text, doc.fileName, offset);
    const citationKey = (args && args.citationKey) || (occ ? occ.key : '');
    if (!citationKey) {
      ui.showInformationMessage('Posicione o cursor sobre uma citação (@chave ou \\cite{chave}).');
      return;
    }

    try {
      const { client: c } = await ensureApiReady();
      const storedList = await loadDocumentCitations(doc.fileName, true);
      const resolved = resolveDocumentCitations(text, doc.fileName, storedList);
      const match = occ ? resolved.byKeyOffset.get(`${occ.key}:${occ.offset}`) : null;
      let existingRecord = match && match.record ? match.record : null;
      if (!existingRecord && args && args.occurrenceId) {
        existingRecord = storedList.find(r => r.id === args.occurrenceId) || null;
      }

      const actions = [];
      if (existingRecord && occ) {
        actions.push({ label: '$(check) Reconfirmar vínculo neste local', id: 'confirm' });
      }
      actions.push({ label: '$(search) Buscar e vincular outro trecho desta obra', id: 'search' });
      if (existingRecord) {
        actions.push({ label: '$(trash) Remover vínculo desta ocorrência', id: 'delete' });
      }

      const chosen = await ui.showQuickPick(actions, {
        title: `Repertório · Vínculo de @${citationKey}`,
        placeHolder: existingRecord
          ? `Atual: ${existingRecord.source_title || citationKey}${existingRecord.page != null ? ` · p. ${existingRecord.page}` : ''}`
          : 'Nenhum trecho vinculado a esta ocorrência',
      });
      if (!chosen) return;

      if (chosen.id === 'confirm' && existingRecord && occ) {
        const anchor = buildCitationAnchor(text, doc.fileName, occ.offset, citationKey);
        await c.updateCitationOccurrence(existingRecord.id, {
          anchor_prefix: anchor.prefix,
          anchor_suffix: anchor.suffix,
          anchor_sentence: anchor.sentence,
          anchor_offset: anchor.offset,
          anchor_occurrence: anchor.occurrence,
        });
        ui.showInformationMessage(`Vínculo de @${citationKey} reconfirmado neste local.`);
      } else if (chosen.id === 'delete' && existingRecord) {
        await c.deleteCitationOccurrence(existingRecord.id);
        ui.showInformationMessage(`Vínculo da ocorrência de @${citationKey} removido.`);
      } else if (chosen.id === 'search') {
        const cfg = getConfig();
        const query = await ui.showInputBox({
          title: `Repertório · Buscar trecho em @${citationKey}`,
          prompt: 'Digite palavras-chave para localizar a passagem correta nesta obra.',
          value: occ ? occ.sentence : '',
        });
        if (!query || !query.trim()) return;
        const res = await c.search({
          query: query.trim(),
          mode: cfg.defaultSearchMode,
          scope: 'all',
          citationKey,
          limit: cfg.searchLimit,
        });
        const hits = res.results || [];
        if (!hits.length) {
          ui.showWarningMessage(`Nenhum trecho encontrado para @${citationKey}.`);
          return;
        }
        const picked = await ui.showQuickPick(
          hits.map(hit => {
            const meta = [];
            if (hit.revision != null) meta.push(`v${hit.revision}`);
            if (hit.page != null) meta.push(`p. ${hit.page}`);
            meta.push(hit.ocr ? 'OCR' : (hit.extraction_mode || 'texto'));
            return {
              label: `${hit.kind === 'note' ? '$(note)' : '$(file-pdf)'} ${hit.title || citationKey}`,
              description: meta.join(' · '),
              detail: String(hit.text || '').replace(/\s+/g, ' ').slice(0, 220),
              hit,
            };
          }),
          {
            title: `Repertório · Escolher trecho para @${citationKey}`,
            matchOnDescription: true,
            matchOnDetail: true,
          },
        );
        if (!picked) return;
        const anchor = buildCitationAnchor(text, doc.fileName, occ ? occ.offset : offset, citationKey);
        if (existingRecord) {
          await c.updateCitationOccurrence(existingRecord.id, {
            source_item_id: picked.hit.item_id || null,
            source_revision: picked.hit.revision != null ? picked.hit.revision : null,
            source_kind: picked.hit.kind || 'document',
            source_title: picked.hit.title || '',
            source_relative_path: picked.hit.relative_path || '',
            page: picked.hit.page != null ? picked.hit.page : null,
            excerpt: picked.hit.text || '',
            context: picked.hit.context || null,
            ocr: Boolean(picked.hit.ocr),
            extraction_mode: picked.hit.extraction_mode || (picked.hit.ocr ? 'OCR' : 'texto'),
            anchor_prefix: anchor.prefix,
            anchor_suffix: anchor.suffix,
            anchor_sentence: anchor.sentence,
            anchor_offset: anchor.offset,
            anchor_occurrence: anchor.occurrence,
          });
        } else {
          await c.createCitationOccurrence({
            docPath: doc.fileName,
            citationKey,
            hit: picked.hit,
            anchor,
          });
        }
        ui.showInformationMessage(`Trecho vinculado a @${citationKey}${picked.hit.page != null ? ` (p. ${picked.hit.page})` : ''}.`);
      }

      invalidateCitationsCache(doc.fileName);
      await refreshCitationDiagnostics(doc, { force: true });
    } catch (err) {
      ui.showErrorMessage(`Falha ao atualizar vínculo da citação: ${err && err.message || err}`);
    }
  });

  cmd('openCitationAtCursor', async () => {
    const editor = ui.activeTextEditor;
    if (!editor || !isReviewableDoc(editor.document)) {
      ui.showInformationMessage('Abra um arquivo .md, .typ ou .tex e posicione o cursor em uma citação.');
      return;
    }
    const text = editor.document.getText();
    const occ = findCitationAtOffset(text, editor.document.fileName, editor.document.offsetAt(editor.selection.active));
    if (!occ) {
      ui.showInformationMessage('Nenhuma citação encontrada sob o cursor.');
      return;
    }
    const storedList = await loadDocumentCitations(editor.document.fileName, true).catch(() => []);
    const resolved = resolveDocumentCitations(text, editor.document.fileName, storedList);
    const match = resolved.byKeyOffset.get(`${occ.key}:${occ.offset}`);
    if (!match || !match.record) {
      ui.showInformationMessage(`A citação @${occ.key} ainda não possui trecho vinculado.`);
      return;
    }
    await v.commands.executeCommand('repertorio.openCitationPdf', {
      docPath: editor.document.fileName,
      occurrenceId: match.record.id,
    });
  });

  // Revisão de escrita científica (Fase 7) + conferência de afirmação sob demanda
  const diag = v.languages.createDiagnosticCollection('repertorio');
  sub(diag);
  const lintTimers = new Map();
  const isReviewableDoc = doc => doc && doc.uri.scheme === 'file' && /\.(?:md|typ|tex)$/i.test(doc.fileName);

  function applyLint(doc, { crossSection = true } = {}) {
    if (!isReviewableDoc(doc)) return [];
    const knownKeys = worksCache.byKey.size ? new Set(worksCache.byKey.keys()) : null;
    const findings = lintDocument(doc.getText(), {
      fileName: doc.fileName,
      knownKeys,
      crossSection,
    });
    const out = findings.map(f => {
      const range = new v.Range(doc.positionAt(f.start), doc.positionAt(f.end));
      const severity = f.severity === 'warning'
        ? v.DiagnosticSeverity.Warning
        : v.DiagnosticSeverity.Information;
      const d = new v.Diagnostic(range, f.message, severity);
      d.source = 'Repertório';
      d.code = f.code;
      return d;
    });
    diag.set(doc.uri, out);
    return out;
  }

  function scheduleLint(doc) {
    if (!isReviewableDoc(doc) || isFreeWritingPath(doc.fileName) || !getConfig().lintOnType) return;
    const key = doc.uri.toString();
    const prev = lintTimers.get(key);
    if (prev) clearTimeout(prev);
    lintTimers.set(key, setTimeout(() => {
      lintTimers.delete(key);
      applyLint(doc, { crossSection: false });
    }, 1200));
  }

  sub(v.workspace.onDidChangeTextDocument(e => {
    scheduleLint(e.document);
    scheduleCitationDiagnostics(e.document);
  }));
  sub(v.workspace.onDidSaveTextDocument(doc => {
    if (isReviewableDoc(doc) && !isFreeWritingPath(doc.fileName) && getConfig().lintOnSave) {
      applyLint(doc, { crossSection: true });
    }
    if (isReviewableDoc(doc)) {
      refreshCitationDiagnostics(doc, { force: true });
    }
  }));
  sub(v.workspace.onDidOpenTextDocument(doc => {
    if (isReviewableDoc(doc) && !isFreeWritingPath(doc.fileName) && getConfig().lintOnSave) {
      applyLint(doc, { crossSection: true });
    }
    if (isReviewableDoc(doc)) {
      refreshCitationDiagnostics(doc, { force: true });
    }
  }));
  sub(v.workspace.onDidCloseTextDocument(doc => {
    const key = doc.uri.toString();
    if (lintTimers.has(key)) {
      clearTimeout(lintTimers.get(key));
      lintTimers.delete(key);
    }
    if (citationDiagTimers.has(key)) {
      clearTimeout(citationDiagTimers.get(key));
      citationDiagTimers.delete(key);
    }
    diag.delete(doc.uri);
    citationDiag.delete(doc.uri);
  }));
  sub({
    dispose: () => {
      for (const timer of lintTimers.values()) clearTimeout(timer);
      lintTimers.clear();
    },
  });

  cmd('lint', async () => {
    const editor = ui.activeTextEditor;
    if (!editor || !isReviewableDoc(editor.document)) {
      ui.showInformationMessage('Abra um arquivo .md, .typ ou .tex para revisar.');
      return;
    }
    // Tenta atualizar o cache de obras sem travar o lint se a biblioteca ainda não subiu
    if (worksCache.byKey.size === 0 && engine.isRunning()) {
      await loadWorks().catch(() => {});
    }
    const doc = editor.document;
    const knownKeys = worksCache.byKey.size ? new Set(worksCache.byKey.keys()) : null;
    const findings = lintDocument(doc.getText(), {
      fileName: doc.fileName,
      knownKeys,
      crossSection: true,
    });
    const out = applyLint(doc, { crossSection: true });
    if (!out.length) {
      await ui.showQuickPick(
        [{ label: '$(check) Nenhuma pista de revisão encontrada neste arquivo.', detail: path.basename(doc.fileName) }],
        { title: 'Repertório · Revisão científica', placeHolder: 'Tudo limpo segundo as regras atuais.' },
      );
      return;
    }
    const warnings = out.filter(d => d.severity === v.DiagnosticSeverity.Warning).length;
    const infos = out.length - warnings;
    const pickItems = findings.map(f => {
      const pos = doc.positionAt(f.start);
      const icon = f.severity === 'warning' ? '$(warning)' : '$(info)';
      return {
        label: `${icon} L${pos.line + 1}: "${f.snippet.replace(/\s+/g, ' ').slice(0, 40)}"`,
        description: f.code,
        detail: f.message,
        range: new v.Range(pos, doc.positionAt(f.end)),
        action: 'jump',
      };
    });
    pickItems.push({ label: '$(list-flat) Abrir painel Problemas', action: 'problems' });
    const picked = await ui.showQuickPick(pickItems, {
      title: `Repertório · ${out.length} pista(s) (${warnings} aviso(s), ${infos} sugestão(ões))`,
      placeHolder: 'Selecione uma pista para ir direto até a linha no texto',
      matchOnDescription: true,
      matchOnDetail: true,
    });
    if (!picked) return;
    if (picked.action === 'problems') {
      await v.commands.executeCommand('workbench.actions.view.problems');
    } else if (picked.range) {
      editor.selection = new v.Selection(picked.range.start, picked.range.end);
      editor.revealRange(picked.range, v.TextEditorRevealType.InCenter);
    }
  });

  function rememberClaimReport(uri, report, limit) {
    const key = uri.toString();
    claimReports.delete(key);
    claimReports.set(key, { uri, report, limit });
    lastClaimReportUri = key;
    while (claimReports.size > 20) {
      const oldestKey = claimReports.keys().next().value;
      claimReports.delete(oldestKey);
      evidenceStore.delete(oldestKey);
      if (lastClaimReportUri === oldestKey) lastClaimReportUri = null;
    }
    claimCodeLensEmitter.fire();
  }

  async function runExpandClaimReport(targetUriStr) {
    const activeUri = ui.activeTextEditor && ui.activeTextEditor.document.uri.scheme === EVIDENCE_SCHEME
      ? ui.activeTextEditor.document.uri.toString()
      : null;
    const key = targetUriStr
      || (activeUri && claimReports.has(activeUri) ? activeUri : null)
      || lastClaimReportUri;
    const entry = key ? claimReports.get(key) : null;
    if (!entry || !entry.report || !entry.report.citedKeys.length) {
      ui.showInformationMessage('Nenhuma conferência de afirmação com chaves citadas disponível para ampliar.');
      return;
    }
    if (entry.report.expanded) {
      ui.showInformationMessage('Esta conferência já inclui sugestões de outras obras.');
      const doc = await v.workspace.openTextDocument(entry.uri);
      await ui.showTextDocument(doc, { viewColumn: v.ViewColumn.Beside, preview: true, preserveFocus: false });
      return;
    }
    if (entry.expanding) return;
    entry.expanding = true;
    try {
      const updated = await ui.withProgress(
        { location: v.ProgressLocation.Notification, title: 'Buscando sugestões em outras obras…' },
        async () => {
          const { client: c } = await ensureApiReady();
          return expandClaimVerification(c, entry.report, { limit: entry.limit });
        },
      );
      entry.report = updated;
      if (claimReports.get(key) === entry) {
        evidenceStore.set(entry.uri.toString(), formatClaimVerificationMarkdown(updated));
        evidenceEmitter.fire(entry.uri);
        claimCodeLensEmitter.fire();
        const doc = await v.workspace.openTextDocument(entry.uri);
        await ui.showTextDocument(doc, { viewColumn: v.ViewColumn.Beside, preview: true, preserveFocus: false });
      }
    } catch (err) {
      ui.showErrorMessage(`Falha ao ampliar conferência: ${err && err.message || err}`);
    } finally {
      entry.expanding = false;
    }
  }

  cmd('expandClaimVerification', async args => {
    await runExpandClaimReport(args && args.uri);
  });

  cmd('verifyClaim', async () => {
    const editor = ui.activeTextEditor;
    let claim = '';
    if (editor) {
      claim = !editor.selection.isEmpty
        ? editor.document.getText(editor.selection).replace(/\s+/g, ' ').trim()
        : extractSentenceAt(editor.document.getText(), editor.document.offsetAt(editor.selection.active));
    }
    claim = await ui.showInputBox({
      title: 'Repertório · Conferir afirmação na biblioteca',
      value: claim,
      prompt: 'Afirmação a conferir (se houver @chave ou \\cite{chave}, confere cada obra citada separadamente sem ampliar automaticamente).',
      placeHolder: 'Ex.: O cancelamento antecipado reduz o processamento descartado.',
    });
    if (!claim || !claim.trim()) return;

    const cfg = getConfig();
    const limit = cfg.searchLimit || 5;
    const fileName = editor ? editor.document.fileName : '';

    try {
      const report = await ui.withProgress(
        { location: v.ProgressLocation.Notification, title: 'Conferindo afirmação na biblioteca…' },
        async () => {
          const { client: c } = await ensureApiReady();
          return verifyClaimWithClient(c, {
            claim: claim.trim(),
            fileName,
            limit,
          });
        },
      );
      evidenceSeq += 1;
      const uri = v.Uri.parse(`${EVIDENCE_SCHEME}:/conferencia-${evidenceSeq}.md`);
      evidenceStore.set(uri.toString(), formatClaimVerificationMarkdown(report));
      rememberClaimReport(uri, report, limit);
      const doc = await v.workspace.openTextDocument(uri);
      await ui.showTextDocument(doc, { viewColumn: v.ViewColumn.Beside, preview: true, preserveFocus: false });

      if (report.citedKeys.length > 0) {
        const allIndexUnavailable = report.checks.every(ch => ch.status === 'index_unavailable');
        if (allIndexUnavailable) {
          ui.showWarningMessage('Índice de PDFs indisponível para conferir a afirmação nas obras citadas.');
        } else {
          const withEvidence = report.checks.filter(ch => ch.status === 'evidence_found' || ch.status === 'insufficient_evidence').length;
          const withoutSupport = report.checks.filter(ch => ch.status === 'no_support').length;
          const unknown = report.checks.filter(ch => ch.status === 'unknown_key').length;
          const unavailable = report.checks.filter(ch => ch.status === 'index_unavailable').length;
          const summaryParts = [`${withEvidence} com trecho(s)`];
          if (withoutSupport) summaryParts.push(`${withoutSupport} sem apoio`);
          if (unknown) summaryParts.push(`${unknown} desconhecida(s)`);
          if (unavailable) summaryParts.push(`${unavailable} índice indisponível`);
          const action = await ui.showInformationMessage(
            `Conferência restrita às ${report.citedKeys.length} chave(s) citada(s) (${summaryParts.join(', ')}).`,
            'Ampliar para outras obras',
          );
          if (action === 'Ampliar para outras obras') {
            await runExpandClaimReport(uri.toString());
          }
        }
      }
    } catch (err) {
      ui.showErrorMessage(`Falha ao conferir afirmação: ${err && err.message || err}`);
    }
  });

  // QuickFixes no painel Problemas e na lâmpada do editor
  sub(v.languages.registerCodeActionsProvider(selector, {
    provideCodeActions(doc, range, context) {
      const relevant = context.diagnostics.filter(d => d.source === 'Repertório');
      if (!relevant.length) return [];
      const actions = [];
      if (relevant.some(d => d.code === 'vinculo-citacao-incerto')) {
        const rebindAction = new v.CodeAction(
          'Repertório: Reconfirmar ou revincular trecho desta citação',
          v.CodeActionKind.QuickFix,
        );
        rebindAction.command = {
          command: 'repertorio.rebindCitation',
          title: 'Reconfirmar ou revincular trecho',
          arguments: [{ docPath: doc.fileName, offset: doc.offsetAt(range.start) }],
        };
        actions.push(rebindAction);
      }
      const verifyAction = new v.CodeAction(
        'Repertório: Conferir esta frase na biblioteca',
        v.CodeActionKind.QuickFix,
      );
      verifyAction.command = { command: 'repertorio.verifyClaim', title: 'Conferir afirmação' };
      const searchAction = new v.CodeAction(
        'Repertório: Buscar evidência para citar',
        v.CodeActionKind.QuickFix,
      );
      searchAction.command = { command: 'repertorio.search', title: 'Buscar evidência' };
      actions.push(verifyAction, searchAction);
      return actions;
    },
  }));

  sub(v.workspace.onDidChangeConfiguration(e => {
    if (!suppressConfigRestart && (
        e.affectsConfiguration('repertorio.mode') ||
        e.affectsConfiguration('repertorio.libraryDir') ||
        e.affectsConfiguration('repertorio.modelsDir') ||
        e.affectsConfiguration('repertorio.pythonPath') ||
        e.affectsConfiguration('repertorio.apiUrl'))) {
      worksCache = { at: 0, byKey: new Map(), list: [] };
      invalidateCitationsCache();
      engine.stop().then(() => updateStatusBar({ silent: true }));
    }
    if (e.affectsConfiguration('repertorio.syncEnabled') || e.affectsConfiguration('repertorio.syncFolder')) {
      startSyncWatcher();
    }
    if (e.affectsConfiguration('repertorio.autoIndexLibrary') || e.affectsConfiguration('repertorio.libraryDir')) {
      startLibraryWatcher();
    }
  }));
  sub(v.workspace.onDidGrantWorkspaceTrust(() => startSyncWatcher()));
  sub({ dispose: () => { stopSyncWatcher(); stopLibraryWatcher(); } });

  updateStatusBar({ silent: true });
  startSyncWatcher();
  startLibraryWatcher();
  if (ui.activeTextEditor && isReviewableDoc(ui.activeTextEditor.document)) {
    if (!isFreeWritingPath(ui.activeTextEditor.document.fileName) && getConfig().lintOnSave) {
      applyLint(ui.activeTextEditor.document, { crossSection: true });
    }
    refreshCitationDiagnostics(ui.activeTextEditor.document, { force: true });
  }
}

async function deactivate() {
  if (activeEngine) {
    await activeEngine.stop();
    activeEngine = null;
  }
}

module.exports = { activate, deactivate };
