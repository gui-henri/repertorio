"""Avaliação ampliada de relevância, separando referência original, automática e humana."""
import argparse
import hashlib
import inspect
import json
import math
import re
import sqlite3
import statistics
import sys
import time
import unicodedata
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np

from catalog import Catalog, associate_item, import_bytes, sync_item_tags
from library import checksum
from passage_eval import MODES as REF_BASE_MODES, RUBRIC as REF_RUBRIC
from refined_eval import ALL as REF_ALL_MODES
from semantic import DIM, MODEL_ID, Search, body_end, clean, fragments
from structured import FORMAT as STRUCTURED_FORMAT, Refined, insufficient, segment_pages

DEFAULT_MODES = ('semantic', 'hybrid', 'cross', 'refined')
SUPPORTED_MODES = ('semantic', 'hybrid', 'cross', 'refined', 'fts')
DEFAULT_SUITE = Path(__file__).with_name('eval_expanded.json')
DEFAULT_HUMAN_JUDGMENTS = Path(__file__).with_name('eval_expanded_human.json')
REF_JUDGMENTS = Path(__file__).with_name('judgments.json')
REF_REFINED_GRADES = Path(__file__).with_name('refined_grades.json')

FORBIDDEN_JUDGMENT_KEYS = frozenset({
    'text', 'core', 'before', 'after', 'content', 'relative_path', 'title',
    'body', 'before_text', 'after_text', 'context', 'snippet', 'passage',
    'query', 'criterion', 'queries', 'passages', 'path', 'file', 'filename',
})
PASSAGE_HASH_RE = re.compile(r'^[0-9a-f]{16}$')

SYNTHETIC_STOP = frozenset({
    'a', 'ao', 'aos', 'as', 'com', 'como', 'da', 'das', 'de', 'do', 'dos', 'e',
    'em', 'entre', 'eu', 'foi', 'na', 'nas', 'no', 'nos', 'o', 'os', 'ou',
    'para', 'pela', 'pelo', 'por', 'qual', 'quais', 'que', 'se', 'sem', 'sobre',
    'um', 'uma', 'and', 'are', 'for', 'from', 'how', 'in', 'into', 'is', 'of',
    'on', 'or', 'the', 'this', 'to', 'what', 'when', 'where', 'which', 'why',
    'with', 'an', 'at', 'by', 'as',
})

# Vocabulário bilíngue mínimo para execução sintética determinística sem modelos ONNX.
SYNTHETIC_ALIASES = {
    'analise': ('analysis', 'analyze', 'analyzed'),
    'intencao': ('intention', 'itt'),
    'tratar': ('treat', 'treatment', 'itt'),
    'itt': ('intention', 'treat', 'intention-to-treat'),
    'vies': ('bias',),
    'selecao': ('selection',),
    'atrito': ('attrition', 'dropout'),
    'ensaios': ('trials', 'trial', 'ensaio'),
    'clinicos': ('clinical', 'clinico'),
    'estatisticas': ('statistical', 'estimates'),
    'dados': ('data', 'missing'),
    'ausentes': ('missing', 'dropout', 'attrition'),
    'imputacao': ('imputation', 'multiple'),
    'multipla': ('multiple', 'imputation'),
    'sensibilidade': ('sensitivity',),
    'reducao': ('reduction', 'reduces', 'reduce', 'reduz'),
    'reduz': ('reduces', 'reduce', 'reduction'),
    'pico': ('peak',),
    'vazao': ('runoff', 'flow'),
    'pavimentos': ('pavements', 'pavement', 'pavimento'),
    'permeaveis': ('permeable', 'permeavel'),
    'alcancaram': ('achieved',),
    'entupimento': ('clogging', 'blockage', 'entupimento'),
    'drenagem': ('stormwater', 'drainage', 'drenagem'),
    'urbana': ('urban',),
    'jardins': ('gardens', 'garden'),
    'chuva': ('rain', 'rainfall'),
    'biorretencao': ('bioretention',),
    'metais': ('metals',),
    'pesados': ('heavy',),
    'capturam': ('capture',),
    'algoritmo': ('algorithm', 'raft'),
    'raft': ('raft',),
    'confirma': ('committed', 'commit'),
    'entradas': ('entries', 'entry'),
    'log': ('log',),
    'replicado': ('replicated', 'replication', 'replicates'),
    'compactacao': ('compaction',),
    'snapshots': ('snapshots', 'snapshot'),
    'snapshot': ('snapshot', 'snapshots'),
    'eleicao': ('election', 'eleicao'),
    'timeout': ('timeout', 'timeouts'),
    'pratica': ('practice',),
    'recuperacao': ('retrieval', 'recall'),
    'ativa': ('active', 'retrieval'),
    'releitura': ('rereading',),
    'passiva': ('passive', 'rereading'),
    'memoria': ('memory', 'retention'),
    'supera': ('outperforms', 'stronger'),
    'testagem': ('testing', 'effect'),
    'espacada': ('spaced', 'spacing', 'espacada'),
    'revisao': ('review', 'revisao'),
    'cronograma': ('schedule', 'cronograma'),
    'pessoal': ('pessoal',),
    'regra': ('regra',),
    'excluir': ('excluir',),
    'rotina': ('rotina',),
    'trimestral': ('trimestral',),
    'reuniao': ('reuniao',),
    'orientacao': ('orientacao',),
    'compilacao': ('compilar', 'typst'),
    'privados': ('privados', 'git'),
    'pdfs': ('pdfs', 'pdf'),
    'cafe': ('coffee', 'cafe'),
    'torra': ('roasting', 'torra'),
    'arabica': ('arabica',),
    'temperatura': ('temperature', 'temperatura'),
    'bizantino': ('byzantine', 'bizantino'),
    'trabalho': ('work', 'trabalho'),
    'orcamento': ('budget', 'orcamento'),
    'financeiro': ('financial', 'financeiro'),
    'anual': ('annual', 'anual'),
    'inversor': ('inverter', 'inversor'),
    'fotovoltaico': ('photovoltaic', 'fotovoltaico'),
    'solar': ('solar', 'solares'),
    'solares': ('solar', 'solares'),
    'telhado': ('roof', 'telhado', 'telhados'),
    'comprei': ('bought', 'purchased', 'comprei'),
    'marca': ('brand', 'marca'),
}

CATEGORY_LABELS = {
    'evidencia': 'Evidencias',
    'nota': 'Notas',
    'misto': 'Misto',
    'sem_resposta': 'Sem resposta',
}


def normalize_text(text):
    folded = unicodedata.normalize('NFKD', str(text or '')).encode('ascii', 'ignore').decode('ascii')
    return ' '.join(folded.casefold().split())


