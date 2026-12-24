'use strict';

const { spawn } = require('child_process');
const fs = require('fs');
const net = require('net');
const os = require('os');
const path = require('path');

function findFreePort() {
  return new Promise((resolve, reject) => {
    const srv = net.createServer();
    srv.unref();
    srv.on('error', reject);
    srv.listen(0, '127.0.0.1', () => {
      const addr = srv.address();
      const port = addr && typeof addr === 'object' ? addr.port : 0;
      srv.close(err => (err ? reject(err) : resolve(port)));
    });
  });
}

function resolvePython(explicitPath = '') {
  if (explicitPath && String(explicitPath).trim()) {
    return String(explicitPath).trim();
  }
  const codexPy = path.join(
    os.homedir(),
    '.cache', 'codex-runtimes', 'codex-primary-runtime', 'dependencies', 'python', 'python.exe',
  );
  if (fs.existsSync(codexPy)) return codexPy;
  return process.platform === 'win32' ? 'python' : 'python3';
}

function resolvePaths({
  extensionPath = __dirname,
  workspaceFolders = [],
  libraryDir = '',
  modelsDir = '',
  globalStoragePath = '',
  fallbackModelsDir = '',
  fallbackDepsDir = '',
  fallbackOcrDir = '',
} = {}) {
  const backendCandidates = [
    path.join(extensionPath, 'backend'),
    ...workspaceFolders.map(wf => path.join(wf, 'repertorio', 'backend')),
    path.join(extensionPath, '..', 'backend'),
  ];
  const backendDir = backendCandidates.find(dir => fs.existsSync(path.join(dir, 'server.py'))) || backendCandidates[0];

  let dataDir = '';
  let libraryRoot = '';
  if (libraryDir && String(libraryDir).trim()) {
    const chosen = path.resolve(String(libraryDir).trim());
    if (fs.existsSync(path.join(chosen, 'library.db'))) {
      dataDir = chosen;
      libraryRoot = path.basename(chosen) === '.repertorio' ? path.dirname(chosen) : '';
    } else {
      dataDir = path.join(chosen, '.repertorio');
      libraryRoot = chosen;
    }
  } else {
    for (const wf of workspaceFolders) {
      const repData = path.join(wf, 'repertorio', 'data');
      if (fs.existsSync(path.join(repData, 'library.db'))) {
        dataDir = repData;
        break;
      }
      const dotRep = path.join(wf, '.repertorio');
      if (fs.existsSync(path.join(dotRep, 'library.db'))) {
        dataDir = dotRep;
        libraryRoot = wf;
        break;
      }
    }
    if (!dataDir) {
      dataDir = globalStoragePath
        ? path.join(globalStoragePath, 'library')
        : path.join(os.homedir(), '.repertorio', 'library');
    }
  }

  let resolvedModels = '';
  if (modelsDir && String(modelsDir).trim()) {
    resolvedModels = path.resolve(String(modelsDir).trim());
  } else {
    const modelCandidates = [
      path.join(dataDir, 'models'),
      dataDir,
      ...workspaceFolders.map(wf => path.join(wf, 'repertorio', 'data')),
      path.join(extensionPath, '..', 'data'),
      fallbackModelsDir,
    ].filter(Boolean);
    resolvedModels = modelCandidates.find(dir => fs.existsSync(path.join(dir, 'e5', 'model.onnx'))) || dataDir;
  }

  const depsDir = [
    path.join(resolvedModels, 'runtime'),
    path.join(dataDir, 'models', 'runtime'),
    path.join(dataDir, 'runtime'),
    fallbackDepsDir,
  ].find(dir => dir && fs.existsSync(dir)) || '';

  const ocrDir = [
    path.join(resolvedModels, 'ocr'),
    path.join(dataDir, 'models', 'ocr'),
    path.join(dataDir, 'ocr'),
    fallbackOcrDir,
  ].find(dir => dir && fs.existsSync(dir)) || '';

  return { backendDir, dataDir, libraryRoot, modelsDir: resolvedModels, depsDir, ocrDir };
}

class LocalEngine {
  constructor({ pythonPath = '', getOptions = () => ({}), onLog = () => {} } = {}) {
    this.pythonPath = pythonPath;
    this.getOptions = getOptions;
    this.onLog = onLog;
    this.proc = null;
    this.url = '';
    this.port = 0;
    this.paths = null;
    this._starting = null;
    this._generation = 0;
  }

  isRunning() {
    return Boolean(
      this.proc &&
      !this.proc.killed &&
      this.proc.exitCode === null &&
      this.proc.signalCode === null &&
      this.url,
    );
  }

