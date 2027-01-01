'use strict';

const path = require('path');
const { extractCitationOccurrences } = require('./citations');

const MODE_LABELS = {
  hybrid: 'Híbrida (padrão)',
  paragraphs: 'Parágrafos + contexto (rápida, só E5)',
  refined: 'Refinada (parágrafos + Cross-Encoder)',
  rerank: 'Cross-Encoder',
  semantic: 'Semântica (E5)',
  notes: 'Notas',
};

function formatCitation(key, fileName = '') {
  const cleanKey = String(key || '').trim();
  if (!cleanKey) return '';
  const ext = path.extname(fileName).toLowerCase();
  if (ext === '.tex') return `\\cite{${cleanKey}}`;
  if (ext === '.typ') return `@${cleanKey}`;
  return `[@${cleanKey}]`;
}

function formatScore(hit) {
  if (typeof hit.logit === 'number') return `logit ${hit.logit.toFixed(3)}`;
  if (typeof hit.rrf === 'number') return `RRF ${hit.rrf.toFixed(5)}`;
  if (typeof hit.score === 'number') return `cosseno ${hit.score.toFixed(3)}`;
  return '';
}

function formatEvidenceMarkdown(hit, query = '', mode = 'hybrid') {
  const lines = [];
  const isNote = hit.kind === 'note';
  lines.push(`# ${hit.title || (isNote ? 'Nota pessoal' : 'Evidência da biblioteca')}`);
  lines.push('');

  const meta = [isNote ? '**Nota pessoal**' : '**Evidência publicada (PDF)**'];
  if (hit.citation_key) meta.push(`\`@${hit.citation_key}\``);
  else if (!isNote) meta.push('sem referência vinculada');
  if (!isNote && hit.page != null) meta.push(`p. ${hit.page} (física no PDF)`);
  if (!isNote) meta.push(hit.ocr ? 'OCR' : (hit.extraction_mode || 'texto'));
  if (hit.revision != null) meta.push(`v${hit.revision}`);
  const score = formatScore(hit);
  if (score) meta.push(score);
  lines.push(meta.join(' · '));

  if (hit.tags && hit.tags.length) {
    lines.push(`Tags: ${hit.tags.map(t => `\`#${t}\``).join(' ')}`);
  }
  if (hit.relative_path) lines.push(`Arquivo: \`${hit.relative_path}\``);
  if (hit.doi) lines.push(`DOI: ${hit.doi}`);
  if (query) lines.push(`Consulta (${MODE_LABELS[mode] || mode}): _${query}_`);

  if (hit.warning) {
    lines.push('');
    lines.push(`> **Aviso:** ${hit.warning}`);
  }

  lines.push('');
  if (hit.context) {
    if (hit.context.section) {
      lines.push(`## ${hit.context.section}`);
      lines.push('');
    }
    if (hit.context.before) {
      lines.push(hit.context.before);
      lines.push('');
    }
    lines.push('### Trecho principal');
    lines.push('');
    lines.push(hit.text || '');
    if (hit.context.after) {
      lines.push('');
      lines.push('---');
      lines.push('');
      lines.push(hit.context.after);
    }
  } else {
    lines.push('## Trecho');
    lines.push('');
    lines.push(hit.text || '');
  }

  lines.push('');
  lines.push('---');
  lines.push(
    isNote
      ? '_Esta é uma nota pessoal (reflexão sua), não uma fonte publicada._'
      : '_Confira o PDF original antes de citar, especialmente em trechos vindos de OCR._',
  );
  return lines.join('\n');
}

function formatLocalDate(dateObj = new Date()) {
  const y = dateObj.getFullYear();
  const m = String(dateObj.getMonth() + 1).padStart(2, '0');
  const d = String(dateObj.getDate()).padStart(2, '0');
  return { iso: `${y}-${m}-${d}`, br: `${d}/${m}/${y}` };
}

function slugifyTitle(title) {
  return String(title || 'nota')
    .normalize('NFD')
    .replace(/[\u0300-\u036f]/g, '')
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, '-')
    .replace(/^-+|-+$/g, '')
    .slice(0, 64) || 'nota';
}

