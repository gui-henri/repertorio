'use strict';

const crypto = require('crypto');
const fs = require('fs');
const os = require('os');
const path = require('path');

const MAX_BYTES = 32 * 1024 * 1024;
const ALLOWED_EXTS = new Set(['.md', '.pdf', '.bib']);
const TEMP_SUFFIXES = ['.tmp', '.part', '.swp', '.crdownload'];

function sha256Hex(buf) {
  return crypto.createHash('sha256').update(buf).digest('hex');
}

function isInsideOrEqual(candidate, target) {
  const rel = path.relative(candidate, target);
  return rel === '' || (!rel.startsWith('..') && !path.isAbsolute(rel));
}

function validateWatchDir(folder, forbiddenAncestors = []) {
  if (!folder) throw new Error('Nenhuma pasta selecionada.');
  const raw = path.resolve(folder);
  if (!fs.existsSync(raw)) throw new Error(`Pasta autorizada não encontrada: ${raw}`);
  const stat = fs.lstatSync(raw);
  if (!stat.isDirectory() || stat.isSymbolicLink()) {
    throw new Error('A pasta autorizada precisa ser um diretório real (não pode ser link simbólico).');
  }
  const resolved = fs.realpathSync(raw);
  if (resolved === path.dirname(resolved)) {
    throw new Error('Não é permitido monitorar a raiz de uma unidade.');
  }
  if (resolved.toLowerCase() === path.resolve(os.homedir()).toLowerCase()) {
    throw new Error('Não é permitido monitorar diretamente a pasta pessoal ($HOME).');
  }
  // Bloqueia a pasta repertorio/ e qualquer diretório ancestral que contenha backend/library.py ou data/library.db
  if (fs.existsSync(path.join(resolved, 'backend', 'library.py'))
      || fs.existsSync(path.join(resolved, 'repertorio', 'backend', 'library.py'))
      || fs.existsSync(path.join(resolved, 'data', 'library.db'))
      || fs.existsSync(path.join(resolved, 'repertorio', 'data', 'library.db'))) {
    throw new Error('Não é permitido monitorar a raiz do projeto ou a pasta repertorio/. Escolha uma subpasta dedicada.');
  }
  for (const target of forbiddenAncestors) {
    if (!target) continue;
    const t = path.resolve(target);
    if (isInsideOrEqual(resolved, t)) {
      throw new Error('Não é permitido monitorar uma pasta que contém o projeto ou a biblioteca.');
    }
  }
  return resolved;
}

function loadState(stateFile) {
  if (!stateFile || !fs.existsSync(stateFile)) {
    return { device_id: null, folder_id: null, confirmed: {} };
  }
  const parsed = JSON.parse(fs.readFileSync(stateFile, 'utf8'));
  return {
    device_id: parsed.device_id || null,
    folder_id: parsed.folder_id || null,
    confirmed: parsed.confirmed && typeof parsed.confirmed === 'object' ? parsed.confirmed : {},
  };
}

function saveState(stateFile, state) {
  if (!stateFile) return;
  fs.mkdirSync(path.dirname(stateFile), { recursive: true });
  const tmp = `${stateFile}.${process.pid}.tmp`;
  fs.writeFileSync(tmp, JSON.stringify(state, null, 2), 'utf8');
  fs.renameSync(tmp, stateFile);
}

function captureFile(fullPath) {
  const before = fs.lstatSync(fullPath);
  if (!before.isFile() || before.isSymbolicLink() || before.size === 0 || before.size > MAX_BYTES) {
    return null;
  }
  const data = fs.readFileSync(fullPath);
  const after = fs.lstatSync(fullPath);
  if (after.size !== before.size || after.mtimeMs !== before.mtimeMs || data.length !== before.size) {
    return null;
  }
  const ext = path.extname(fullPath).toLowerCase();
  if (ext === '.pdf') {
    if (data.subarray(0, 5).toString('ascii') !== '%PDF-') return null;
  } else {
    if (data.includes(0)) return null;
    if (!data.toString('utf8').replace(/^\uFEFF/, '').trim()) return null;
  }
  const sha = sha256Hex(data);
  return { data, sha, signature: `${before.size}:${before.mtimeMs}:${sha}` };
}

