'use strict';

const path = require('path');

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

function formatClaimVerificationMarkdown({ claim, citationKey = '', response = {}, mode = 'hybrid' }) {
  const lines = [];
  lines.push('# Conferência de afirmação');
  lines.push('');
  lines.push(`**Afirmação:** ${claim}`);
  lines.push(`**Modo:** ${MODE_LABELS[mode] || mode}${citationKey ? ` · **Escopo:** \`@${citationKey}\`` : ' · **Escopo:** todo o acervo'}`);
  lines.push('');

  const results = response.results || [];
  if (!response.index_ready) {
    lines.push('> **Índice indisponível:** o índice de PDFs ainda não está pronto para este modo.');
    return lines.join('\n');
  }
  if (!results.length) {
    lines.push('> **Sem apoio encontrado:** nenhum trecho relevante foi recuperado. Isso **não** significa contradição explícita — pode indicar ausência de evidência no acervo ou necessidade de reformular a consulta.');
    return lines.join('\n');
  }
  if (response.insufficient_evidence && response.warning) {
    lines.push(`> **Possível falta de apoio:** ${response.warning} Falta de apoio nos trechos recuperados **não** equivale a contradição explícita.`);
    lines.push('');
  } else {
    lines.push('_Nota: a busca localiza trechos relacionados, mas não julga automaticamente se há apoio ou contradição explícita. Confira cada passagem abaixo._');
    lines.push('');
  }

  lines.push('## Checklist rápido');
  lines.push('- [ ] O trecho sustenta diretamente a afirmação ou apenas trata de tema vizinho (falta de apoio)?');
  lines.push('- [ ] Há algum resultado ou limite que contradiga explicitamente a afirmação?');
  lines.push('- [ ] Escopo, métrica, unidade e condição experimental coincidem com a fonte?');
  lines.push('');
  lines.push('## Evidências recuperadas');
  lines.push('');

  results.forEach((hit, idx) => {
    const meta = [];
    if (hit.citation_key) meta.push(`\`@${hit.citation_key}\``);
    if (hit.page != null) meta.push(`p. ${hit.page}`);
    meta.push(hit.ocr ? 'OCR' : (hit.extraction_mode || 'texto'));
    const score = formatScore(hit);
    if (score) meta.push(score);
    lines.push(`### ${idx + 1}. ${hit.title || 'Sem título'}`);
    lines.push(meta.join(' · '));
    if (hit.context && hit.context.section) {
      lines.push(`Seção: _${hit.context.section}_`);
    }
    lines.push('');
    lines.push(hit.text || '');
    lines.push('');
  });

  return lines.join('\n');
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
  formatLocalDate,
  slugifyTitle,
  buildNoteTemplate,
  isFreeWritingPath,
  rules,
};