function buildNoteTemplate({ title, tags = [], date = new Date() }) {
  const cleanTitle = String(title || 'Nova nota').trim() || 'Nova nota';
  const cleanTags = [...new Set(
    (tags || [])
      .map(t => String(t).trim().replace(/^#+/, '').toLowerCase())
      .filter(Boolean),
  )];
  const { iso, br } = formatLocalDate(date);
  return [
    '---',
    `data: ${iso}`,
    `tags: [${cleanTags.join(', ')}]`,
    '---',
    '',
    `# ${cleanTitle}`,
    '',
    `_${br}_`,
    '',
    '',
  ].join('\n');
}

function formatWorkHover(work) {
  if (!work) return '';
  const meta = work.metadata || {};
  const lines = [];
  lines.push(`**${work.title || work.citation_key}**`);
  const details = [];
  if (work.year) details.push(String(work.year));
  const venue = meta.journal || meta.booktitle || meta.howpublished || work.entry_type;
  if (venue) details.push(venue);
  if (details.length) lines.push(details.join(' · '));
  if (meta.author) {
    lines.push(String(meta.author).replace(/\s+and\s+/g, ' · '));
  }
  const refs = [`\`@${work.citation_key}\``];
  if (work.doi) refs.push(`DOI: ${work.doi}`);
  lines.push(refs.join(' · '));
  return lines.join('\n\n');
}

function isFreeWritingPath(filePath) {
  if (!filePath) return false;
  const parts = String(filePath).split(/[\\/]+/).map(p => p.toLowerCase());
  return parts.includes('notas') || parts.includes('piloto');
}

function extractClaimCitationKeys(claim, fileName = '') {
  const seen = new Set();
  const keys = [];
  for (const occ of extractCitationOccurrences(String(claim || ''), fileName)) {
    const key = String(occ.key || '').trim();
    if (key && !seen.has(key)) {
      seen.add(key);
      keys.push(key);
    }
  }
  return keys;
}

function stripCitationsFromClaim(claim, fileName = '') {
  const source = String(claim || '').trim();
  if (!source) return '';
  const occs = extractCitationOccurrences(source, fileName);
  if (!occs.length) return source;
  const rawIntervals = occs
    .map(occ => [occ.groupStart, occ.groupEnd])
    .filter(([s, e]) => typeof s === 'number' && typeof e === 'number' && e > s)
    .sort((a, b) => a[0] - b[0] || a[1] - b[1]);
  if (!rawIntervals.length) return source;
  const merged = [rawIntervals[0].slice()];
  for (let i = 1; i < rawIntervals.length; i += 1) {
    const prev = merged[merged.length - 1];
    const [s, e] = rawIntervals[i];
    if (s <= prev[1]) {
      if (e > prev[1]) prev[1] = e;
    } else {
      merged.push([s, e]);
    }
  }
  let out = '';
  let cursor = 0;
  for (const [s, e] of merged) {
    out += source.slice(cursor, s);
    cursor = e;
  }
  out += source.slice(cursor);
  const cleaned = out
    .replace(/\s+/g, ' ')
    .replace(/\s+([,.;:?!)\]])/g, '$1')
    .trim();
  if (!/[\p{L}\p{N}]{3,}/u.test(cleaned)) {
    return source;
  }
  return cleaned;
}

function classifySearchStatus(response, results) {
  if (!response || !response.index_ready) return 'index_unavailable';
  if (!results.length) return 'no_support';
  if (response.insufficient_evidence) return 'insufficient_evidence';
  return 'evidence_found';
}

async function searchDocumentsWithFallback(client, { query, mode, citationKey = undefined, limit = 5 }) {
  let activeMode = mode || 'hybrid';
  let resp = await client.search({
    query,
    mode: activeMode,
    scope: 'documents',
    citationKey,
    limit,
  });
  let modeUsed = (resp && resp.mode) || activeMode;
  if ((!resp || !resp.index_ready) && activeMode !== 'hybrid') {
    resp = await client.search({
      query,
      mode: 'hybrid',
      scope: 'documents',
      citationKey,
      limit,
    });
    modeUsed = (resp && resp.mode) || 'hybrid';
  }
  return {
    response: resp || { index_ready: false, results: [] },
    modeUsed,
  };
}

