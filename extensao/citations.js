'use strict';

const path = require('path');
const { pathToFileURL } = require('url');

const UNCERTAINTY_WARNINGS = {
  source_archived: 'A fonte vinculada foi arquivada no acervo. Confira ou revincule este trecho.',
  source_revision_changed: 'A obra possui uma revisão mais recente no acervo do que a revisão vinculada a esta citação.',
  duplicate_context: 'Mais de uma ocorrência desta chave tem contexto quase idêntico; vínculo marcado como incerto.',
  ambiguous: 'Não foi possível distinguir com segurança qual passagem vinculada corresponde a esta ocorrência.',
  context_changed: 'O texto ao redor desta citação mudou significativamente desde o vínculo original.',
};

function normalizeDocPath(filePath) {
  const raw = String(filePath || '').normalize('NFC').trim();
  if (!raw) return '';
  const converted = raw.replace(/\\/g, '/');
  const hasUnc = converted.length >= 3 && converted.startsWith('//') && converted[2] !== '/';
  let collapsed = converted.replace(/\/+/g, '/');
  if (hasUnc && !collapsed.startsWith('//')) collapsed = '/' + collapsed;
  if (collapsed.length > 1 && !(collapsed.length === 3 && collapsed.slice(1, 3) === ':/') && collapsed !== '//') {
    collapsed = collapsed.replace(/\/+$/, '');
    if (hasUnc && !collapsed.startsWith('//')) collapsed = '/' + collapsed;
  }
  return collapsed;
}

function docPathKey(filePath) {
  return normalizeDocPath(filePath).toLowerCase();
}

function maskSpan(chars, start, end) {
  for (let i = start; i < end && i < chars.length; i += 1) {
    if (chars[i] !== '\n' && chars[i] !== '\r') chars[i] = ' ';
  }
}

function maskRegex(chars, source, regex) {
  regex.lastIndex = 0;
  let m;
  while ((m = regex.exec(source)) !== null) {
    maskSpan(chars, m.index, m.index + m[0].length);
  }
}