def stable_passage_id(hit):
    kind = str(hit.get('kind') or 'document')
    rel_path = (hit.get('relative_path') or '').strip().replace('\\', '/').casefold()
    source_key = rel_path or str(hit.get('key') or '') or str(hit.get('item') or '')
    page = '' if hit.get('page') is None else str(hit.get('page'))
    text = str(hit.get('text') or '')
    payload = f'{kind}|{source_key}|{page}|{text}'.encode('utf-8')
    return hashlib.sha256(payload).hexdigest()[:16]


def _tokenize_content(text):
    normalized = normalize_text(text)
    raw = re.findall(r'[a-z0-9]+', normalized)
    return [t for t in raw if t not in SYNTHETIC_STOP and (len(t) > 1 or t.isdigit())]


def _expand_tokens(text):
    tokens = _tokenize_content(text)
    expanded = []
    for tok in tokens:
        expanded.append(tok)
        if tok.endswith('s') and len(tok) > 4:
            expanded.append(tok[:-1])
        expanded.extend(SYNTHETIC_ALIASES.get(tok, ()))
    return expanded


def _hash_feature(token, dim=DIM):
    digest = hashlib.blake2b(token.encode('utf-8'), digest_size=8).digest()
    val = int.from_bytes(digest, 'little')
    index = val % dim
    sign = 1.0 if ((val >> 32) & 1) == 0 else -1.0
    return index, sign


class SyntheticEncoder:
    """Codificador determinístico float32 L2-normalizado para validação offline."""

    def __init__(self, dim=DIM):
        self.dim = dim

    def _vectorize(self, text):
        vec = np.zeros(self.dim, dtype=np.float32)
        tokens = _expand_tokens(text)
        if not tokens:
            vec[0] = 1.0
            return vec
        counts = {}
        for tok in tokens:
            counts[tok] = counts.get(tok, 0) + 1
        for tok, count in counts.items():
            idx, sign = _hash_feature(tok, self.dim)
            vec[idx] += sign * (1.0 + math.log1p(count))
        norm = float(np.linalg.norm(vec))
        if norm <= 0.0 or not math.isfinite(norm):
            vec[0] = 1.0
            return vec
        return (vec / norm).astype('<f4')

    def encode(self, texts, prefix):
        if not texts:
            return np.zeros((0, self.dim), dtype='<f4')
        return np.stack([self._vectorize(t) for t in texts]).astype('<f4')


class SyntheticReranker:
    """Cross-Encoder determinístico baseado em cobertura de conceitos da consulta."""

    def score(self, query, texts):
        q_tokens = _tokenize_content(query)
        concept_groups = []
        seen = set()
        for tok in q_tokens:
            group = {tok}
            if tok.endswith('s') and len(tok) > 4:
                group.add(tok[:-1])
            group.update(SYNTHETIC_ALIASES.get(tok, ()))
            key = tuple(sorted(group))
            if key not in seen:
                seen.add(key)
                concept_groups.append(group)
        if not concept_groups:
            return [-3.0 for _ in texts]
        logits = []
        for text in texts:
            p_tokens = set(_expand_tokens(text))
            norm_text = normalize_text(text)
            hits = 0
            for group in concept_groups:
                if any((t in p_tokens) or (len(t) >= 4 and t in norm_text) for t in group):
                    hits += 1
            coverage = hits / len(concept_groups)
            # Limiar calibrado para sinalizar evidência insuficiente (< 0) sem cobertura real.
            logits.append(round((coverage * 5.2) - 2.35, 6))
        return logits


def load_reference_13_manifest():
    """Confere e expõe metadados das 13 consultas originais sem alterá-las."""
    judgments = json.loads(REF_JUDGMENTS.read_text(encoding='utf-8'))
    refined_grades = json.loads(REF_REFINED_GRADES.read_text(encoding='utf-8'))
    expected_keys = [str(i) for i in range(1, 14)]
    if len(REF_RUBRIC) != 13:
        raise ValueError(f'Esperadas 13 rubricas em passage_eval.RUBRIC, obtidas {len(REF_RUBRIC)}')
    if sorted(judgments.keys(), key=int) != expected_keys:
        raise ValueError('judgments.json não preserva exatamente as chaves 1..13')
    if sorted(refined_grades.keys(), key=int) != expected_keys:
        raise ValueError('refined_grades.json não preserva exatamente as chaves 1..13')
    return {
        'query_count': len(REF_RUBRIC),
        'base_modes': list(REF_BASE_MODES),
        'all_modes': list(REF_ALL_MODES),
        'files': {
            'passage_eval': 'backend/passage_eval.py',
            'refined_eval': 'backend/refined_eval.py',
            'judgments': 'backend/judgments.json',
            'refined_grades': 'backend/refined_grades.json',
        },
        'judged_passages_base': sum(len(v) for v in judgments.values()),
        'judged_passages_refined': sum(len(v) for v in refined_grades.values()),
    }


def load_reference_13_report(path):
    """Carrega relatório externo (refinado.json ou relevancia.json) para exibição separada."""
    p = Path(path)
    data = json.loads(p.read_text(encoding='utf-8'))
    summary = data.get('summary')
    if not isinstance(summary, dict) or 'Todas' not in summary:
        raise ValueError('Relatório de referência inválido: esperado campo summary.Todas')
    return {
        'source_file': p.name,
        'summary': summary,
        'alerts': data.get('alerts'),
    }


def load_suite(path):
    suite = json.loads(Path(path).read_text(encoding='utf-8'))
    queries = suite.get('queries')
    if not isinstance(queries, list) or not queries:
        raise ValueError('Conjunto de avaliação inválido: lista queries vazia ou ausente.')
    seen_ids = set()
    for q in queries:
        qid = q.get('id')
        if not qid or qid in seen_ids:
            raise ValueError(f'ID de consulta inválido ou duplicado: {qid!r}')
        seen_ids.add(qid)
        if not q.get('query') or not q.get('criterion'):
            raise ValueError(f'Consulta {qid} precisa de query e criterion.')
        if q.get('category') not in CATEGORY_LABELS:
            raise ValueError(f'Categoria inválida em {qid}: {q.get("category")!r}')
        if q.get('scope', 'all') not in ('all', 'documents', 'notes'):
            raise ValueError(f'Escopo inválido em {qid}: {q.get("scope")!r}')
        if not isinstance(q.get('answerable'), bool):
            raise ValueError(f'Campo answerable booleano obrigatório em {qid}.')
        if not q['answerable'] and q.get('targets'):
            raise ValueError(f'Consulta sem resposta {qid} não deve declarar targets.')
    return suite