async function verifyClaimWithClient(client, { claim, fileName = '', limit = 5 } = {}) {
  const cleanClaim = String(claim || '').trim();
  const citedKeys = extractClaimCitationKeys(cleanClaim, fileName);
  const query = stripCitationsFromClaim(cleanClaim, fileName);
  const health = typeof client.health === 'function'
    ? await client.health().catch(() => ({}))
    : {};
  const preferredMode = health && health.models && health.models.cross ? 'refined' : 'paragraphs';

  if (!citedKeys.length) {
    const { response, modeUsed } = await searchDocumentsWithFallback(client, {
      query,
      mode: preferredMode,
      citationKey: undefined,
      limit,
    });
    const results = Array.isArray(response.results) ? response.results : [];
    const status = classifySearchStatus(response, results);
    return {
      claim: cleanClaim,
      query,
      fileName,
      mode: modeUsed,
      citedKeys: [],
      checks: [],
      unscoped: {
        status,
        mode: modeUsed,
        indexReady: Boolean(response.index_ready),
        insufficientEvidence: Boolean(response.insufficient_evidence),
        warning: response.warning || null,
        results,
      },
      expanded: null,
    };
  }

  let worksByKey = null;
  if (typeof client.listWorks === 'function') {
    const worksResp = await client.listWorks();
    if (worksResp && Array.isArray(worksResp.works)) {
      worksByKey = new Map(worksResp.works.map(w => [w.citation_key, w]));
    }
  }

  let activeMode = preferredMode;
  const checks = [];
  for (const key of citedKeys) {
    if (worksByKey !== null && !worksByKey.has(key)) {
      checks.push({
        citationKey: key,
        work: null,
        status: 'unknown_key',
        noSupportReason: null,
        mode: activeMode,
        indexReady: null,
        insufficientEvidence: false,
        warning: null,
        results: [],
      });
      continue;
    }

    const work = worksByKey ? worksByKey.get(key) || null : null;
    if (work && typeof work.items_count === 'number' && work.items_count === 0) {
      checks.push({
        citationKey: key,
        work,
        status: 'no_support',
        noSupportReason: 'no_linked_documents',
        mode: activeMode,
        indexReady: true,
        insufficientEvidence: false,
        warning: null,
        results: [],
      });
      continue;
    }

    const { response, modeUsed } = await searchDocumentsWithFallback(client, {
      query,
      mode: activeMode,
      citationKey: key,
      limit,
    });
    if (response.index_ready && modeUsed !== activeMode) {
      activeMode = modeUsed;
    }
    const results = Array.isArray(response.results) ? response.results : [];
    const status = classifySearchStatus(response, results);
    checks.push({
      citationKey: key,
      work,
      status,
      noSupportReason: status === 'no_support' ? 'no_matching_passages' : null,
      mode: modeUsed,
      indexReady: Boolean(response.index_ready),
      insufficientEvidence: Boolean(response.insufficient_evidence),
      warning: response.warning || null,
      results,
    });
  }

  return {
    claim: cleanClaim,
    query,
    fileName,
    mode: activeMode,
    citedKeys,
    checks,
    unscoped: null,
    expanded: null,
  };
}

