'use strict';

const path = require('path');

const blank = s => s.replace(/[^\r\n]/g, ' ');

const UNIVERSAL_ACRONYMS = new Set([
  'PDF', 'HTTP', 'HTTPS', 'URL', 'DOI', 'CPU', 'RAM', 'GPU', 'IEEE', 'ABNT',
  'HTML', 'JSON', 'SQL', 'OCR', 'CSV', 'UFPE', 'USB', 'API', 'CLI', 'VPS',
  'TLS', 'XML', 'YAML', 'TXT', 'PNG', 'JPG', 'SVG', 'USA', 'EOF', 'UTF',
  'ASCII', 'ONNX', 'WASM', 'SSH', 'DNS', 'TCP', 'UDP', 'IP', 'OS', 'UI',
]);

const MIXED_TERM_PAIRS = [
  { a: /\bpercentil\s+95\b/giu, b: /\bp95\b/giu, labelA: 'percentil 95', labelB: 'p95' },
  { a: /\bbalanceamento de carga\b/giu, b: /\bload balancing\b/giu, labelA: 'balanceamento de carga', labelB: 'load balancing' },
  { a: /\bnuvem veicular\b/giu, b: /\bvehicular cloud\b/giu, labelA: 'nuvem veicular', labelB: 'vehicular cloud' },
  { a: /\bescalonamento\b/giu, b: /\bscheduling\b/giu, labelA: 'escalonamento', labelB: 'scheduling' },
  { a: /\blat[êe]ncia\b/giu, b: /\blatency\b/giu, labelA: 'latência', labelB: 'latency' },
  { a: /\btarefa(?:s)?\b/giu, b: /\bjob(?:s)?\b/giu, labelA: 'tarefa', labelB: 'job' },
];

const GENERALIZATION_RULES = [
  [
    /\b(?:sempre|nunca|jamais|sem exce[çc][ãa]o|em todos os casos|em qualquer cen[áa]rio|totalmente|completamente|invariavelmente)\b/giu,
    'Afirmação absoluta: qual é o domínio ou condição de contorno? Há algum contraexemplo?',
  ],
];

const CERTAINTY_RULES = [
  [
    /\b(?:obviamente|claramente|[ée] evidente que|sem d[úu]vida|comprov(?:a|am|ou)\s+que|prov(?:a|am|ou)\s+que|garante(?:m)?\s+que|causa diretamente|leva inevitavelmente|naturalmente)\b/giu,
    'Certeza ou causalidade forte: qual observação, controle ou fonte sustenta essa afirmação?',
  ],
];

const COMPARISON_PATTERN = /\b(?:melhor(?:a|ou|am|es)?|pior(?:a|ou|am|es)?|mais eficiente|mais r[áa]pido|mais lento|superior|inferior|significativamente|drasticamente|substancialmente|muito maior|muito menor|consideravelmente)\b/giu;

const VAGUE_CITATION_PATTERN = /\b(?:estudos mostram|pesquisas\s+(?:indicam|mostram|apontam)|a literatura\s+(?:indica|mostra|aponta|sugere)|segundo pesquisas|v[áa]rios autores|diversos estudos|trabalhos anteriores mostram|[ée] amplamente conhecido|sabe-se que)\b/giu;

const HAS_CITATION_RE = /@[a-zA-Z0-9_.:-]+|\\cite\{[^}]+\}|\([A-ZÀ-Ú][^)\r\n]{0,60}\b(?:19|20)\d{2}[a-z]?\)/u;
const HAS_METRIC_OR_BASELINE_RE = /\d|comparad|em rela[çc][ãa]o a|\bversus\b|\bvs\.?\b|menor tempo|maior propor[çc][ãa]o|mais r[áa]pid[ao]|mais lent[ao]|baseline/i;

function maskSpan(chars, start, end) {
  for (let i = start; i < end && i < chars.length; i += 1) {
    if (chars[i] !== '\n' && chars[i] !== '\r') chars[i] = ' ';
  }
}