def build_synthetic_catalog(tmp_dir, suite, encoder):
    """Constrói um acervo sintético temporário com library.db e structured.db."""
    corpus = suite.get('corpus')
    if not isinstance(corpus, dict):
        raise ValueError('Conjunto sem bloco corpus para execução sintética.')
    catalog = Catalog(tmp_dir)
    db = catalog.db
    db.execute('INSERT OR IGNORE INTO embedding_model VALUES(?,?,?,?)', (MODEL_ID, 'synthetic-eval', '1', DIM))
    db.commit()

    bibtex = corpus.get('bibtex', '').strip()
    if bibtex:
        bib_bytes = bibtex.encode('utf-8')
        import_bytes(catalog, catalog.folder, 'referencias/acervo.bib', bib_bytes, checksum(bib_bytes), 0)

    structured_db = sqlite3.connect(catalog.root / 'structured.db')
    try:
        structured_db.execute('''CREATE TABLE IF NOT EXISTS passages(
            digest TEXT, fmt TEXT, pos INTEGER, page INTEGER, mode TEXT, heading TEXT,
            body TEXT, before_text TEXT, after_text TEXT, vector BLOB,
            PRIMARY KEY(digest,fmt,pos))''')

        for doc in corpus.get('documents', []):
            pages_data = [(p.get('mode', 'texto'), p['text']) for p in doc['pages']]
            raw_bytes = ('%PDF-1.4\n% synthetic fixture ' + doc['key'] + '\n' +
                         '\n'.join(text for _, text in pages_data)).encode('utf-8')
            digest = checksum(raw_bytes)
            item_id, number = import_bytes(
                catalog, catalog.folder, doc['relative_path'], raw_bytes, digest, 0,
                keys=(doc['key'],) if doc.get('key') else (),
            )
            rev_id = db.execute(
                'SELECT id FROM revision WHERE item_id=? AND number=?', (item_id, number)
            ).fetchone()[0]
            blocks = []
            whole = ''
            for page_idx, (mode, raw_text) in enumerate(pages_data):
                cleaned = clean(raw_text)
                for start, part in fragments(cleaned):
                    offset = len(whole) + start
                    blocks.append((rev_id, len(blocks), part, mode, page_idx + 1, page_idx + 1, offset, offset + len(part)))
                whole += cleaned + '\n'
            vectors = encoder.encode([b[2] for b in blocks], 'passage')
            with db:
                if doc.get('title'):
                    db.execute('UPDATE item SET title=? WHERE id=?', (doc['title'], item_id))
                if doc.get('tags'):
                    sync_item_tags(db, item_id, doc['tags'])
                db.execute('DELETE FROM chunk WHERE revision_id=?', (rev_id,))
                for values, vec in zip(blocks, vectors, strict=True):
                    cid = db.execute('''INSERT INTO chunk(revision_id,position,content,section,page_start,
                        page_end,start_offset,end_offset) VALUES(?,?,?,?,?,?,?,?)''', values).lastrowid
                    db.execute('INSERT INTO embedding VALUES(?,?,?,?)', (cid, MODEL_ID, DIM, vec.tobytes()))
                db.execute("UPDATE extraction SET text_content=?,status='ready',error=NULL WHERE revision_id=?",
                           (whole, rev_id))

            seg_blocks = list(segment_pages(pages_data))
            seg_vectors = encoder.encode([(' '.join([b[2], b[3]])).strip() for b in seg_blocks], 'passage')
            with structured_db:
                structured_db.execute('DELETE FROM passages WHERE digest=? AND fmt=?', (digest, STRUCTURED_FORMAT))
                structured_db.executemany(
                    'INSERT INTO passages VALUES(?,?,?,?,?,?,?,?,?,?)',
                    [(digest, STRUCTURED_FORMAT, i, *b, v.tobytes())
                     for i, (b, v) in enumerate(zip(seg_blocks, seg_vectors, strict=True))],
                )

        for note in corpus.get('notes', []):
            content = note['content']
            note_bytes = content.encode('utf-8')
            item_id, number = import_bytes(
                catalog, catalog.folder, note['relative_path'], note_bytes, checksum(note_bytes), 0,
                keys=tuple(note.get('citation_keys') or ()),
            )
            rev_id = db.execute(
                'SELECT id FROM revision WHERE item_id=? AND number=?', (item_id, number)
            ).fetchone()[0]
            vec = encoder.encode([content], 'passage')[0]
            with db:
                if note.get('title'):
                    db.execute('UPDATE item SET title=? WHERE id=?', (note['title'], item_id))
                if note.get('tags'):
                    sync_item_tags(db, item_id, note['tags'])
                db.execute('DELETE FROM chunk WHERE revision_id=?', (rev_id,))
                cid = db.execute(
                    'INSERT INTO chunk(revision_id,position,content,section) VALUES(?,?,?,?)',
                    (rev_id, 0, content, 'nota'),
                ).lastrowid
                db.execute('INSERT INTO embedding VALUES(?,?,?,?)', (cid, MODEL_ID, DIM, vec.tobytes()))
                db.execute("UPDATE extraction SET text_content=?,status='ready',error=NULL WHERE revision_id=?",
                           (content, rev_id))
    finally:
        structured_db.close()

    return catalog


def _allowed_items_for_tag(db, tag):
    clean_tag = (tag or '').strip().lstrip('#').casefold()
    if not clean_tag:
        return None
    return {
        row[0] for row in db.execute(
            """SELECT it.item_id FROM item_tag it
               JOIN tag t ON t.id=it.tag_id
               JOIN item i ON i.id=it.item_id
               WHERE t.name=? AND i.archived_at IS NULL""",
            (clean_tag,),
        ).fetchall()
    }