  async ensureRunning() {
    if (this.isRunning()) {
      return { url: this.url, port: this.port, ...this.paths };
    }
    if (this._starting) return this._starting;
    const gen = ++this._generation;
    const promise = this._start(gen).finally(() => {
      if (this._starting === promise) this._starting = null;
    });
    this._starting = promise;
    return promise;
  }

  async restart() {
    await this.stop();
    return this.ensureRunning();
  }

  async _start(gen) {
    const opts = this.getOptions();
    const python = resolvePython(opts.pythonPath || this.pythonPath);
    const paths = resolvePaths(opts);
    const serverScript = path.join(paths.backendDir, 'server.py');
    if (!fs.existsSync(serverScript)) {
      throw new Error(`Motor backend não encontrado em ${serverScript}`);
    }
    fs.mkdirSync(paths.dataDir, { recursive: true });
    const port = await findFreePort();
    if (this._generation !== gen) {
      const err = new Error('Inicialização cancelada por reinício.');
      err.cancelled = true;
      throw err;
    }

    const url = `http://127.0.0.1:${port}`;
    const env = {
      ...process.env,
      REPERTORIO_DATA_DIR: paths.dataDir,
      REPERTORIO_MODELS_DIR: paths.modelsDir,
      ...(paths.depsDir ? { REPERTORIO_DEPS_DIR: paths.depsDir } : {}),
      ...(paths.ocrDir ? { REPERTORIO_OCR_DIR: paths.ocrDir } : {}),
    };

    const args = [
      '-B', '-X', 'utf8',
      serverScript,
      '--host', '127.0.0.1',
      '--port', String(port),
      '--data', paths.dataDir,
      '--models', paths.modelsDir,
    ];
    this.onLog(`[engine] Iniciando: ${python} ${args.join(' ')}`);
    const proc = spawn(python, args, {
      env,
      stdio: ['ignore', 'pipe', 'pipe'],
      windowsHide: true,
    });
    this.proc = proc;
    this.port = port;
    this.url = '';
    this.paths = paths;

    let lastError = '';
    let exited = false;
    let exitInfo = '';
    proc.stdout.on('data', buf => this.onLog(buf.toString('utf8').trimEnd()));
    proc.stderr.on('data', buf => {
      const txt = buf.toString('utf8').trimEnd();
      if (txt) {
        lastError = txt;
        this.onLog(txt);
      }
    });
    proc.on('exit', (code, signal) => {
      exited = true;
      exitInfo = signal ? `sinal ${signal}` : `código ${code}`;
      this.onLog(`[engine] Processo encerrado (${exitInfo})`);
      if (this.proc === proc) {
        this.proc = null;
        this.url = '';
        this.port = 0;
      }
    });

    const deadline = Date.now() + 20000;
    while (Date.now() < deadline) {
      if (this._generation !== gen) {
        try {
          if (!exited && proc.exitCode === null && proc.signalCode === null) proc.kill();
        } catch {
          // Já encerrado
        }
        const err = new Error('Inicialização cancelada por reinício.');
        err.cancelled = true;
        throw err;
      }
      if (exited || proc.exitCode !== null || proc.signalCode !== null || proc.killed) {
        throw new Error(`Motor local encerrou antes de iniciar (${exitInfo || 'encerrado'}): ${lastError}`);
      }
      try {
        const resp = await fetch(`${url}/health`);
        if (resp.ok) {
          if (this._generation !== gen) {
            try { proc.kill(); } catch { /* noop */ }
            const err = new Error('Inicialização cancelada por reinício.');
            err.cancelled = true;
            throw err;
          }
          this.url = url;
          this.onLog(`[engine] Pronto em ${url} (dados: ${paths.dataDir})`);
          return { url, port, ...paths };
        }
      } catch (err) {
        if (err && err.cancelled) throw err;
        // Ainda iniciando
      }
      await new Promise(resolve => setTimeout(resolve, 150));
    }

    await this.stop();
    throw new Error(`Tempo esgotado iniciando o motor local em ${url}.`);
  }

  async stop() {
    this._generation += 1;
    this._starting = null;
    const proc = this.proc;
    this.proc = null;
    this.url = '';
    this.port = 0;
    if (!proc || proc.killed || proc.exitCode !== null || proc.signalCode !== null) return;
    await new Promise(resolve => {
      const timer = setTimeout(resolve, 3000);
      proc.once('exit', () => {
        clearTimeout(timer);
        resolve();
      });
      try {
        proc.kill();
      } catch {
        clearTimeout(timer);
        resolve();
      }
    });
  }
}

module.exports = { findFreePort, resolvePython, resolvePaths, LocalEngine };