function maskRegex(chars, text, regex) {
  regex.lastIndex = 0;
  let m;
  while ((m = regex.exec(text)) !== null) {
    maskSpan(chars, m.index, m.index + m[0].length);
  }
}

function maskBalancedCall(chars, text, startIdx) {
  let i = startIdx;
  while (i < text.length && text[i] !== '(' && text[i] !== '\n') i += 1;
  if (i >= text.length || text[i] !== '(') return startIdx;
  let depth = 0;
  let inStr = false;
  while (i < text.length) {
    const ch = text[i];
    if (ch === '"' && text[i - 1] !== '\\') inStr = !inStr;
    else if (!inStr && ch === '(') depth += 1;
    else if (!inStr && ch === ')') {
      depth -= 1;
      if (depth === 0) {
        maskSpan(chars, startIdx, i + 1);
        return i + 1;
      }
    }
    i += 1;
  }
  return startIdx;
}

function maskNonProse(text, fileName = '') {
  const ext = path.extname(fileName).toLowerCase();
  const chars = Array.from(text);

  // 1) Blocos e trechos inline de código
  maskRegex(chars, text, /```[\s\S]*?```/g);
  maskRegex(chars, text, /`[^`\r\n]+`/g);

  // 2) Comentários conforme formato
  if (ext === '.md' || !ext) {
    maskRegex(chars, text, /<!--[\s\S]*?-->/g);
  }
  if (ext === '.typ' || !ext) {
    maskRegex(chars, text, /\/\*[\s\S]*?\*\//g);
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

  // 3) URLs
  maskRegex(chars, chars.join(''), /https?:\/\/[^\s)\]"'>]+/g);

  // 4) Diretivas Typst (preserva conteúdo textual dentro de [...])
  if (ext === '.typ') {
    const cur = chars.join('');
    const directiveRe = /^[ \t]*#(?:set|pagebreak|import|include|let)\b/gm;
    let m;
    while ((m = directiveRe.exec(cur)) !== null) {
      const afterCall = maskBalancedCall(chars, cur, m.index);
      if (afterCall === m.index) {
        const lineEnd = cur.indexOf('\n', m.index);
        maskSpan(chars, m.index, lineEnd < 0 ? cur.length : lineEnd);
      }
    }
    const showRe = /^[ \t]*#show\b[^\r\n]*/gm;
    while ((m = showRe.exec(cur)) !== null) {
      maskSpan(chars, m.index, m.index + m[0].length);
    }
    const linkRe = /#link\("[^"]*"\)/g;
    while ((m = linkRe.exec(cur)) !== null) {
      maskSpan(chars, m.index, m.index + m[0].length);
    }
    // Metadados de tabela/bloco/alinhamento (somente a chamada entre parênteses)
    const callRe = /#(?:align|block|table|table\.header|par|heading|text|page)\s*\(/g;
    while ((m = callRe.exec(cur)) !== null) {
      maskBalancedCall(chars, cur, m.index);
    }
  }

  // 5) Blocos matemáticos
  maskRegex(chars, chars.join(''), /\$\$[\s\S]*?\$\$/g);
  maskRegex(chars, chars.join(''), /\$[^$\r\n]{1,300}\$/g);

  // 6) Seção final de Referências bibliográficas
  const curAfterMath = chars.join('');
  const refHeadingRe = /^[ \t]*(?:={1,3}|#{1,3}|\\section\*?\{)\s*(?:Refer[êe]ncias(?:\s+bibliogr[áa]ficas)?|References|Bibliografia|Bibliography)\b/gim;
  const refMatch = refHeadingRe.exec(curAfterMath);
  if (refMatch) {
    maskSpan(chars, refMatch.index, curAfterMath.length);
  }

  return chars.join('');
}

function extractCitations(text, fileName = '') {
  const masked = maskNonProse(text, fileName);
  const found = [];
  const re = /(?:@([a-zA-Z0-9_.:-]+)|\\cite\{([^}]+)\})/g;
  let m;
  while ((m = re.exec(masked)) !== null) {
    if (m[1]) {
      found.push({ key: m[1], start: m.index, end: m.index + m[0].length });
    } else if (m[2]) {
      const innerStart = m.index + '\\cite{'.length;
      let cursor = 0;
      for (const part of m[2].split(',')) {
        const trimmed = part.trim();
        const rel = part.indexOf(trimmed);
        if (trimmed) {
          found.push({
            key: trimmed,
            start: innerStart + cursor + rel,
            end: innerStart + cursor + rel + trimmed.length,
          });
        }
        cursor += part.length + 1;
      }
    }
  }
  return found;
}

function findSentenceBounds(text, offset) {
  let start = Math.max(0, Math.min(offset, text.length));
  while (start > 0) {
    const ch = text[start - 1];
    if ((ch === '.' || ch === '!' || ch === '?') && /\s/.test(text[start] || '')) break;
    if (ch === '\n' && text[start - 2] === '\n') break;
    if (ch === '\n' && text[start - 2] === '\r' && text[start - 3] === '\n') break;
    start -= 1;
  }
  let end = Math.max(start, Math.min(offset, text.length));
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
  return { start, end, text: text.slice(start, end) };
}

function extractSentenceAt(text, offset) {
  return findSentenceBounds(text, offset).text.replace(/\s+/g, ' ').trim();
}

function isAcronymDefined(maskedText, acronym) {
  const esc = acronym.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  const inParens = new RegExp(`\\([^)\\r\\n]{0,120}\\b${esc}\\b[^)\\r\\n]{0,40}\\)`);
  const beforeParens = new RegExp(`\\b${esc}\\s*\\([^)\\r\\n]{4,120}\\)`);
  return inParens.test(maskedText) || beforeParens.test(maskedText);
}

function lintDocument(text, { fileName = '', knownKeys = null, crossSection = true } = {}) {
  if (!text) return [];
  const masked = maskNonProse(text, fileName);
  const findings = [];
  const add = (start, end, code, severity, message) => {
    findings.push({
      start,
      end,
      code,
      category: code,
      severity,
      message,
      snippet: text.slice(start, end),
    });
  };

  // 1) Generalizações
  for (const [pattern, msg] of GENERALIZATION_RULES) {
    pattern.lastIndex = 0;
    let m;
    while ((m = pattern.exec(masked)) !== null) {
      add(m.index, m.index + m[0].length, 'generalizacao', 'warning', msg);
    }
  }

  // 2) Certeza / causalidade forte
  for (const [pattern, msg] of CERTAINTY_RULES) {
    pattern.lastIndex = 0;
    let m;
    while ((m = pattern.exec(masked)) !== null) {
      add(m.index, m.index + m[0].length, 'certeza-sem-prova', 'warning', msg);
    }
  }

  // 3) Comparações vagas sem métrica/baseline na mesma frase
  COMPARISON_PATTERN.lastIndex = 0;
  let cm;
  while ((cm = COMPARISON_PATTERN.exec(masked)) !== null) {
    const sentence = findSentenceBounds(masked, cm.index);
    if (!HAS_METRIC_OR_BASELINE_RE.test(sentence.text)) {
      add(
        cm.index,
        cm.index + cm[0].length,
        'comparacao-sem-metrica',
        'information',
        'Comparação sem métrica: informe base de comparação, valor, unidade ou condição.',
      );
    }
  }

  // 4) Citação vaga sem referência na mesma frase
  VAGUE_CITATION_PATTERN.lastIndex = 0;
  let vm;
  while ((vm = VAGUE_CITATION_PATTERN.exec(masked)) !== null) {
    const sentence = findSentenceBounds(masked, vm.index);
    if (!HAS_CITATION_RE.test(sentence.text)) {
      add(
        vm.index,
        vm.index + vm[0].length,
        'citacao-vaga',
        'warning',
        'Atribuição vaga à literatura: identifique a obra, a evidência e o contexto.',
      );
    }
  }

  // 5) Unidades e métricas
  const nonSiRe = /\b\d+(?:[.,]\d+)?\s+(?:seg\.|segs\.|mins\.|hrs\.)/gi;
  let um;
  while ((um = nonSiRe.exec(masked)) !== null) {
    add(um.index, um.index + um[0].length, 'unidades-metricas', 'information', 'Use símbolos do SI (s, min, h) sem ponto.');
  }
  const gluedUnitRe = /\b\d+(?:[.,]\d+)?(?:ms|µs|ns|Hz|kHz|MHz|GHz|KB|MB|GB|TB|KiB|MiB|GiB|Mbps|Gbps|cm|mm|km)\b/g;
  while ((um = gluedUnitRe.exec(masked)) !== null) {
    add(um.index, um.index + um[0].length, 'unidades-metricas', 'information', 'Prefira espaço entre número e unidade (ex.: "10 ms", "5 MB").');
  }
  const ambiguousByteRe = /\b\d+(?:[.,]\d+)?\s*(?:kb|mb|gb)\b/g;
  while ((um = ambiguousByteRe.exec(masked)) !== null) {
    add(um.index, um.index + um[0].length, 'unidades-metricas', 'information', 'Unidade ambígua em minúsculas: confirme se deseja MB/Mb/MiB.');
  }

  // 6) Cruzamento entre seções
  if (crossSection) {
    // 6a) Siglas técnicas sem definição aparente
    const seenAcronyms = new Set();
    const acronymRe = /\b[A-Z]{3,6}(?:-[A-Z])?\b/g;
    let am;
    while ((am = acronymRe.exec(masked)) !== null) {
      const acr = am[0];
      if (UNIVERSAL_ACRONYMS.has(acr) || seenAcronyms.has(acr)) continue;
      seenAcronyms.add(acr);
      if (!isAcronymDefined(masked, acr)) {
        add(
          am.index,
          am.index + acr.length,
          'sigla-sem-definicao',
          'information',
          `Sigla "${acr}" usada sem definição por extenso na primeira ocorrência.`,
        );
      }
    }

    // 6b) Terminologia mista no mesmo documento
    for (const pair of MIXED_TERM_PAIRS) {
      pair.a.lastIndex = 0;
      pair.b.lastIndex = 0;
      const ma = pair.a.exec(masked);
      const mb = pair.b.exec(masked);
      if (ma && mb) {
        const second = ma.index < mb.index ? mb : ma;
        add(
          second.index,
          second.index + second[0].length,
          'terminologia-mista',
          'information',
          `Terminologia alternada: o texto usa "${pair.labelA}" e "${pair.labelB}". Considere padronizar.`,
        );
      }
    }

    // 6c) Parágrafos excessivamente longos (> 140 palavras)
    const paraRe = /(?:^|\r?\n\r?\n)([^\r\n][\s\S]*?)(?=\r?\n\r?\n|$)/g;
    let pm;
    while ((pm = paraRe.exec(masked)) !== null) {
      const rawPara = pm[1];
      const leadOffset = pm[0].indexOf(rawPara);
      const words = rawPara.trim().split(/\s+/).filter(Boolean);
      if (words.length > 140) {
        const firstWordLen = words[0].length;
        const startPos = pm.index + leadOffset + rawPara.search(/\S/);
        add(
          startPos,
          startPos + Math.min(40, firstWordLen + 15),
          'paragrafo-longo',
          'information',
          `Parágrafo longo (${words.length} palavras). Considere dividir para facilitar a leitura.`,
        );
      }
    }

    // 6d) Citações ausentes da biblioteca (quando conhecida)
    if (knownKeys && knownKeys.size > 0) {
      for (const cite of extractCitations(text, fileName)) {
        if (!knownKeys.has(cite.key)) {
          add(
            cite.start,
            cite.end,
            'citacao-desconhecida',
            'warning',
            `Chave "@${cite.key}" não encontrada na biblioteca.`,
          );
        }
      }
    }
  }

  findings.sort((a, b) => a.start - b.start || a.end - b.end);
  return findings;
}

module.exports = {
  maskNonProse,
  extractCitations,
  extractSentenceAt,
  lintDocument,
};