def _run_fts(catalog, query, k, key=None, scope='all', allowed_items=None):
    tokens = _tokenize_content(query)
    if not tokens:
        return []
    expr = ' OR '.join('"' + t.replace('"', '""') + '"' for t in tokens[:24])
    db = catalog.db
    rows = db.execute('''SELECT i.id, i.kind, i.title, coalesce(s.relative_path,''),
        ch.page_start, ch.content, coalesce(ch.section,'')
        FROM search JOIN chunk ch ON ch.id=search.rowid
        JOIN current_revision r ON r.id=ch.revision_id
        JOIN item i ON i.id=r.item_id
        LEFT JOIN sync_file s ON s.item_id=i.id
        WHERE i.kind IN ('document','note') AND i.archived_at IS NULL
        AND search MATCH ? ORDER BY bm25(search), ch.id LIMIT 200''', (expr,)).fetchall()
    keys_by_item = {}
    for item_id, cite_key in db.execute("""SELECT a.item_id, w.citation_key
        FROM item_work a JOIN work w ON w.id=a.work_id
        ORDER BY CASE WHEN a.relation='identifies' THEN 0 ELSE 1 END, w.citation_key"""):
        keys_by_item.setdefault(item_id, []).append(cite_key)
    seen = set()
    hits = []
    for item_id, kind, title, rel_path, page, content, section in rows:
        if scope == 'documents' and kind != 'document':
            continue
        if scope == 'notes' and kind != 'note':
            continue
        if allowed_items is not None and item_id not in allowed_items:
            continue
        item_keys = keys_by_item.get(item_id, [])
        if key and key not in item_keys:
            continue
        dedup = (item_id, page if kind == 'document' else normalize_text(content))
        if dedup in seen:
            continue
        seen.add(dedup)
        hits.append({
            'item': item_id,
            'title': title,
            'key': item_keys[0] if item_keys else '',
            'page': page,
            'text': content,
            'mode': section or ('nota' if kind == 'note' else 'texto'),
            'kind': kind,
            'relative_path': rel_path,
            'score': 0.0,
        })
        if len(hits) >= k:
            break
    return hits


def _run_refined_compat(engine, refined_engine, query, k, key, scope, allowed_items):
    params = inspect.signature(refined_engine.find).parameters
    if 'scope' in params:
        return refined_engine.find(engine, query, k, key, scope=scope, allowed_items=allowed_items)
    # Fallback para versões anteriores de structured.Refined.find sem parâmetro scope.
    if scope == 'documents':
        hits = refined_engine.find(engine, query, k, key)
        if allowed_items is not None:
            hits = [h for h in hits if h['item'] in allowed_items]
        return hits[:k]
    if scope == 'notes':
        note_hits = engine.find(query, k=k, key=key, rerank=True, scope='notes', allowed_items=allowed_items)
        warning = insufficient([h['logit'] for h in note_hits if 'logit' in h])
        for h in note_hits:
            h['insufficient'] = warning
        return note_hits
    doc_hits = refined_engine.find(engine, query, k, key)
    if allowed_items is not None:
        doc_hits = [h for h in doc_hits if h['item'] in allowed_items]
    note_hits = engine.find(query, k=k, key=key, rerank=True, scope='notes', allowed_items=allowed_items)
    combined = sorted(
        doc_hits + note_hits,
        key=lambda h: (h.get('logit', float('-inf')), h.get('rrf', h.get('score', 0.0))),
        reverse=True,
    )[:k]
    warning = insufficient([h['logit'] for h in combined if 'logit' in h])
    for h in combined:
        h['insufficient'] = warning
    return combined


def _execute_mode(catalog, engine, refined_engine, mode, q_spec, k):
    query = q_spec['query']
    key = q_spec.get('filter_key') or None
    scope = q_spec.get('scope', 'all')
    allowed_items = _allowed_items_for_tag(catalog.db, q_spec.get('tag'))
    if mode == 'fts':
        return _run_fts(catalog, query, k, key=key, scope=scope, allowed_items=allowed_items)
    if mode == 'semantic':
        return engine.find(query, k=k, key=key, hybrid=False, rerank=False, refined=False,
                           scope=scope, allowed_items=allowed_items)
    if mode == 'hybrid':
        return engine.find(query, k=k, key=key, hybrid=True, rerank=False, refined=False,
                           scope=scope, allowed_items=allowed_items)
    if mode == 'cross':
        return engine.find(query, k=k, key=key, hybrid=True, rerank=True, refined=False,
                           scope=scope, allowed_items=allowed_items)
    if mode == 'refined':
        if refined_engine is None:
            raise ValueError('Índice estruturado indisponível para o modo refined.')
        return _run_refined_compat(engine, refined_engine, query, k, key, scope, allowed_items)
    raise ValueError(f'Modo não suportado: {mode}')


def match_target(hit, target, answerable=True):
    """Retorna (source_match, passage_match) para um alvo automático."""
    if not answerable or not target:
        return False, False
    if target.get('kind') and hit.get('kind') != target['kind']:
        return False, False
    if target.get('key') and hit.get('key') != target['key']:
        return False, False
    if target.get('relative_path'):
        if (hit.get('relative_path') or '').casefold() != target['relative_path'].casefold():
            return False, False
    if target.get('pages') and hit.get('page') not in target['pages']:
        return False, False

    norm_text = normalize_text(hit.get('text', ''))
    has_term_rule = any(k in target for k in ('all_terms', 'any_terms', 'terms'))
    if not has_term_rule:
        return True, True

    ok = True
    if target.get('all_terms'):
        ok = ok and all(normalize_text(t) in norm_text for t in target['all_terms'])
    if target.get('any_terms'):
        ok = ok and any(normalize_text(t) in norm_text for t in target['any_terms'])
    if target.get('terms'):
        min_terms = int(target.get('min_terms', len(target['terms'])))
        matched = sum(1 for t in target['terms'] if normalize_text(t) in norm_text)
        ok = ok and matched >= min_terms
    return True, ok


def evaluate_hit_automatic(hit, q_spec):
    if not q_spec['answerable']:
        return False, False
    source_any = False
    for target in q_spec.get('targets', []):
        src, psg = match_target(hit, target, answerable=True)
        if psg:
            return True, True
        if src:
            source_any = True
    return source_any, False


def _dcg(grades):
    return sum((2 ** g - 1) / math.log2(i + 2) for i, g in enumerate(grades))


def _percentile(values, pct):
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    pos = (len(ordered) - 1) * pct
    low = math.floor(pos)
    high = math.ceil(pos)
    if low == high:
        return ordered[low]
    return ordered[low] + (ordered[high] - ordered[low]) * (pos - low)


def summarize_latency(latencies_ms):
    if not latencies_ms:
        return {
            'samples': 0, 'mean_ms': None, 'median_ms': None, 'p95_ms': None,
            'min_ms': None, 'max_ms': None, 'total_ms': 0.0,
        }
    return {
        'samples': len(latencies_ms),
        'mean_ms': round(statistics.mean(latencies_ms), 4),
        'median_ms': round(statistics.median(latencies_ms), 4),
        'p95_ms': round(_percentile(latencies_ms, 0.95), 4),
        'min_ms': round(min(latencies_ms), 4),
        'max_ms': round(max(latencies_ms), 4),
        'total_ms': round(sum(latencies_ms), 4),
    }


def _mode_insufficient(hits):
    if not hits:
        return True
    return bool(hits[0].get('insufficient'))