function listAuthorizedFiles(rootDir, includeDirs = null) {
  const out = [];
  const allowedTop = includeDirs ? new Set(includeDirs.map(d => d.toLowerCase())) : null;
  function walk(dir, depth = 0) {
    for (const entry of fs.readdirSync(dir, { withFileTypes: true }).sort((a, b) => a.name.localeCompare(b.name))) {
      const name = entry.name;
      const low = name.toLowerCase();
      if (name.startsWith('.') || name.startsWith('~')) continue;
      if (TEMP_SUFFIXES.some(s => low.endsWith(s))) continue;
      if (depth === 0 && allowedTop && !allowedTop.has(low)) continue;
      const full = path.join(dir, name);
      let st;
      try {
        st = fs.lstatSync(full);
      } catch {
        continue;
      }
      if (st.isSymbolicLink()) continue;
      if (st.isDirectory()) {
        walk(full, depth + 1);
      } else if (st.isFile() && depth >= (allowedTop ? 1 : 0) && ALLOWED_EXTS.has(path.extname(name).toLowerCase())) {
        const rel = path.relative(rootDir, full).split(path.sep).join('/');
        out.push({ rel, full });
      }
    }
  }
  walk(rootDir, 0);
  return out;
}

async function syncFolder(folder, client, stateFile, options = {}) {
  const {
    deviceName = os.hostname() || 'vscode-local',
    label = path.basename(folder) || 'pasta-autorizada',
    requireStability = true,
    previous = new Map(),
    forbiddenAncestors = [],
    includeDirs = null,
  } = options;

  const rootDir = validateWatchDir(folder, forbiddenAncestors);
  if (stateFile && isInsideOrEqual(rootDir, path.resolve(stateFile)) && !includeDirs) {
    throw new Error('O arquivo de estado deve ficar fora da pasta autorizada.');
  }
  const state = loadState(stateFile);
  const current = new Map();
  const report = {};

  const ensureFolder = async () => {
    if (state.folder_id) return state.folder_id;
    const created = await client.registerFolder(deviceName, label, state.device_id || undefined);
    state.device_id = created.device_id;
    state.folder_id = created.folder_id;
    saveState(stateFile, state);
    return state.folder_id;
  };

  for (const { rel, full } of listAuthorizedFiles(rootDir, includeDirs)) {
    try {
      const captured = captureFile(full);
      if (!captured) {
        report[rel] = { status: 'ignorado' };
        continue;
      }
      current.set(rel, captured.signature);
      const known = state.confirmed[rel];
      if (known && known.sha256 === captured.sha) {
        report[rel] = { status: 'inalterado', revision: known.revision };
        continue;
      }
      if (requireStability && previous.get(rel) !== captured.signature) {
        report[rel] = { status: 'aguardando_estabilidade' };
        continue;
      }
      const folderId = await ensureFolder();
      const baseVersion = known ? known.revision : 0;
      const body = await client.importFile({
        folderId,
        relativePath: rel,
        bytes: captured.data,
        sha256: captured.sha,
        baseVersion,
      });
      state.confirmed[rel] = {
        item_id: body.item_id,
        revision: body.revision,
        sha256: body.sha256,
      };
      saveState(stateFile, state);
      report[rel] = {
        status: body.created ? 'enviado' : 'ja_confirmado',
        item_id: body.item_id,
        revision: body.revision,
      };
    } catch (err) {
      if (err && err.status === 409) {
        report[rel] = { status: 'conflito', detail: err.payload || err.message };
      } else {
        report[rel] = { status: 'erro', detail: String(err && err.message || err) };
      }
    }
  }

  // Exclusões locais nunca apagam o histórico remoto.
  return { report, current, state };
}

module.exports = {
  MAX_BYTES,
  validateWatchDir,
  listAuthorizedFiles,
  syncFolder,
  loadState,
};