async function expandClaimVerification(client, report, { limit = 5 } = {}) {
  if (!report || !Array.isArray(report.citedKeys) || !report.citedKeys.length) {
    return report;
  }
  const citedSet = new Set(report.citedKeys);
  const citedItemIds = new Set();
  for (const ch of report.checks || []) {
    for (const hit of (ch && ch.results) || []) {
      if (hit && hit.item_id) citedItemIds.add(hit.item_id);
    }
  }
  const fetchLimit = Math.min(20, Math.max(limit * 2, limit + citedSet.size * 2));
  const { response, modeUsed } = await searchDocumentsWithFallback(client, {
    query: report.query || report.claim,
    mode: report.mode || 'hybrid',
    citationKey: undefined,
    limit: fetchLimit,
  });
  const rawResults = Array.isArray(response.results) ? response.results : [];
  const outsideAll = rawResults.filter(hit => (
    hit
    && (!hit.item_id || !citedItemIds.has(hit.item_id))
    && (!hit.citation_key || !citedSet.has(String(hit.citation_key).trim()))
  ));
  const excludedCitedCount = rawResults.length - outsideAll.length;
  const otherResults = outsideAll.slice(0, limit).map(hit => ({ ...hit, outside_scope: true }));
  const insufficientEvidence = Boolean(
    otherResults.length && (response.insufficient_evidence || otherResults[0].warning),
  );
  const status = !response.index_ready
    ? 'index_unavailable'
    : (!otherResults.length
      ? 'no_support'
      : (insufficientEvidence ? 'insufficient_evidence' : 'suggestions_found'));
  return {
    ...report,
    expanded: {
      requested: true,
      mode: modeUsed,
      indexReady: Boolean(response.index_ready),
      status,
      insufficientEvidence,
      warning: response.warning || null,
      excludedCitedCount,
      results: otherResults,
    },
  };
}

function checkStatusSummaryLabel(check) {
  switch (check.status) {
    case 'unknown_key':
      return 'chave desconhecida no acervo (não indica contradição)';
    case 'index_unavailable':
      return 'índice de PDFs indisponível (não indica apoio nem contradição)';
    case 'no_support':
      return check.noSupportReason === 'no_linked_documents'
        ? 'sem documento vinculado para consulta (não indica contradição)'
        : 'sem apoio encontrado nos trechos recuperados (não indica contradição)';
    case 'insufficient_evidence':
      return 'possível falta de apoio nos trechos recuperados (não equivale a contradição)';
    case 'evidence_found':
      return `${(check.results || []).length} trecho(s) recuperado(s) para conferência humana`;
    default:
      return check.status;
  }
}

function pushHitBlock(lines, heading, hit, { outsideScope = false } = {}) {
  const meta = [];
  if (outsideScope) meta.push('**Sugestão fora do escopo**');
  if (hit.citation_key) meta.push(`\`@${hit.citation_key}\``);
  else meta.push('sem chave bibliográfica');
  if (hit.page != null) meta.push(`p. ${hit.page}`);
  meta.push(hit.ocr ? 'OCR' : (hit.extraction_mode || 'texto'));
  const score = formatScore(hit);
  if (score) meta.push(score);
  lines.push(`### ${heading}`);
  lines.push(meta.join(' · '));
  if (hit.context && hit.context.section) {
    lines.push(`Seção: _${hit.context.section}_`);
  }
  lines.push('');
  lines.push(hit.text || '');
  lines.push('');
}

function normalizeClaimReport(input = {}) {
  if (Array.isArray(input.checks) || input.unscoped) {
    return {
      claim: input.claim || '',
      mode: input.mode || 'hybrid',
      citedKeys: Array.isArray(input.citedKeys) ? input.citedKeys : [],
      checks: Array.isArray(input.checks) ? input.checks : [],
      unscoped: input.unscoped || null,
      expanded: input.expanded || null,
    };
  }
  const response = input.response || {};
  const results = Array.isArray(response.results) ? response.results : [];
  const mode = input.mode || 'hybrid';
  const citationKey = String(input.citationKey || '').trim();
  const status = classifySearchStatus(response, results);
  if (citationKey) {
    return {
      claim: input.claim || '',
      mode,
      citedKeys: [citationKey],
      checks: [{
        citationKey,
        work: null,
        status,
        noSupportReason: status === 'no_support' ? 'no_matching_passages' : null,
        mode,
        indexReady: Boolean(response.index_ready),
        insufficientEvidence: Boolean(response.insufficient_evidence),
        warning: response.warning || null,
        results,
      }],
      unscoped: null,
      expanded: null,
    };
  }
  return {
    claim: input.claim || '',
    mode,
    citedKeys: [],
    checks: [],
    unscoped: {
      status,
      mode,
      indexReady: Boolean(response.index_ready),
      insufficientEvidence: Boolean(response.insufficient_evidence),
      warning: response.warning || null,
      results,
    },
    expanded: null,
  };
}