def summarize_automatic(rows, mode, k=5):
    ans = [r for r in rows if r['answerable']]
    unans = [r for r in rows if not r['answerable']]
    result = {
        'n': len(rows),
        'n_answerable': len(ans),
        'n_unanswerable': len(unans),
        'top1': None, 'top1_rate': None,
        'top5': None, 'top5_rate': None,
        'source_top1': None, 'source_top1_rate': None,
        'source_top5': None, 'source_top5_rate': None,
        'precision': None, 'source_precision': None,
        'mrr': None,
        'abstention_correct': None, 'abstention_rate': None,
        'false_confident': None,
    }
    if ans:
        psg_lists = [[h['auto_passage_match'] for h in r['modes'][mode]['hits'][:k]] for r in ans]
        src_lists = [[h['auto_source_match'] for h in r['modes'][mode]['hits'][:k]] for r in ans]
        top1 = sum(bool(g and g[0]) for g in psg_lists)
        top5 = sum(any(g) for g in psg_lists)
        src1 = sum(bool(g and g[0]) for g in src_lists)
        src5 = sum(any(g) for g in src_lists)
        result.update({
            'top1': top1,
            'top1_rate': round(top1 / len(ans), 4),
            'top5': top5,
            'top5_rate': round(top5 / len(ans), 4),
            'source_top1': src1,
            'source_top1_rate': round(src1 / len(ans), 4),
            'source_top5': src5,
            'source_top5_rate': round(src5 / len(ans), 4),
            'precision': round(sum(sum(g) for g in psg_lists) / (k * len(ans)), 4),
            'source_precision': round(sum(sum(g) for g in src_lists) / (k * len(ans)), 4),
            'mrr': round(sum(next((1.0 / i for i, ok in enumerate(g, 1) if ok), 0.0) for g in psg_lists) / len(ans), 4),
        })
    if unans:
        abstained = sum(_mode_insufficient(r['modes'][mode]['hits']) for r in unans)
        result.update({
            'abstention_correct': abstained,
            'abstention_rate': round(abstained / len(unans), 4),
            'false_confident': len(unans) - abstained,
        })
    return result


def summarize_alerts_automatic(rows, mode):
    counts = {'correto': 0, 'falso': 0, 'omitido': 0, 'sem_alerta_correto': 0}
    for r in rows:
        hits = r['modes'][mode]['hits']
        warning = _mode_insufficient(hits)
        helpful = r['answerable'] and any(h['auto_passage_match'] for h in hits)
        key = ('falso' if helpful else 'correto') if warning else ('sem_alerta_correto' if helpful else 'omitido')
        counts[key] += 1
    return counts


def validate_judgments_privacy(payload):
    """Garante que um arquivo de notas humanas não contenha textos nem caminhos privados."""
    def walk(obj, path='$'):
        if isinstance(obj, dict):
            for k, v in obj.items():
                if k in FORBIDDEN_JUDGMENT_KEYS:
                    raise ValueError(f'Campo privado proibido em notas humanas ({path}.{k}).')
                walk(v, f'{path}.{k}')
        elif isinstance(obj, list):
            for i, item in enumerate(obj):
                walk(item, f'{path}[{i}]')

    walk(payload)
    grades = payload.get('grades', {})
    if not isinstance(grades, dict):
        raise ValueError('Campo grades deve ser um dicionário {query_id: {passage_id: grade}}.')
    for qid, mapping in grades.items():
        if not isinstance(mapping, dict):
            raise ValueError(f'Entradas de {qid} em grades devem ser um dicionário.')
        for pid, grade in mapping.items():
            if not PASSAGE_HASH_RE.fullmatch(str(pid)):
                raise ValueError(f'ID de passagem não é hash hexadecimal opaco de 16 caracteres: {pid!r}')
            if grade not in (0, 1, 2) or isinstance(grade, bool):
                raise ValueError(f'Nota humana inválida em {qid}/{pid}: {grade!r} (use 0, 1 ou 2).')
    return True


def load_human_judgments(path):
    payload = json.loads(Path(path).read_text(encoding='utf-8'))
    eval_type = payload.get('evaluation_type')
    if eval_type == 'automatic':
        raise ValueError('Arquivo marcado como avaliação automática não pode ser usado como avaliação humana.')
    if eval_type not in (None, 'human'):
        raise ValueError(f'Tipo de avaliação inválido para notas humanas: {eval_type!r}')
    validate_judgments_privacy(payload)
    return {
        'evaluation_type': 'human',
        'suite_id': payload.get('suite_id'),
        'rubric_version': payload.get('rubric_version', '0-1-2'),
        'evaluator': payload.get('evaluator', 'revisao_humana'),
        'notes': payload.get('notes', ''),
        'grades': payload.get('grades', {}),
    }