function maskForCitations(text, fileName = '') {
  const ext = path.extname(fileName).toLowerCase();
  const chars = text.split('');

  maskRegex(chars, text, /```[\s\S]*?```/g);
  if (ext !== '.tex') {
    maskRegex(chars, chars.join(''), /`[^`\r\n]+`/g);
  }

  if (ext === '.md' || !ext) {
    maskRegex(chars, chars.join(''), /<!--[\s\S]*?-->/g);
  }
  if (ext === '.typ' || !ext) {
    maskRegex(chars, chars.join(''), /\/\*[\s\S]*?\*\//g);
    const cur = chars.join('');
    const lineCommentRe = /(^|[^:])\/\/[^\r\n]*/gm;
    let m;
    while ((m = lineCommentRe.exec(cur)) !== null) {
      const start = m.index + m[1].length;
      maskSpan(chars, start, m.index + m[0].length);
    }
  }
  if (ext === '.tex' || !ext) {
    const cur = chars.join('');
    const texCommentRe = /(^|[^\\])%[^\r\n]*/gm;
    let m;
    while ((m = texCommentRe.exec(cur)) !== null) {
      maskSpan(chars, m.index + m[1].length, m.index + m[0].length);
    }
  }

  maskRegex(chars, chars.join(''), /https?:\/\/[^\s)\]"'>]+/g);
  return chars.join('');
}

function findSentenceBoundsAround(text, startOffset, endOffset) {
  let start = Math.max(0, Math.min(startOffset, text.length));
  while (start > 0) {
    const ch = text[start - 1];
    if ((ch === '.' || ch === '!' || ch === '?') && /\s/.test(text[start] || '')) break;
    if (ch === '\n' && text[start - 2] === '\n') break;
    if (ch === '\n' && text[start - 2] === '\r' && text[start - 3] === '\n') break;
    start -= 1;
  }
  let end = Math.max(start, Math.min(endOffset, text.length));
  while (end < text.length) {
    const ch = text[end];
    if ((ch === '.' || ch === '!' || ch === '?') && (end + 1 === text.length || /\s/.test(text[end + 1]))) {
      end += 1;
      break;
    }
    if (ch === '\n' && text[end + 1] === '\n') break;
    if (ch === '\r' && text[end + 1] === '\n' && text[end + 2] === '\r' && text[end + 3] === '\n') break;
    end += 1;
  }
  while (start < end && /\s/.test(text[start])) start += 1;
  while (end > start && /\s/.test(text[end - 1])) end -= 1;
  return { start, end };
}

function collapseWs(s) {
  return String(s || '').replace(/\s+/g, ' ').trim();
}

function computeAnchorTexts(rawText, groupStart, groupEnd) {
  const prefixRaw = rawText.slice(Math.max(0, groupStart - 160), groupStart);
  const prefix = collapseWs(prefixRaw).slice(-120);
  const suffixRaw = rawText.slice(groupEnd, Math.min(rawText.length, groupEnd + 160));
  const suffix = collapseWs(suffixRaw).slice(0, 120);
  const bounds = findSentenceBoundsAround(rawText, groupStart, groupEnd);
  const before = rawText.slice(bounds.start, Math.max(bounds.start, groupStart));
  const after = rawText.slice(Math.min(bounds.end, groupEnd), bounds.end);
  const sentence = collapseWs(`${before} ${after}`);
  return { prefix, suffix, sentence };
}

function overlaps(ranges, start, end) {
  return ranges.some(r => start < r.end && end > r.start);
}

function extractCitationOccurrences(text, fileName = '') {
  const source = String(text || '');
  if (!source) return [];
  const masked = maskForCitations(source, fileName);
  const raw = [];
  const claimedRanges = [];

  const ext = path.extname(fileName).toLowerCase();

  // 1) Pandoc/Markdown bracket groups: [@key1; @key2, p. 3] (apenas Markdown/genérico, não Typst)
  if (ext === '.md' || !ext) {
    const bracketRe = /\[([^\]\r\n]*@[a-zA-Z0-9_.:-]+[^\]\r\n]*)\]/g;
    let bm;
    while ((bm = bracketRe.exec(masked)) !== null) {
      const inner = bm[1];
      const innerStart = bm.index + 1;
      const keyRe = /(^|[\s,;\-(])@([a-zA-Z0-9_.:-]+)/g;
      let km;
      let foundInBracket = false;
      while ((km = keyRe.exec(inner)) !== null) {
        const lead = km[1];
        const rawKey = km[2];
        const cleanKey = rawKey.replace(/[.:]+$/, '');
        if (!cleanKey) continue;
        foundInBracket = true;
        const atOffset = innerStart + km.index + lead.length;
        raw.push({
          key: cleanKey,
          keyStart: atOffset + 1,
          keyEnd: atOffset + 1 + cleanKey.length,
          hoverStart: atOffset,
          hoverEnd: atOffset + 1 + cleanKey.length,
          groupStart: bm.index,
          groupEnd: bm.index + bm[0].length,
        });
      }
      if (foundInBracket) {
        claimedRanges.push({ start: bm.index, end: bm.index + bm[0].length });
      }
    }
  }

  // 2) LaTeX citations: \cite[...]{k1, k2}, \citep, \citet, \parencite, \textcite, \autocite, \footcite
  const latexRe = /\\(?:cite|citep|citet|parencite|textcite|autocite|footcite)\*?(?:\[[^\]\r\n]*\]){0,2}\{([^}\r\n]+)\}/g;
  let lm;
  while ((lm = latexRe.exec(masked)) !== null) {
    if (overlaps(claimedRanges, lm.index, lm.index + lm[0].length)) continue;
    const fullMatch = lm[0];
    const inner = lm[1];
    const braceIdx = fullMatch.lastIndexOf('{');
    const innerStart = lm.index + braceIdx + 1;
    let cursor = 0;
    let foundInLatex = false;
    for (const part of inner.split(',')) {
      const trimmed = part.trim();
      if (trimmed) {
        foundInLatex = true;
        const rel = part.indexOf(trimmed);
        const start = innerStart + cursor + rel;
        raw.push({
          key: trimmed,
          keyStart: start,
          keyEnd: start + trimmed.length,
          hoverStart: start,
          hoverEnd: start + trimmed.length,
          groupStart: lm.index,
          groupEnd: lm.index + fullMatch.length,
        });
      }
      cursor += part.length + 1;
    }
    if (foundInLatex) {
      claimedRanges.push({ start: lm.index, end: lm.index + fullMatch.length });
    }
  }

  // 3) Bare @key (Markdown / Typst)
  const bareRe = /(^|[^\w\\+])@([a-zA-Z0-9_.:-]+)/g;
  let sm;
  while ((sm = bareRe.exec(masked)) !== null) {
    const lead = sm[1];
    const rawKey = sm[2];
    const cleanKey = rawKey.replace(/[.:]+$/, '');
    if (!cleanKey) continue;
    const atOffset = sm.index + lead.length;
    const endOffset = atOffset + 1 + cleanKey.length;
    if (overlaps(claimedRanges, atOffset, endOffset)) continue;
    raw.push({
      key: cleanKey,
      keyStart: atOffset + 1,
      keyEnd: endOffset,
      hoverStart: atOffset,
      hoverEnd: endOffset,
      groupStart: atOffset,
      groupEnd: endOffset,
    });
  }

  raw.sort((a, b) => a.keyStart - b.keyStart || a.keyEnd - b.keyEnd);
  const perKeyCount = new Map();
  return raw.map(item => {
    const occIdx = perKeyCount.get(item.key) || 0;
    perKeyCount.set(item.key, occIdx + 1);
    const { prefix, suffix, sentence } = computeAnchorTexts(source, item.groupStart, item.groupEnd);
    return {
      ...item,
      occurrenceIndex: occIdx,
      prefix,
      suffix,
      sentence,
      offset: item.keyStart,
    };
  });
}

function findCitationAtOffset(text, fileName, offset) {
  const occurrences = extractCitationOccurrences(text, fileName);
  const pos = Number(offset);
  return occurrences.find(o => pos >= o.hoverStart && pos <= o.hoverEnd) || null;
}

function buildCitationAnchor(text, fileName, offset, expectedKey = '') {
  const occurrences = extractCitationOccurrences(text, fileName);
  const cleanKey = String(expectedKey || '').trim();
  const candidates = cleanKey ? occurrences.filter(o => o.key === cleanKey) : occurrences;
  if (!candidates.length) {
    return { prefix: '', suffix: '', sentence: '', offset: Math.max(0, Number(offset) || 0), occurrence: 0 };
  }
  const pos = Number(offset) || 0;
  let chosen = candidates.find(o => pos >= o.groupStart && pos <= o.groupEnd)
    || candidates.find(o => pos >= o.hoverStart && pos <= o.hoverEnd);
  if (!chosen) {
    chosen = candidates.reduce((best, cur) => (
      Math.abs(cur.offset - pos) < Math.abs(best.offset - pos) ? cur : best
    ), candidates[0]);
  }
  return {
    prefix: chosen.prefix,
    suffix: chosen.suffix,
    sentence: chosen.sentence,
    offset: chosen.offset,
    occurrence: chosen.occurrenceIndex,
  };
}

function normalizeForSim(text) {
  return String(text || '')
    .normalize('NFD')
    .replace(/[\u0300-\u036f]/g, '')
    .toLowerCase()
    .replace(/\s+/g, ' ')
    .trim();
}

function diceSets(setA, setB) {
  if (!setA.size && !setB.size) return 0;
  if (!setA.size || !setB.size) return 0;
  let inter = 0;
  for (const item of setA) {
    if (setB.has(item)) inter += 1;
  }
  return (2 * inter) / (setA.size + setB.size);
}

function tokenSet(normText) {
  return new Set(normText.match(/[\p{L}\p{N}]+/gu) || []);
}

function ngramSet(normText, n = 3) {
  const compact = normText.replace(/\s+/g, ' ');
  const out = new Set();
  if (!compact) return out;
  if (compact.length < n) {
    out.add(compact);
    return out;
  }
  for (let i = 0; i <= compact.length - n; i += 1) {
    out.add(compact.slice(i, i + n));
  }
  return out;
}

function pairSimilarity(a, b) {
  const na = normalizeForSim(a);
  const nb = normalizeForSim(b);
  if (!na && !nb) return 0;
  if (!na || !nb) return 0;
  return 0.5 * diceSets(tokenSet(na), tokenSet(nb)) + 0.5 * diceSets(ngramSet(na, 3), ngramSet(nb, 3));
}

function computeTextSimilarity(occ, anchor) {
  const aPrefix = normalizeForSim(anchor && anchor.prefix);
  const aSentence = normalizeForSim(anchor && anchor.sentence);
  const aSuffix = normalizeForSim(anchor && anchor.suffix);

  let weightedSum = 0;
  let totalWeight = 0;

  if (aPrefix) {
    const oPrefixFull = normalizeForSim(occ.prefix);
    const tailLen = Math.min(oPrefixFull.length, aPrefix.length);
    const oPrefix = tailLen > 0 ? oPrefixFull.slice(-tailLen) : '';
    let score = pairSimilarity(oPrefix, aPrefix);
    const exactCheckLen = Math.min(oPrefix.length, aPrefix.length);
    if (exactCheckLen >= 10 && oPrefix.slice(-exactCheckLen) === aPrefix.slice(-exactCheckLen)) {
      score = Math.min(1, score + 0.15);
    }
    weightedSum += 0.50 * score;
    totalWeight += 0.50;
  }

  if (aSentence) {
    const score = pairSimilarity(occ.sentence, aSentence);
    weightedSum += 0.35 * score;
    totalWeight += 0.35;
  }

  if (aSuffix) {
    const oSuffixFull = normalizeForSim(occ.suffix);
    const headLen = Math.min(oSuffixFull.length, aSuffix.length);
    const oSuffix = headLen > 0 ? oSuffixFull.slice(0, headLen) : '';
    const score = pairSimilarity(oSuffix, aSuffix);
    weightedSum += 0.15 * score;
    totalWeight += 0.15;
  }

  if (totalWeight === 0) return 0;
  return weightedSum / totalWeight;
}

function hungarianMaxWeight(weights) {
  const m = weights.length;
  const n = m ? weights[0].length : 0;
  if (!m || !n) return [];
  const dim = Math.max(m, n);
  let maxW = 0;
  for (let i = 0; i < m; i += 1) {
    for (let j = 0; j < n; j += 1) {
      if (weights[i][j] > maxW) maxW = weights[i][j];
    }
  }
  const cost = Array.from({ length: dim + 1 }, (_, i) => Array.from({ length: dim + 1 }, (_, j) => {
    if (i === 0 || j === 0) return 0;
    const w = (i - 1 < m && j - 1 < n) ? weights[i - 1][j - 1] : 0;
    return maxW - w;
  }));

  const u = new Array(dim + 1).fill(0);
  const v = new Array(dim + 1).fill(0);
  const p = new Array(dim + 1).fill(0);
  const way = new Array(dim + 1).fill(0);

  for (let i = 1; i <= dim; i += 1) {
    p[0] = i;
    let j0 = 0;
    const minv = new Array(dim + 1).fill(Infinity);
    const used = new Array(dim + 1).fill(false);
    do {
      used[j0] = true;
      const i0 = p[j0];
      let delta = Infinity;
      let j1 = 0;
      for (let j = 1; j <= dim; j += 1) {
        if (used[j]) continue;
        const cur = cost[i0][j] - u[i0] - v[j];
        if (cur < minv[j]) {
          minv[j] = cur;
          way[j] = j0;
        }
        if (minv[j] < delta) {
          delta = minv[j];
          j1 = j;
        }
      }
      for (let j = 0; j <= dim; j += 1) {
        if (used[j]) {
          u[p[j]] += delta;
          v[j] -= delta;
        } else {
          minv[j] -= delta;
        }
      }
      j0 = j1;
    } while (p[j0] !== 0);
    do {
      const j1 = way[j0];
      p[j0] = p[j1];
      j0 = j1;
    } while (j0 !== 0);
  }

  const assignment = new Array(m).fill(-1);
  for (let j = 1; j <= dim; j += 1) {
    const i = p[j];
    if (i >= 1 && i <= m && j >= 1 && j <= n) {
      assignment[i - 1] = j - 1;
    }
  }
  return assignment;
}

function makeUnlinked(occurrence) {
  return {
    occurrence,
    status: 'unlinked',
    uncertain: false,
    reason: null,
    warning: null,
    confidence: 0,
    record: null,
    candidates: [],
  };
}

function resolveDocumentCitations(text, fileName = '', storedRecords = []) {
  const occurrences = extractCitationOccurrences(text, fileName);
  const byKeyOffset = new Map();
  const resolved = occurrences.map(makeUnlinked);

  const occIndicesByKey = new Map();
  occurrences.forEach((occ, idx) => {
    if (!occIndicesByKey.has(occ.key)) occIndicesByKey.set(occ.key, []);
    occIndicesByKey.get(occ.key).push(idx);
  });

  const recsByKey = new Map();
  for (const rec of storedRecords || []) {
    if (!rec || !rec.citation_key) continue;
    if (!recsByKey.has(rec.citation_key)) recsByKey.set(rec.citation_key, []);
    recsByKey.get(rec.citation_key).push(rec);
  }

  for (const [key, occIdxs] of occIndicesByKey.entries()) {
    const recs = recsByKey.get(key) || [];
    if (!recs.length) continue;

    const m = occIdxs.length;
    const n = recs.length;
    const textSims = Array.from({ length: m }, (_, i) => {
      const occ = occurrences[occIdxs[i]];
      return Array.from({ length: n }, (_, j) => computeTextSimilarity(occ, recs[j].anchor || {}));
    });
    const weights = Array.from({ length: m }, (_, i) => {
      const occ = occurrences[occIdxs[i]];
      return Array.from({ length: n }, (_, j) => {
        const anchorOffset = (recs[j].anchor && typeof recs[j].anchor.offset === 'number')
          ? recs[j].anchor.offset
          : 0;
        const posBonus = Math.max(0, 1 - Math.abs(occ.offset - anchorOffset) / 500) * 0.08;
        return textSims[i][j] + posBonus;
      });
    });

    const assignment = hungarianMaxWeight(weights);
    const assignedSim = new Array(m).fill(0);
    const accepted = new Array(m).fill(-1);

    for (let i = 0; i < m; i += 1) {
      const j = assignment[i];
      if (j < 0) continue;
      const s = textSims[i][j];
      const allow = s >= 0.20 || (m === 1 && n === 1) || (m === 1 && n >= 2);
      if (allow) {
        accepted[i] = j;
        assignedSim[i] = s;
      }
    }

    // Track duplicate contexts per assigned record
    const duplicateFlags = new Array(m).fill(false);
    const duplicateFallback = new Map();
    for (let i = 0; i < m; i += 1) {
      const j = accepted[i];
      if (j < 0) continue;
      const s = textSims[i][j];
      for (let p = 0; p < m; p += 1) {
        if (p === i) continue;
        const simToRec = textSims[p][j];
        if (simToRec >= 0.55 && simToRec >= s - 0.08) {
          const pAssigned = accepted[p];
          const pOwnSim = pAssigned >= 0 ? textSims[p][pAssigned] : -1;
          const hasStrictlyBetterOwn = pAssigned >= 0 && pAssigned !== j && pOwnSim > simToRec + 0.08;
          if (!hasStrictlyBetterOwn) {
            duplicateFlags[i] = true;
            duplicateFlags[p] = true;
            if (accepted[p] < 0) {
              const prev = duplicateFallback.get(p);
              if (prev === undefined || simToRec > prev.sim) {
                duplicateFallback.set(p, { j, sim: simToRec });
              }
            }
          }
        }
      }
    }

    for (let i = 0; i < m; i += 1) {
      const globalIdx = occIdxs[i];
      const occ = occurrences[globalIdx];
      let j = accepted[i];
      const fromDupFallback = j < 0 && duplicateFallback.has(i);
      if (fromDupFallback) j = duplicateFallback.get(i).j;
      if (j < 0) continue;

      const record = recs[j];
      const s = textSims[i][j];
      const candidates = recs
        .map((r, idx) => ({ record: r, similarity: Number(textSims[i][idx].toFixed(4)) }))
        .sort((a, b) => b.similarity - a.similarity);

      let reason = null;
      if (record.source_archived === true) {
        reason = 'source_archived';
      } else if (
        record.source_current_revision != null
        && record.source_revision != null
        && record.source_current_revision !== record.source_revision
      ) {
        reason = 'source_revision_changed';
      } else if (duplicateFlags[i] || fromDupFallback) {
        reason = 'duplicate_context';
      } else if (
        recs.some((_, k) => k !== j && textSims[i][k] >= s - 0.12 && textSims[i][k] >= 0.35)
        || (s < 0.55 && n > 1)
      ) {
        reason = 'ambiguous';
      } else if (s < 0.55) {
        reason = 'context_changed';
      }

      const uncertain = Boolean(reason);
      resolved[globalIdx] = {
        occurrence: occ,
        status: uncertain ? 'uncertain' : 'linked',
        uncertain,
        reason,
        warning: reason ? UNCERTAINTY_WARNINGS[reason] : null,
        confidence: Number(s.toFixed(4)),
        record,
        candidates,
      };
    }
  }

  for (const item of resolved) {
    byKeyOffset.set(`${item.occurrence.key}:${item.occurrence.offset}`, item);
  }
  return { occurrences: resolved, byKeyOffset };
}

function buildPdfPageOpenTarget({ mode, baseUrl, itemId, revision, page, localFilePath }) {
  const pageNum = (typeof page === 'number' && Number.isInteger(page) && page >= 1) ? page : null;
  const hash = pageNum ? `#page=${pageNum}` : '';
  if (mode === 'local' && baseUrl && itemId && revision != null) {
    const cleanBase = String(baseUrl).replace(/\/+$/, '');
    return {
      kind: 'http',
      url: `${cleanBase}/v1/items/${encodeURIComponent(itemId)}/versions/${encodeURIComponent(revision)}/content${hash}`,
      page: pageNum,
    };
  }
  if (localFilePath) {
    return {
      kind: 'file',
      url: `${pathToFileURL(localFilePath).href}${hash}`,
      filePath: localFilePath,
      page: pageNum,
    };
  }
  return null;
}

function formatWorkSection(work, fallbackKey = '') {
  if (!work) return fallbackKey ? `\`@${fallbackKey}\`` : '';
  const meta = work.metadata || {};
  const lines = [];
  lines.push(`**${work.title || work.citation_key}**`);
  const details = [];
  if (work.year) details.push(String(work.year));
  const venue = meta.journal || meta.booktitle || meta.howpublished || work.entry_type;
  if (venue) details.push(venue);
  if (details.length) lines.push(details.join(' · '));
  if (meta.author) lines.push(String(meta.author).replace(/\s+and\s+/g, ' · '));
  const refs = [`\`@${work.citation_key}\``];
  if (work.doi) refs.push(`DOI: ${work.doi}`);
  lines.push(refs.join(' · '));
  return lines.join('\n\n');
}

function truncateText(text, maxLen) {
  const clean = collapseWs(text);
  if (clean.length <= maxLen) return clean;
  return `${clean.slice(0, maxLen - 1).trimEnd()}…`;
}

function formatCitationHoverParts({ work, match, commandUris = {} }) {
  const lines = [];
  const key = (match && match.occurrence && match.occurrence.key) || (work && work.citation_key) || '';
  const workBlock = formatWorkSection(work, key);
  if (workBlock) lines.push(workBlock);

  const rec = match && match.record ? match.record : null;
  if (match && match.uncertain && match.warning) {
    lines.push(`> **Vínculo incerto:** ${match.warning}`);
  }

  if (rec) {
    const isNote = rec.source_kind === 'note';
    const meta = [isNote ? '**Nota vinculada**' : '**Trecho vinculado**'];
    if (rec.source_revision != null) meta.push(`v${rec.source_revision}`);
    if (!isNote && rec.page != null) meta.push(`p. ${rec.page} (física no PDF)`);
    if (!isNote) meta.push(rec.ocr ? 'OCR' : (rec.extraction_mode || 'texto'));
    if (rec.context && rec.context.section) meta.push(`_${rec.context.section}_`);
    lines.push('---');
    lines.push(meta.join(' · '));

    const quoted = truncateText(rec.excerpt, 480)
      .split(/\r?\n/)
      .map(l => `> ${l}`)
      .join('\n');
    lines.push(quoted);

    if (rec.context && (rec.context.before || rec.context.after)) {
      const ctxParts = [];
      if (rec.context.before) ctxParts.push(`Antes: _${truncateText(rec.context.before, 160)}_`);
      if (rec.context.after) ctxParts.push(`Depois: _${truncateText(rec.context.after, 160)}_`);
      lines.push(ctxParts.join('\n\n'));
    }

    if (rec.ocr) {
      lines.push('_Origem OCR: confira o PDF original antes de citar literalmente._');
    }
  } else if (match && match.status === 'unlinked') {
    lines.push('---\n_Nenhum trecho vinculado a esta ocorrência ainda._');
  }

  const actions = [];
  if (rec && rec.source_kind !== 'note' && commandUris.openPdf) {
    const label = rec.page != null ? `Abrir PDF na p. ${rec.page}` : 'Abrir PDF vinculado';
    actions.push(`[${label}](${commandUris.openPdf})`);
  } else if (rec && rec.source_kind === 'note' && commandUris.openPdf) {
    actions.push(`[Abrir nota vinculada](${commandUris.openPdf})`);
  }
  if (rec && commandUris.preview) {
    actions.push(`[Ver trecho completo](${commandUris.preview})`);
  }
  if (commandUris.rebind) {
    const rebindLabel = rec ? 'Reconfirmar / revincular trecho' : 'Vincular trecho';
    actions.push(`[${rebindLabel}](${commandUris.rebind})`);
  }

  return {
    contentMarkdown: lines.join('\n\n'),
    actionsMarkdown: actions.join('  ·  '),
  };
}

module.exports = {
  UNCERTAINTY_WARNINGS,
  normalizeDocPath,
  docPathKey,
  maskForCitations,
  extractCitationOccurrences,
  findCitationAtOffset,
  buildCitationAnchor,
  computeTextSimilarity,
  resolveDocumentCitations,
  buildPdfPageOpenTarget,
  formatCitationHoverParts,
};
