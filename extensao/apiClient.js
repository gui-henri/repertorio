'use strict';

const crypto = require('crypto');

class ApiError extends Error {
  constructor(message, status = 0, payload = null) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
    this.payload = payload;
  }
}

function buildMultipart(fields, file) {
  const boundary = '----RepertorioBoundary' + crypto.randomBytes(12).toString('hex');
  const chunks = [];
  const push = s => chunks.push(Buffer.from(s, 'utf8'));

  for (const [name, value] of fields) {
    push(`--${boundary}\r\n`);
    push(`Content-Disposition: form-data; name="${name}"\r\n\r\n`);
    push(`${value}\r\n`);
  }
  if (file) {
    const safeName = String(file.filename || 'arquivo').replace(/[\r\n"]/g, '_');
    push(`--${boundary}\r\n`);
    push(`Content-Disposition: form-data; name="file"; filename="${safeName}"\r\n`);
    push(`Content-Type: ${file.contentType || 'application/octet-stream'}\r\n\r\n`);
    chunks.push(Buffer.isBuffer(file.bytes) ? file.bytes : Buffer.from(file.bytes));
    push('\r\n');
  }
  push(`--${boundary}--\r\n`);
  return {
    body: Buffer.concat(chunks),
    contentType: `multipart/form-data; boundary=${boundary}`,
  };
}

class RepertorioClient {
  constructor({ baseUrl = 'http://127.0.0.1:8765', getToken = async () => '', timeoutMs = 20000 } = {}) {
    this.baseUrl = String(baseUrl || 'http://127.0.0.1:8765').replace(/\/+$/, '');
    this.getToken = getToken;
    this.timeoutMs = timeoutMs;
  }

  async _request(pathname, { method = 'GET', json, body, contentType, expectBuffer = false } = {}) {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), this.timeoutMs);
    const headers = {};
    const token = (await this.getToken()) || '';
    if (token.trim()) headers.Authorization = `Bearer ${token.trim()}`;
    if (json !== undefined) {
      headers['Content-Type'] = 'application/json';
      body = JSON.stringify(json);
    } else if (contentType) {
      headers['Content-Type'] = contentType;
    }

    let resp;
    try {
      resp = await fetch(`${this.baseUrl}${pathname}`, {
        method,
        headers,
        body,
        signal: controller.signal,
      });
    } catch (err) {
      const msg = err && err.name === 'AbortError'
        ? `Tempo esgotado ao conectar em ${this.baseUrl}`
        : `API inacessível em ${this.baseUrl}`;
      throw new ApiError(msg, 0, { cause: String(err && err.message || err) });
    } finally {
      clearTimeout(timer);
    }

    if (!resp.ok) {
      let payload = null;
      try {
        payload = await resp.json();
      } catch {
        payload = await resp.text().catch(() => null);
      }
      const detail = payload && typeof payload === 'object' && payload.detail
        ? payload.detail
        : (typeof payload === 'string' && payload ? payload : `HTTP ${resp.status}`);
      if (resp.status === 401) throw new ApiError('Credencial ausente, inválida ou revogada.', 401, payload);
      if (resp.status === 403) throw new ApiError(detail || 'Acesso negado.', 403, payload);
      if (resp.status === 409) throw new ApiError(detail || 'Conflito de versão.', 409, payload);
      if (resp.status === 413) throw new ApiError(detail || 'Arquivo excede o limite de 32 MiB.', 413, payload);
      if (resp.status === 429) throw new ApiError('Limite de requisições excedido. Tente novamente em breve.', 429, payload);
      throw new ApiError(detail, resp.status, payload);
    }

    if (expectBuffer) {
      const arr = await resp.arrayBuffer();
      return {
        bytes: Buffer.from(arr),
        sha256: resp.headers.get('x-content-sha256') || '',
        contentType: resp.headers.get('content-type') || 'application/octet-stream',
      };
    }
    return resp.json();
  }

  health() {
    return this._request('/health');
  }

  listWorks(q = '') {
    const query = q ? `?q=${encodeURIComponent(q)}` : '';
    return this._request(`/v1/works${query}`);
  }

  listTags() {
    return this._request('/v1/tags');
  }

  listFolders() {
    return this._request('/v1/folders');
  }

  registerFolder(deviceName, label, deviceId = undefined) {
    const payload = { device_name: deviceName, label };
    if (deviceId) payload.device_id = deviceId;
    return this._request('/v1/folders', { method: 'POST', json: payload });
  }

  listItems(params = {}) {
    const qs = new URLSearchParams();
    for (const [k, v] of Object.entries(params)) {
      if (v !== undefined && v !== null && v !== '') qs.set(k, String(v));
    }
    const suffix = qs.toString() ? `?${qs.toString()}` : '';
    return this._request(`/v1/items${suffix}`);
  }

  getItemVersions(itemId) {
    return this._request(`/v1/items/${encodeURIComponent(itemId)}/versions`);
  }

  getVersionContent(itemId, revision) {
    return this._request(
      `/v1/items/${encodeURIComponent(itemId)}/versions/${encodeURIComponent(revision)}/content`,
      { expectBuffer: true },
    );
  }

  moveItem(itemId, { relativePath, expectedSha256 = undefined }) {
    const payload = { relative_path: relativePath };
    if (expectedSha256) payload.expected_sha256 = expectedSha256;
    return this._request(`/v1/items/${encodeURIComponent(itemId)}/move`, { method: 'POST', json: payload });
  }

  archiveItem(itemId) {
    return this._request(`/v1/items/${encodeURIComponent(itemId)}/archive`, { method: 'POST' });
  }

  restoreItem(itemId, { relativePath = undefined } = {}) {
    const payload = relativePath ? { relative_path: relativePath } : {};
    return this._request(`/v1/items/${encodeURIComponent(itemId)}/restore`, { method: 'POST', json: payload });
  }

  reconcileFolder(folderId, { files = [], rootAvailable = true, allowMassArchive = false } = {}) {
    return this._request(`/v1/folders/${encodeURIComponent(folderId)}/reconcile`, {
      method: 'POST',
      json: {
        files,
        root_available: Boolean(rootAvailable),
        allow_mass_archive: Boolean(allowMassArchive),
      },
    });
  }

  importFile({ folderId, relativePath, bytes, sha256, baseVersion = 0, citationKeys = [] }) {
    const buf = Buffer.isBuffer(bytes) ? bytes : Buffer.from(bytes);
    const digest = sha256 || crypto.createHash('sha256').update(buf).digest('hex');
    const fields = [
      ['folder_id', folderId],
      ['relative_path', relativePath],
      ['sha256', digest],
      ['base_version', String(baseVersion)],
    ];
    for (const key of citationKeys || []) {
      if (key) fields.push(['citation_keys', key]);
    }
    const { body, contentType } = buildMultipart(fields, {
      filename: String(relativePath).split('/').pop(),
      bytes: buf,
      contentType: 'application/octet-stream',
    });
    return this._request('/v1/imports', { method: 'POST', body, contentType });
  }

  search({ query, mode = 'hybrid', scope = 'all', tag = undefined, tags = undefined, author = undefined, year = undefined, citationKey = undefined, doi = undefined, limit = 5 }) {
    const payload = { query, mode, scope, limit };
    if (tag) payload.tag = tag;
    if (Array.isArray(tags) && tags.length) payload.tags = tags;
    if (author) payload.author = author;
    if (year !== undefined && year !== null && year !== '') payload.year = Number(year);
    if (citationKey) payload.citation_key = citationKey;
    if (doi) payload.doi = doi;
    return this._request('/v1/search', { method: 'POST', json: payload });
  }

  createCitationOccurrence({
    docPath,
    citationKey,
    hit = null,
    anchor = {},
    sourceItemId = undefined,
    sourceRevision = undefined,
    sourceKind = undefined,
    sourceTitle = undefined,
    sourceRelativePath = undefined,
    page = undefined,
    excerpt = undefined,
    context = undefined,
    ocr = undefined,
    extractionMode = undefined,
  }) {
    const payload = {
      doc_path: docPath,
      citation_key: citationKey || (hit && hit.citation_key) || '',
      source_item_id: sourceItemId !== undefined ? sourceItemId : (hit ? hit.item_id || null : null),
      source_revision: sourceRevision !== undefined ? sourceRevision : (hit && hit.revision != null ? hit.revision : null),
      source_kind: sourceKind !== undefined ? sourceKind : (hit && hit.kind ? hit.kind : 'document'),
      source_title: sourceTitle !== undefined ? sourceTitle : (hit && hit.title ? hit.title : ''),
      source_relative_path: sourceRelativePath !== undefined ? sourceRelativePath : (hit && hit.relative_path ? hit.relative_path : ''),
      page: page !== undefined ? page : (hit && hit.page != null ? hit.page : null),
      excerpt: excerpt !== undefined ? excerpt : (hit && hit.text ? hit.text : ''),
      context: context !== undefined ? context : (hit && hit.context ? hit.context : null),
      ocr: ocr !== undefined ? Boolean(ocr) : Boolean(hit && hit.ocr),
      extraction_mode: extractionMode !== undefined ? extractionMode : (hit && hit.extraction_mode ? hit.extraction_mode : null),
      anchor_prefix: anchor.prefix || '',
      anchor_suffix: anchor.suffix || '',
      anchor_sentence: anchor.sentence || '',
      anchor_offset: typeof anchor.offset === 'number' ? anchor.offset : 0,
      anchor_occurrence: typeof anchor.occurrence === 'number' ? anchor.occurrence : 0,
    };
    return this._request('/v1/citations', { method: 'POST', json: payload });
  }

  listCitationOccurrences({ docPath = undefined, citationKey = undefined, sourceItemId = undefined } = {}) {
    const qs = new URLSearchParams();
    if (docPath) qs.set('doc_path', docPath);
    if (citationKey) qs.set('citation_key', citationKey);
    if (sourceItemId) qs.set('source_item_id', sourceItemId);
    const suffix = qs.toString() ? `?${qs.toString()}` : '';
    return this._request(`/v1/citations${suffix}`);
  }

  updateCitationOccurrence(occurrenceId, patch = {}) {
    return this._request(`/v1/citations/${encodeURIComponent(occurrenceId)}`, { method: 'PATCH', json: patch });
  }

  deleteCitationOccurrence(occurrenceId) {
    return this._request(`/v1/citations/${encodeURIComponent(occurrenceId)}`, { method: 'DELETE' });
  }
}

module.exports = { ApiError, RepertorioClient, buildMultipart };