def export_human_review_template(rows, modes, out_path, suite_meta):
    """Exporta planilha local de revisão humana (para uso fora do Git)."""
    entries = []
    for r in rows:
        pool = {}
        for mode in modes:
            for h in r['modes'][mode]['hits']:
                pid = h['passage_id']
                if pid not in pool:
                    pool[pid] = {
                        'passage_id': pid,
                        'kind': h['kind'],
                        'key': h['key'],
                        'relative_path': h.get('relative_path', ''),
                        'page': h['page'],
                        'text': h['text'],
                        'grade': h.get('human_grade'),
                    }
        entries.append({
            'id': r['id'],
            'query': r['query'],
            'category': r['category'],
            'theme': r['theme'],
            'answerable': r['answerable'],
            'criterion': r['criterion'],
            'passages': [pool[k] for k in sorted(pool.keys())],
        })
    template = {
        'evaluation_type': 'human',
        'suite_id': suite_meta.get('suite_id'),
        'rubric_version': '0-1-2',
        'evaluator': '',
        'instructions': 'Preencha grade com 0 (sem apoio), 1 (parcial) ou 2 (direta) em cada passagem. '
                        'Depois remova textos privados com --strip-judgments antes de versionar.',
        'queries': entries,
    }
    target = Path(out_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(template, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    return target


def strip_judgments_for_sharing(review_payload):
    """Converte planilha local revisada em JSON seguro sem textos nem caminhos."""
    if review_payload.get('evaluation_type') == 'automatic':
        raise ValueError('Não é permitido exportar avaliação automática como julgamento humano.')
    grades = {}
    if 'queries' in review_payload:
        for entry in review_payload['queries']:
            qid = entry['id']
            q_grades = {}
            for psg in entry.get('passages', []):
                grade = psg.get('grade')
                if grade is None:
                    continue
                if grade not in (0, 1, 2) or isinstance(grade, bool):
                    raise ValueError(f'Nota inválida em {qid}/{psg.get("passage_id")}: {grade!r}')
                q_grades[psg['passage_id']] = grade
            if q_grades:
                grades[qid] = dict(sorted(q_grades.items()))
    elif 'grades' in review_payload:
        grades = {
            qid: dict(sorted(mapping.items()))
            for qid, mapping in sorted(review_payload['grades'].items())
        }
    cleaned = {
        'evaluation_type': 'human',
        'suite_id': review_payload.get('suite_id'),
        'rubric_version': review_payload.get('rubric_version', '0-1-2'),
        'evaluator': review_payload.get('evaluator') or 'revisao_humana',
        'grades': dict(sorted(grades.items())),
    }
    if review_payload.get('notes'):
        cleaned['notes'] = str(review_payload['notes'])
    validate_judgments_privacy(cleaned)
    return cleaned


def _human_pool_counts(rows, modes):
    total = 0
    graded = 0
    for r in rows:
        pool = {}
        for mode in modes:
            for h in r['modes'][mode]['hits']:
                pool[h['passage_id']] = h.get('human_grade')
        total += len(pool)
        graded += sum(v is not None for v in pool.values())
    if graded == 0:
        status = 'nao_avaliada'
    elif graded < total:
        status = 'parcial'
    else:
        status = 'completa'
    return {
        'status': status,
        'graded_passages': graded,
        'total_passages': total,
        'pending_passages': total - graded,
        'complete': total > 0 and graded == total,
    }


def summarize_human(rows, mode, all_modes, k=5, has_judgments=True):
    mode_total = 0
    mode_graded = 0
    for r in rows:
        for h in r['modes'][mode]['hits'][:k]:
            mode_total += 1
            if h.get('human_grade') is not None:
                mode_graded += 1

    ans = [r for r in rows if r['answerable']]
    unans = [r for r in rows if not r['answerable']]
    if not has_judgments:
        evaluated_ans = []
        evaluated_unans = []
    else:
        evaluated_ans = [
            r for r in ans
            if all(h.get('human_grade') is not None for h in r['modes'][mode]['hits'][:k])
        ]
        evaluated_unans = [
            r for r in unans
            if all(h.get('human_grade') is not None for h in r['modes'][mode]['hits'][:k])
        ]
    result = {
        'n': len(rows),
        'n_answerable': len(ans),
        'n_answerable_evaluated': len(evaluated_ans),
        'n_unanswerable': len(unans),
        'n_unanswerable_evaluated': len(evaluated_unans),
        'graded_passages': mode_graded,
        'total_passages': mode_total,
        'pending_passages': mode_total - mode_graded,
        'complete': has_judgments and mode_graded == mode_total and mode_total > 0,
        'top1': None, 'top1_rate': None,
        'top5': None, 'top5_rate': None,
        'direct': None, 'precision': None,
        'mrr': None, 'ndcg': None, 'ndcg_n': 0,
        'unanswerable_zero_rate': None, 'unanswerable_false_direct': None,
    }
    if evaluated_ans:
        score_lists = [[h['human_grade'] for h in r['modes'][mode]['hits'][:k]] for r in evaluated_ans]
        top1 = sum(bool(g and g[0] == 2) for g in score_lists)
        top5 = sum(2 in g for g in score_lists)
        direct = sum(g.count(2) for g in score_lists)
        ndcg_vals = []
        for r, gs in zip(evaluated_ans, score_lists):
            pool = {
                h['passage_id']: h['human_grade']
                for m in all_modes
                for h in r['modes'][m]['hits'][:k]
                if h.get('human_grade') is not None
            }
            best = _dcg(sorted(pool.values(), reverse=True)[:k])
            if best:
                ndcg_vals.append(_dcg(gs) / best)
        result.update({
            'top1': top1,
            'top1_rate': round(top1 / len(evaluated_ans), 4),
            'top5': top5,
            'top5_rate': round(top5 / len(evaluated_ans), 4),
            'direct': direct,
            'precision': round(direct / (k * len(evaluated_ans)), 4),
            'mrr': round(sum(next((1.0 / i for i, v in enumerate(g, 1) if v == 2), 0.0) for g in score_lists) / len(evaluated_ans), 4),
            'ndcg': round(statistics.mean(ndcg_vals), 4) if ndcg_vals else None,
            'ndcg_n': len(ndcg_vals),
        })
    if evaluated_unans:
        unans_grades = [h['human_grade'] for r in evaluated_unans for h in r['modes'][mode]['hits'][:k]]
        if unans_grades:
            result['unanswerable_zero_rate'] = round(sum(g == 0 for g in unans_grades) / len(unans_grades), 4)
            result['unanswerable_false_direct'] = sum(g == 2 for g in unans_grades)
        else:
            result['unanswerable_zero_rate'] = 1.0
            result['unanswerable_false_direct'] = 0
    return result


def summarize_alerts_human(rows, mode, k=5, has_judgments=True):
    counts = {'correto': 0, 'falso': 0, 'omitido': 0, 'sem_alerta_correto': 0}
    if not has_judgments:
        return {'evaluated': 0, 'counts': counts}
    evaluated = 0
    for r in rows:
        hits = r['modes'][mode]['hits'][:k]
        if any(h.get('human_grade') is None for h in hits):
            continue
        evaluated += 1
        warning = _mode_insufficient(hits)
        helpful = any(h['human_grade'] == 2 for h in hits)
        key = ('falso' if helpful else 'correto') if warning else ('sem_alerta_correto' if helpful else 'omitido')
        counts[key] += 1
    return {'evaluated': evaluated, 'counts': counts}


def _build_slices(rows):
    slices = {
        'Todas': rows,
        'Respondiveis': [r for r in rows if r['answerable']],
        'Evidencias': [r for r in rows if r['category'] == 'evidencia'],
        'Notas': [r for r in rows if r['category'] == 'nota'],
        'Misto': [r for r in rows if r['category'] == 'misto'],
        'Sem resposta': [r for r in rows if not r['answerable']],
    }
    return slices


def evaluate_catalog(
    catalog,
    suite,
    encoder,
    reranker=None,
    modes=DEFAULT_MODES,
    k=5,
    repeats=1,
    warmup=0,
    human_judgments=None,
    reference_report=None,
    runtime_label='real_models',
):
    modes = tuple(modes)
    for m in modes:
        if m not in SUPPORTED_MODES:
            raise ValueError(f'Modo inválido: {m}. Use um de: {", ".join(SUPPORTED_MODES)}.')
    if repeats < 1 or warmup < 0 or k < 1:
        raise ValueError('Parâmetros k (>=1), repeats (>=1) e warmup (>=0) inválidos.')

    engine = Search(catalog, encoder)
    if reranker is not None:
        engine.reranker = reranker
    refined_engine = None
    if 'refined' in modes:
        refined_engine = Refined(catalog)
        engine.structured = refined_engine

    if human_judgments and human_judgments.get('suite_id') and suite.get('suite_id'):
        if human_judgments['suite_id'] != suite['suite_id']:
            raise ValueError(
                f"suite_id divergente nas notas humanas: {human_judgments['suite_id']!r} != {suite['suite_id']!r}"
            )
    human_grades_map = human_judgments['grades'] if human_judgments else {}

    rows = []
    for q_spec in suite['queries']:
        mode_results = {}
        for mode in modes:
            for _ in range(warmup):
                _execute_mode(catalog, engine, refined_engine, mode, q_spec, k)
            samples_ms = []
            raw_hits = []
            for _ in range(repeats):
                t0 = time.perf_counter()
                raw_hits = _execute_mode(catalog, engine, refined_engine, mode, q_spec, k)
                samples_ms.append((time.perf_counter() - t0) * 1000.0)
            median_ms = round(statistics.median(samples_ms), 4)
            q_human = human_grades_map.get(q_spec['id'], {})
            formatted_hits = []
            for hit in raw_hits:
                pid = stable_passage_id(hit)
                src_ok, psg_ok = evaluate_hit_automatic(hit, q_spec)
                entry = {
                    'passage_id': pid,
                    'item': hit.get('item'),
                    'title': hit.get('title', ''),
                    'key': hit.get('key', ''),
                    'relative_path': hit.get('relative_path', ''),
                    'kind': hit.get('kind', 'document'),
                    'page': hit.get('page'),
                    'mode': hit.get('mode', ''),
                    'section': hit.get('section', ''),
                    'text': hit.get('text', ''),
                    'score': round(float(hit.get('score', 0.0)), 6),
                    'insufficient': bool(hit.get('insufficient', False)),
                    'auto_source_match': src_ok,
                    'auto_passage_match': psg_ok,
                    'human_grade': q_human.get(pid),
                }
                for opt in ('rrf', 'logit', 'semantic_rank', 'lexical_rank', 'hybrid_chunk_rank', 'core', 'before', 'after'):
                    if opt in hit:
                        entry[opt] = hit[opt]
                formatted_hits.append(entry)
            mode_results[mode] = {
                'latency_ms': median_ms,
                'latency_samples_ms': [round(v, 4) for v in samples_ms],
                'insufficient': _mode_insufficient(formatted_hits),
                'hits': formatted_hits,
            }
        rows.append({
            'id': q_spec['id'],
            'query': q_spec['query'],
            'category': q_spec['category'],
            'theme': q_spec.get('theme', 'geral'),
            'usage': q_spec.get('usage', q_spec['category']),
            'scope': q_spec.get('scope', 'all'),
            'filter_key': q_spec.get('filter_key'),
            'tag': q_spec.get('tag'),
            'answerable': q_spec['answerable'],
            'criterion': q_spec['criterion'],
            'targets': q_spec.get('targets', []),
            'modes': mode_results,
        })

    slices = _build_slices(rows)
    themes = sorted({r['theme'] for r in rows})
    by_theme_rows = {theme: [r for r in rows if r['theme'] == theme] for theme in themes}

    auto_summary = {label: {m: summarize_automatic(part, m, k=k) for m in modes} for label, part in slices.items()}
    auto_by_theme = {theme: {m: summarize_automatic(part, m, k=k) for m in modes} for theme, part in by_theme_rows.items()}
    auto_alerts = {m: summarize_alerts_automatic(rows, m) for m in modes}

    human_coverage = _human_pool_counts(rows, modes)
    has_human = bool(human_judgments) and human_coverage['graded_passages'] > 0
    human_summary = {
        label: {m: summarize_human(part, m, modes, k=k, has_judgments=has_human) for m in modes}
        for label, part in slices.items()
    }
    human_by_theme = {
        theme: {m: summarize_human(part, m, modes, k=k, has_judgments=has_human) for m in modes}
        for theme, part in by_theme_rows.items()
    }
    human_alerts = {m: summarize_alerts_human(rows, m, k=k, has_judgments=has_human) for m in modes}

    latency_summary = {
        label: {m: summarize_latency([r['modes'][m]['latency_ms'] for r in part]) for m in modes}
        for label, part in slices.items()
    }

    reference_13 = {
        'manifest': load_reference_13_manifest(),
        'report': reference_report,
    }

    return {
        'schema_version': 1,
        'suite': {
            'suite_id': suite.get('suite_id', 'custom'),
            'name': suite.get('name', 'Conjunto ampliado'),
            'description': suite.get('description', ''),
            'synthetic': bool(suite.get('synthetic', False)),
            'runtime': runtime_label,
        },
        'modes': list(modes),
        'k': k,
        'repeats': repeats,
        'warmup': warmup,
        'latency': {
            'summary': latency_summary,
        },
        'automatic': {
            'evaluation_type': 'automatic',
            'summary': auto_summary,
            'by_theme': auto_by_theme,
            'alerts': auto_alerts,
        },
        'human': {
            'evaluation_type': 'human',
            'status': human_coverage['status'],
            'coverage': human_coverage,
            'metadata': {
                'rubric_version': human_judgments.get('rubric_version', '0-1-2') if human_judgments else '0-1-2',
                'evaluator': human_judgments.get('evaluator') if human_judgments else None,
                'suite_id': human_judgments.get('suite_id') if human_judgments else None,
            },
            'summary': human_summary,
            'by_theme': human_by_theme,
            'alerts': human_alerts,
        },
        'reference_13': reference_13,
        'rows': rows,
    }


def run_synthetic_evaluation(
    suite_path=DEFAULT_SUITE,
    modes=DEFAULT_MODES,
    k=5,
    repeats=1,
    warmup=0,
    human_judgments=None,
    reference_report=None,
    use_real_models=False,
    models_dir=None,
):
    suite = load_suite(suite_path)
    if use_real_models:
        from semantic import Encoder
        from reranker import Reranker
        encoder = Encoder(models_dir=models_dir)
        reranker = Reranker(models_dir=models_dir) if any(m in modes for m in ('cross', 'refined')) else None
        runtime_label = 'synthetic_corpus_real_onnx'
    else:
        encoder = SyntheticEncoder()
        reranker = SyntheticReranker()
        runtime_label = 'synthetic_deterministic'
    with TemporaryDirectory() as tmp:
        catalog = build_synthetic_catalog(tmp, suite, encoder)
        try:
            return evaluate_catalog(
                catalog,
                suite,
                encoder,
                reranker=reranker,
                modes=modes,
                k=k,
                repeats=repeats,
                warmup=warmup,
                human_judgments=human_judgments,
                reference_report=reference_report,
                runtime_label=runtime_label,
            )
        finally:
            catalog.db.close()


def _parse_modes(value):
    modes = tuple(part.strip() for part in value.split(',') if part.strip())
    if not modes:
        raise ValueError('Informe ao menos um modo em --modes.')
    for m in modes:
        if m not in SUPPORTED_MODES:
            raise ValueError(f'Modo inválido: {m}. Use um de: {", ".join(SUPPORTED_MODES)}.')
    return modes


def _print_console_summary(result):
    print(f"Suite: {result['suite']['suite_id']} ({result['suite']['runtime']})")
    print(f"Modos: {', '.join(result['modes'])} | k={result['k']} | repeats={result['repeats']}")
    print('\n[Avaliação Automática - Respondiveis]')
    for m in result['modes']:
        s = result['automatic']['summary']['Respondiveis'][m]
        lat = result['latency']['summary']['Todas'][m]
        print(f"  {m:8s} top1={s['top1']}/{s['n_answerable']} top5={s['top5']}/{s['n_answerable']} "
              f"prec={s['precision']:.3f} mrr={s['mrr']:.3f} med_ms={lat['median_ms']:.2f}")
    unans_s = result['automatic']['summary']['Sem resposta']
    print('[Avaliação Automática - Sem resposta]')
    for m in result['modes']:
        s = unans_s[m]
        print(f"  {m:8s} abstencao={s['abstention_correct']}/{s['n_unanswerable']} "
              f"falsos_confiantes={s['false_confident']}")
    print(f"\n[Avaliação Humana] status={result['human']['status']} "
          f"({result['human']['coverage']['graded_passages']}/{result['human']['coverage']['total_passages']})")
    if result['human']['status'] != 'nao_avaliada':
        for m in result['modes']:
            s = result['human']['summary']['Respondiveis'][m]
            if s['n_answerable_evaluated']:
                print(f"  {m:8s} dir1={s['top1']}/{s['n_answerable_evaluated']} "
                      f"dir5={s['top5']}/{s['n_answerable_evaluated']} "
                      f"prec={s['precision']:.3f} mrr={s['mrr']:.3f} ndcg={s['ndcg']}")


def main(argv=None):
    parser = argparse.ArgumentParser(description='Avaliação ampliada de relevância do Repertório.')
    source = parser.add_mutually_exclusive_group()
    source.add_argument('--synthetic', action='store_true', help='Executa em acervo sintético temporário.')
    source.add_argument('--data', type=Path, help='Diretório de dados externo (.repertorio), fora do Git.')
    parser.add_argument('--dataset', type=Path, default=DEFAULT_SUITE, help='Arquivo JSON do conjunto ampliado.')
    parser.add_argument('--judgments', type=Path, help='JSON com notas humanas (0/1/2), sem textos privados.')
    parser.add_argument('--real-models', action='store_true', help='Com --synthetic, usa modelos ONNX reais.')
    parser.add_argument('--models-dir', type=Path, help='Diretório dos modelos ONNX (e5 e cross).')
    parser.add_argument('--modes', default=','.join(DEFAULT_MODES), help='Modos separados por vírgula.')
    parser.add_argument('--k', type=int, default=5)
    parser.add_argument('--repeats', type=int, default=1)
    parser.add_argument('--warmup', type=int, default=0)
    parser.add_argument('--output', type=Path, help='Diretório de saída para JSON/HTML/template.')
    parser.add_argument('--export-template', action='store_true', help='Exporta template de revisão humana.')
    parser.add_argument('--reference-report', type=Path, help='Relatório refinado.json/relevancia.json das 13 consultas.')
    parser.add_argument('--strip-judgments', nargs=2, metavar=('IN_JSON', 'OUT_JSON'),
                        help='Remove textos privados de uma planilha humana revisada.')
    args = parser.parse_args(argv)

    if args.strip_judgments:
        in_path, out_path = Path(args.strip_judgments[0]), Path(args.strip_judgments[1])
        raw = json.loads(in_path.read_text(encoding='utf-8'))
        cleaned = strip_judgments_for_sharing(raw)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(cleaned, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        print(f'Julgamentos higienizados salvos em {out_path}')
        return 0

    if not args.synthetic and not args.data:
        parser.error('Informe --synthetic ou --data <diretorio_externo> (ou --strip-judgments).')

    modes = _parse_modes(args.modes)
    human = load_human_judgments(args.judgments) if args.judgments else None
    ref_report = load_reference_13_report(args.reference_report) if args.reference_report else None

    if args.synthetic:
        result = run_synthetic_evaluation(
            suite_path=args.dataset,
            modes=modes,
            k=args.k,
            repeats=args.repeats,
            warmup=args.warmup,
            human_judgments=human,
            reference_report=ref_report,
            use_real_models=args.real_models,
            models_dir=args.models_dir,
        )
        out_dir = args.output
    else:
        from semantic import Encoder
        from reranker import Reranker
        suite = load_suite(args.dataset)
        encoder = Encoder(models_dir=args.models_dir)
        reranker = Reranker(models_dir=args.models_dir) if any(m in modes for m in ('cross', 'refined')) else None
        catalog = Catalog(args.data)
        try:
            result = evaluate_catalog(
                catalog,
                suite,
                encoder,
                reranker=reranker,
                modes=modes,
                k=args.k,
                repeats=args.repeats,
                warmup=args.warmup,
                human_judgments=human,
                reference_report=ref_report,
                runtime_label='external_data_real_onnx',
            )
        finally:
            catalog.db.close()
        out_dir = args.output or (args.data / 'eval_reports')

    _print_console_summary(result)

    if out_dir:
        out_dir = Path(out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        json_path = out_dir / 'avaliacao_ampliada.json'
        json_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        from relevance_report_view import render
        html_path = render(out_dir, result)
        print(f'Relatórios gravados em:\n  {json_path}\n  {html_path}')
        if args.export_template:
            tpl_path = export_human_review_template(result['rows'], result['modes'], out_dir / 'revisao_humana_template.json', result['suite'])
            print(f'  {tpl_path}')
    elif args.export_template:
        raise ValueError('Informe --output ao usar --export-template.')

    return 0


if __name__ == '__main__':
    raise SystemExit(main())