function formatClaimVerificationMarkdown(input = {}) {
  const report = normalizeClaimReport(input);
  const { claim, mode, citedKeys, checks, unscoped, expanded } = report;
  const lines = [];
  lines.push('# Conferência de afirmação');
  lines.push('');
  lines.push(`**Afirmação:** ${claim}`);
  const scopeLabel = citedKeys.length
    ? `${citedKeys.map(k => `\`@${k}\``).join(', ')} (somente obras citadas)`
    : 'todo o acervo (nenhuma chave citada na afirmação)';
  lines.push(`**Modo:** ${MODE_LABELS[mode] || mode} · **Escopo:** ${scopeLabel}`);
  lines.push('');

  const hasAnyResults = checks.some(c => (c.results || []).length > 0)
    || Boolean(unscoped && (unscoped.results || []).length > 0)
    || Boolean(expanded && (expanded.results || []).length > 0);

  if (checks.length > 1) {
    lines.push('## Resumo por chave citada');
    for (const check of checks) {
      lines.push(`- \`@${check.citationKey}\`: ${checkStatusSummaryLabel(check)}`);
    }
    lines.push('');
  }

  if (hasAnyResults) {
    lines.push('_Nota: a busca localiza trechos relacionados, mas não julga automaticamente se há apoio ou contradição explícita. Confira cada passagem abaixo._');
    lines.push('');
    lines.push('## Checklist rápido');
    lines.push('- [ ] O trecho sustenta diretamente a afirmação ou apenas trata de tema vizinho (falta de apoio)?');
    lines.push('- [ ] Há algum resultado ou limite que contradiga explicitamente a afirmação?');
    lines.push('- [ ] Escopo, métrica, unidade e condição experimental coincidem com a fonte?');
    lines.push('');
  }

  if (citedKeys.length > 0) {
    if (checks.length > 1) {
      lines.push('## Conferência por obra citada');
      lines.push('');
    }
    checks.forEach((check, idx) => {
      const workTitle = check.work && check.work.title ? ` — ${check.work.title}` : '';
      lines.push(`### ${idx + 1}. \`@${check.citationKey}\`${workTitle}`);
      lines.push('');
      const results = check.results || [];
      if (check.status === 'unknown_key') {
        lines.push(`> **Chave desconhecida:** \`@${check.citationKey}\` não está cadastrada no acervo. A busca não foi ampliada automaticamente para outras obras. Ausência da obra no acervo **não** significa contradição explícita.`);
        lines.push('');
        return;
      }
      if (check.status === 'index_unavailable') {
        lines.push(`> **Índice indisponível:** o índice de PDFs ainda não está pronto para este modo. Não foi possível consultar \`@${check.citationKey}\` — isso **não** indica apoio nem contradição explícita.`);
        lines.push('');
        return;
      }
      if (check.status === 'no_support') {
        if (check.noSupportReason === 'no_linked_documents') {
          lines.push(`> **Sem apoio encontrado em \`@${check.citationKey}\`:** a obra está cadastrada, mas não possui documento (PDF) vinculado para consulta. Isso **não** significa contradição explícita.`);
        } else {
          lines.push(`> **Sem apoio encontrado em \`@${check.citationKey}\`:** nenhum trecho relevante foi recuperado nesta obra. Isso **não** significa contradição explícita — pode indicar ausência de evidência nesta fonte, PDF ainda não indexado ou necessidade de reformular a consulta.`);
        }
        lines.push('');
        return;
      }
      if (check.status === 'insufficient_evidence') {
        const warnText = check.warning || 'Possível evidência insuficiente.';
        lines.push(`> **Possível falta de apoio:** ${warnText} Falta de apoio nos trechos recuperados **não** equivale a contradição explícita.`);
        lines.push('');
      }
      results.forEach((hit, hitIdx) => {
        pushHitBlock(lines, `${idx + 1}.${hitIdx + 1} ${hit.title || 'Sem título'}`, hit);
      });
    });

    if (!expanded) {
      lines.push('> **Escopo respeitado:** apenas as chaves citadas foram consultadas (nenhuma busca automática em outras obras foi executada). Para buscar sugestões fora do escopo citado, use **"Ampliar para outras obras"** (notificação, CodeLens no topo ou comando `Repertório: Ampliar última conferência de afirmação para outras obras`).');
      lines.push('');
    } else {
      lines.push('---');
      lines.push('');
      lines.push('## Sugestões em outras obras (fora do escopo citado)');
      lines.push('');
      lines.push('> **Ampliação solicitada:** os resultados abaixo vêm de **outras obras do acervo** (fora do escopo das chaves citadas). Trate-os apenas como sugestões adicionais para conferência humana.');
      lines.push('');
      const expResults = expanded.results || [];
      if (expanded.status === 'index_unavailable') {
        lines.push('> **Índice indisponível:** o índice de PDFs ainda não está pronto para ampliar a busca para outras obras. Isso **não** indica apoio nem contradição explícita.');
        lines.push('');
      } else if (expanded.status === 'no_support') {
        lines.push('> **Sem apoio encontrado em outras obras:** nenhum trecho adicional relevante foi recuperado fora das chaves citadas. Isso **não** significa contradição explícita.');
        lines.push('');
      } else {
        if (expanded.insufficientEvidence) {
          const warnText = expanded.warning || 'Possível evidência insuficiente.';
          lines.push(`> **Possível falta de apoio nas sugestões:** ${warnText} Falta de apoio nos trechos recuperados **não** equivale a contradição explícita.`);
          lines.push('');
        }
        expResults.forEach((hit, expIdx) => {
          pushHitBlock(lines, `Sugestão ${expIdx + 1} (fora do escopo): ${hit.title || 'Sem título'}`, hit, { outsideScope: true });
        });
      }
    }

    return lines.join('\n').trimEnd();
  }

  const u = unscoped || { status: 'no_support', results: [] };
  const uResults = u.results || [];
  if (u.status === 'index_unavailable') {
    lines.push('> **Índice indisponível:** o índice de PDFs ainda não está pronto para este modo. Isso **não** indica apoio nem contradição explícita.');
    return lines.join('\n');
  }
  if (u.status === 'no_support') {
    lines.push('> **Sem apoio encontrado:** nenhum trecho relevante foi recuperado. Isso **não** significa contradição explícita — pode indicar ausência de evidência no acervo ou necessidade de reformular a consulta.');
    return lines.join('\n');
  }
  if (u.status === 'insufficient_evidence') {
    const warnText = u.warning || 'Possível evidência insuficiente.';
    lines.push(`> **Possível falta de apoio:** ${warnText} Falta de apoio nos trechos recuperados **não** equivale a contradição explícita.`);
    lines.push('');
  }
  lines.push('## Evidências recuperadas');
  lines.push('');
  uResults.forEach((hit, idx) => {
    pushHitBlock(lines, `${idx + 1}. ${hit.title || 'Sem título'}`, hit);
  });

  return lines.join('\n').trimEnd();
}

const rules = [
  [/sempre|nunca|sem exceção|todos os casos/giu, 'Qual é o domínio da afirmação? Tente um contraexemplo.'],
  [/obviamente|claramente|é evidente que|comprov[aá]m?|prova que/giu, 'Qual observação sustenta essa certeza?'],
  [/melhor(?:a|ou|es)?|mais eficiente|superior|significativamente/giu, 'Informe comparação, métrica, magnitude e incerteza aplicável.'],
  [/estudos mostram|a literatura (?:indica|mostra)|segundo pesquisas/giu, 'Identifique o trabalho, a evidência e o contexto.'],
];

module.exports = {
  MODE_LABELS,
  formatCitation,
  formatScore,
  formatEvidenceMarkdown,
  formatWorkHover,
  formatClaimVerificationMarkdown,
  extractClaimCitationKeys,
  stripCitationsFromClaim,
  verifyClaimWithClient,
  expandClaimVerification,
  formatLocalDate,
  slugifyTitle,
  buildNoteTemplate,
  isFreeWritingPath,
  rules,
};
