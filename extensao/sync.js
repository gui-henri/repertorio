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
    return { device_id: null, folder_id: null, root_dev: null, root_ino: null, confirmed: {} };
  }
  const parsed = JSON.parse(fs.readFileSync(stateFile, 'utf8'));
  return {
    device_id: parsed.device_id || null,
    folder_id: parsed.folder_id || null,
    root_dev: typeof parsed.root_dev === 'number' ? parsed.root_dev : null,
    root_ino: typeof parsed.root_ino === 'number' ? parsed.root_ino : null,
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
    return { unstable: true };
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
    allowMassArchive = false,
  } = options;

  const state = loadState(stateFile);
  const rawFolder = folder ? path.resolve(folder) : '';
  const unavailableResult = reason => ({
    status: 'pasta_indisponivel',
    report: {},
    current: new Map(),
    state,
    reconciliation: {
      moved: [],
      restored: [],
      archived: [],
      ambiguous: [],
      mass_archive_blocked: true,
      block_reason: reason,
    },
  });

  if (state.folder_id && (!rawFolder || !fs.existsSync(rawFolder))) {
    return unavailableResult('folder_unavailable');
  }

  const rootDir = validateWatchDir(folder, forbiddenAncestors);
  if (stateFile && isInsideOrEqual(rootDir, path.resolve(stateFile)) && !includeDirs) {
    throw new Error('O arquivo de estado deve ficar fora da pasta autorizada.');
  }

  let rootStat;
  let listedFiles;
  try {
    rootStat = fs.statSync(rootDir);
    listedFiles = listAuthorizedFiles(rootDir, includeDirs);
  } catch {
    if (state.folder_id) return unavailableResult('folder_unavailable');
    throw new Error(`Pasta autorizada inacessível: ${rootDir}`);
  }

  const hadConfirmed = Object.keys(state.confirmed).length > 0;
  const devInoChanged = state.root_dev !== null && state.root_ino !== null
    && (state.root_dev !== rootStat.dev || state.root_ino !== rootStat.ino);
  const missingAllIncludeDirs = Boolean(
    includeDirs && includeDirs.length > 0 && hadConfirmed
    && includeDirs.every(d => !fs.existsSync(path.join(rootDir, d))),
  );
  if (state.folder_id && ((devInoChanged && listedFiles.length === 0) || missingAllIncludeDirs)) {
    return unavailableResult(devInoChanged ? 'volume_changed' : 'include_dirs_missing');
  }

  const current = new Map();
  const report = {};
  const capturedEntries = [];
  let unstableReads = false;
  let incompleteSnapshot = false;

  for (const { rel, full } of listedFiles) {
    try {
      const captured = captureFile(full);
      if (!captured) {
        if (state.confirmed[rel]) incompleteSnapshot = true;
        report[rel] = { status: 'ignorado' };
        continue;
      }
      if (captured.unstable) {
        unstableReads = true;
        report[rel] = { status: 'aguardando_estabilidade' };
        continue;
      }
      current.set(rel, captured.signature);
      capturedEntries.push({ rel, full, captured });
    } catch (err) {
      if (err && (err.code === 'EBUSY' || err.code === 'EAGAIN' || err.code === 'EPERM')) {
        unstableReads = true;
      } else {
        incompleteSnapshot = true;
      }
      report[rel] = { status: 'erro', detail: String(err && err.message || err) };
    }
  }

  let reconciliation = null;
  const reconciledPaths = new Set();
  if (state.folder_id && typeof client.reconcileFolder === 'function') {
    if (unstableReads || incompleteSnapshot) {
      reconciliation = {
        moved: [],
        restored: [],
        archived: [],
        ambiguous: [],
        mass_archive_blocked: true,
        block_reason: unstableReads ? 'unstable_read' : 'incomplete_snapshot',
      };
    } else {
      try {
        reconciliation = await client.reconcileFolder(state.folder_id, {
          files: capturedEntries.map(({ rel, captured }) => ({
            relative_path: rel,
            sha256: captured.sha,
          })),
          rootAvailable: true,
          allowMassArchive,
        });
        let stateDirty = false;
        for (const m of reconciliation.moved || []) {
          if (m.old_relative_path && m.old_relative_path !== m.relative_path) {
            delete state.confirmed[m.old_relative_path];
          }
          state.confirmed[m.relative_path] = {
            item_id: m.item_id,
            revision: m.revision,
            sha256: m.sha256,
          };
          reconciledPaths.add(m.relative_path);
          report[m.relative_path] = {
            status: 'movido',
            item_id: m.item_id,
            revision: m.revision,
            old_relative_path: m.old_relative_path,
          };
          stateDirty = true;
        }
        for (const r of reconciliation.restored || []) {
          if (r.old_relative_path && r.old_relative_path !== r.relative_path) {
            delete state.confirmed[r.old_relative_path];
          }
          state.confirmed[r.relative_path] = {
            item_id: r.item_id,
            revision: r.revision,
            sha256: r.sha256,
          };
          reconciledPaths.add(r.relative_path);
          report[r.relative_path] = {
            status: 'restaurado',
            item_id: r.item_id,
            revision: r.revision,
            old_relative_path: r.old_relative_path,
          };
          stateDirty = true;
        }
        for (const a of reconciliation.archived || []) {
          delete state.confirmed[a.relative_path];
          report[a.relative_path] = {
            status: 'arquivado',
            item_id: a.item_id,
            revision: a.revision,
          };
          stateDirty = true;
        }
        if (stateDirty) {
          state.root_dev = rootStat.dev;
          state.root_ino = rootStat.ino;
          saveState(stateFile, state);
        }
      } catch (err) {
        reconciliation = {
          moved: [],
          restored: [],
          archived: [],
          ambiguous: [],
          mass_archive_blocked: true,
          block_reason: 'reconcile_error',
          error: String(err && err.message || err),
        };
      }
    }
  }

  const ensureFolder = async () => {
    if (state.folder_id) return state.folder_id;
    const created = await client.registerFolder(deviceName, label, state.device_id || undefined);
    state.device_id = created.device_id;
    state.folder_id = created.folder_id;
    state.root_dev = rootStat.dev;
    state.root_ino = rootStat.ino;
    saveState(stateFile, state);
    return state.folder_id;
  };

  for (const { rel, captured } of capturedEntries) {
    try {
      const known = state.confirmed[rel];
      if (reconciledPaths.has(rel) && known && known.sha256 === captured.sha) {
        continue;
      }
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
      state.root_dev = rootStat.dev;
      state.root_ino = rootStat.ino;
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

  if (state.folder_id && (state.root_dev !== rootStat.dev || state.root_ino !== rootStat.ino)) {
    state.root_dev = rootStat.dev;
    state.root_ino = rootStat.ino;
    saveState(stateFile, state);
  }

  return { status: 'ok', report, current, state, reconciliation };
}

module.exports = {
  MAX_BYTES,
  isInsideOrEqual,
  validateWatchDir,
  listAuthorizedFiles,
  syncFolder,
  loadState,
};
