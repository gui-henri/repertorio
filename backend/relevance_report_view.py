"""Relatório HTML autocontido da avaliação ampliada de relevância."""
from html import escape as esc
from pathlib import Path

MODE_NAMES = {
    'semantic': 'Semântica',
    'hybrid': 'Híbrida',
    'cross': 'Cross-Encoder',
    'refined': 'Refinada',
    'fts': 'FTS5',
}
HUMAN_STATUS_LABELS = {
    'nao_avaliada': 'Não avaliada',
    'parcial': 'Parcial',
    'completa': 'Completa',
}


def _fmt_num(val, digits=3):
    return '—' if val is None else f'{val:.{digits}f}'


def _fmt_pct(val):
    return '—' if val is None else f'{val:.1%}'


def _fmt_ratio(num, den):
    if num is None or not den:
        return '—'
    return f'{num}/{den}'


def render(out_dir, result):
    out_dir = Path(out_dir)
    modes = result['modes']
    k = result['k']
    suite = result['suite']
    human = result['human']
    cov = human['coverage']
    auto = result['automatic']
    ref = result['reference_13']
    manifest = ref['manifest']

    parts = [f"""<!doctype html><html lang="pt-BR"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Repertório · Avaliação ampliada de relevância</title>
<style>
*{{box-sizing:border-box}}body{{background:#f6f7f2;color:#19333a;margin:0;font:16px/1.55 system-ui}}
main{{max-width:1320px;margin:auto;padding:4vw}}a,b,summary{{color:#106151}}
h1,h2,h3{{font-family:Georgia,serif;font-weight:normal;line-height:1.25}}
h1{{font-size:2.3em}}h2{{font-size:1.6em;margin-top:2em}}
p{{max-width:920px}}.wrap{{overflow:auto;margin:10px 0 22px}}
table{{border-collapse:collapse;width:100%;font-variant-numeric:tabular-nums;background:#fff}}
td,th{{padding:9px 8px;text-align:center;border-bottom:1px solid #ccdbd5}}
td:first-child,th:first-child{{text-align:left}}th{{font-size:.88em;background:#ebf2ef}}
aside{{padding:14px 18px;border-left:4px solid #147665;background:#e4f0ea;margin:16px 0}}
.warn{{border-left-color:#b56b00;background:#fbf1df}}
.grid{{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:14px}}
details{{background:#fff;border:1px solid #d7dfdb;border-radius:8px;padding:10px;margin:6px 0;overflow-wrap:anywhere}}
summary{{cursor:pointer}}article{{border-top:2px solid #a8c6bc;margin:38px 0;padding-top:16px}}
.badge{{display:inline-block;padding:2px 6px;border-radius:4px;margin:1px 3px 1px 0;font-size:12px;font-weight:600}}
.ok{{background:#d5efe5;color:#144d41}}.partial{{background:#f8e7bf;color:#815700}}.miss{{background:#f9dede;color:#853936}}.na{{background:#e6eaec;color:#47595e}}
small{{display:block;color:#476461}}
@media(max-width:860px){{.grid{{grid-template-columns:1fr}}body{{font-size:14px}}}}
</style><main id="inicio">
<b>REPERTÓRIO · AVALIAÇÃO AMPLIADA</b> &nbsp; <a href="avaliacao_ampliada.json">Dados em JSON</a>
<h1>{esc(suite['name'])}</h1>
<p>{esc(suite['description'])}</p>
<aside>Conjunto: <b>{esc(suite['suite_id'])}</b> · Execução: <b>{esc(suite['runtime'])}</b> ·
Modos: <b>{esc(', '.join(MODE_NAMES.get(m, m) for m in modes))}</b> · k={k} · repetições={result['repeats']}.
Acervo privado deve permanecer fora do Git.</aside>"""]

    # 1. Latência
    parts.append('<h2>1. Latência por modo (ms)</h2>')
    for label, stats_by_mode in result['latency']['summary'].items():
        parts.append(f'<h3>{esc(label)}</h3><div class="wrap"><table><tr><th>Modo</th><th>Amostras</th><th>Média</th><th>Mediana</th><th>p95</th><th>Mín</th><th>Máx</th></tr>')
        for m in modes:
            lat = stats_by_mode[m]
            parts.append(
                f"<tr><td>{esc(MODE_NAMES.get(m, m))}</td><td>{lat['samples']}</td>"
                f"<td>{_fmt_num(lat['mean_ms'], 2)}</td><td>{_fmt_num(lat['median_ms'], 2)}</td>"
                f"<td>{_fmt_num(lat['p95_ms'], 2)}</td><td>{_fmt_num(lat['min_ms'], 2)}</td>"
                f"<td>{_fmt_num(lat['max_ms'], 2)}</td></tr>"
            )
        parts.append('</table></div>')

    # 2. Avaliação automática
    parts.append('<h2>2. Avaliação automática (alvos e abstenção)</h2>')
    parts.append('<p>Mede correspondência automática com fontes/trechos-alvo e abstenção em consultas sem resposta. '
                 'Não substitui leitura e julgamento humano.</p>')
    for label, stats_by_mode in auto['summary'].items():
        parts.append(f'<h3>{esc(label)}</h3><div class="wrap"><table><tr><th>Modo</th><th>Acerto@1</th><th>Acerto@{k}</th><th>Fonte@1</th><th>Fonte@{k}</th><th>Precisão@{k}</th><th>MRR@{k}</th><th>Abstenção</th><th>Falsos confiantes</th></tr>')
        for m in modes:
            s = stats_by_mode[m]
            parts.append(
                f"<tr><td>{esc(MODE_NAMES.get(m, m))}</td>"
                f"<td>{_fmt_ratio(s['top1'], s['n_answerable'])} ({_fmt_pct(s['top1_rate'])})</td>"
                f"<td>{_fmt_ratio(s['top5'], s['n_answerable'])} ({_fmt_pct(s['top5_rate'])})</td>"
                f"<td>{_fmt_ratio(s['source_top1'], s['n_answerable'])}</td>"
                f"<td>{_fmt_ratio(s['source_top5'], s['n_answerable'])}</td>"
                f"<td>{_fmt_pct(s['precision'])}</td>"
                f"<td>{_fmt_num(s['mrr'])}</td>"
                f"<td>{_fmt_ratio(s['abstention_correct'], s['n_unanswerable'])}</td>"
                f"<td>{'—' if s['false_confident'] is None else s['false_confident']}</td></tr>"
            )
        parts.append('</table></div>')

    parts.append('<h3>Alertas de evidência insuficiente (automática)</h3><div class="wrap"><table><tr><th>Modo</th><th>Correto</th><th>Falso</th><th>Omitido</th><th>Sem alerta correto</th></tr>')
    for m in modes:
        a = auto['alerts'][m]
        parts.append(f"<tr><td>{esc(MODE_NAMES.get(m, m))}</td><td>{a['correto']}</td><td>{a['falso']}</td><td>{a['omitido']}</td><td>{a['sem_alerta_correto']}</td></tr>")
    parts.append('</table></div>')

    parts.append('<h3>Avaliação automática por tema</h3><div class="wrap"><table><tr><th>Tema</th><th>Modo</th><th>Acerto@1</th><th>Acerto@{k}</th><th>Precisão@{k}</th><th>MRR@{k}</th><th>Abstenção</th></tr>'.replace('{k}', str(k)))
    for theme, by_mode in auto['by_theme'].items():
        for m in modes:
            s = by_mode[m]
            parts.append(
                f"<tr><td>{esc(theme)}</td><td>{esc(MODE_NAMES.get(m, m))}</td>"
                f"<td>{_fmt_ratio(s['top1'], s['n_answerable'])}</td>"
                f"<td>{_fmt_ratio(s['top5'], s['n_answerable'])}</td>"
                f"<td>{_fmt_pct(s['precision'])}</td><td>{_fmt_num(s['mrr'])}</td>"
                f"<td>{_fmt_ratio(s['abstention_correct'], s['n_unanswerable'])}</td></tr>"
            )
    parts.append('</table></div>')

    # 3. Avaliação humana
    parts.append('<h2>3. Avaliação humana (rubrica 0 / 1 / 2)</h2>')
    status_label = HUMAN_STATUS_LABELS.get(human['status'], human['status'])
    note_cls = 'aside' if human['status'] == 'completa' else 'aside class="warn"'
    parts.append(f"<{note_cls}>Status: <b>{esc(status_label)}</b> · "
                 f"Passagens avaliadas: <b>{cov['graded_passages']}/{cov['total_passages']}</b> "
                 f"(pendentes: {cov['pending_passages']}). "
                 "Nenhuma nota automática é convertida em nota humana.</aside>")

    if human['status'] != 'nao_avaliada':
        for label, stats_by_mode in human['summary'].items():
            parts.append(f'<h3>{esc(label)}</h3><div class="wrap"><table><tr><th>Modo</th><th>Avaliadas</th><th>Direta@1</th><th>Direta@{k}</th><th>Precisão@{k}</th><th>MRR@{k}</th><th>nDCG@{k}</th><th>Nota 0 (sem resp.)</th><th>Falsa direta</th></tr>')
            for m in modes:
                s = stats_by_mode[m]
                parts.append(
                    f"<tr><td>{esc(MODE_NAMES.get(m, m))}</td>"
                    f"<td>{s['n_answerable_evaluated']}/{s['n_answerable']}</td>"
                    f"<td>{_fmt_ratio(s['top1'], s['n_answerable_evaluated'])}</td>"
                    f"<td>{_fmt_ratio(s['top5'], s['n_answerable_evaluated'])}</td>"
                    f"<td>{_fmt_pct(s['precision'])}</td><td>{_fmt_num(s['mrr'])}</td>"
                    f"<td>{_fmt_num(s['ndcg'])}</td>"
                    f"<td>{_fmt_pct(s['unanswerable_zero_rate'])}</td>"
                    f"<td>{'—' if s['unanswerable_false_direct'] is None else s['unanswerable_false_direct']}</td></tr>"
                )
            parts.append('</table></div>')
        parts.append('<h3>Alertas de evidência insuficiente (humana)</h3><div class="wrap"><table><tr><th>Modo</th><th>Consultas avaliadas</th><th>Correto</th><th>Falso</th><th>Omitido</th><th>Sem alerta correto</th></tr>')
        for m in modes:
            al = human['alerts'][m]
            c = al['counts']
            parts.append(f"<tr><td>{esc(MODE_NAMES.get(m, m))}</td><td>{al['evaluated']}</td><td>{c['correto']}</td><td>{c['falso']}</td><td>{c['omitido']}</td><td>{c['sem_alerta_correto']}</td></tr>")
        parts.append('</table></div>')

    # 4. Referência preservada
    parts.append('<h2>4. Referência preservada (13 consultas originais)</h2>')
    parts.append(
        f"<p>As <b>{manifest['query_count']}</b> consultas originais permanecem intactas em "
        f"<code>{esc(manifest['files']['passage_eval'])}</code> e <code>{esc(manifest['files']['refined_eval'])}</code>, "
        f"com {manifest['judged_passages_base']} notas base e {manifest['judged_passages_refined']} notas refinadas.</p>"
    )
    if ref['report'] and 'Todas' in ref['report']['summary']:
        rep_all = ref['report']['summary']['Todas']
        parts.append(f"<p>Relatório carregado separadamente: <code>{esc(ref['report']['source_file'])}</code></p>")
        parts.append('<div class="wrap"><table><tr><th>Modo</th><th>Direta 1º</th><th>Direta top 5</th><th>Precisão@5</th><th>MRR@5</th><th>nDCG@5</th></tr>')
        for m, stats in rep_all.items():
            parts.append(
                f"<tr><td>{esc(MODE_NAMES.get(m, m))}</td>"
                f"<td>{esc('—' if stats.get('top1') is None else str(stats.get('top1')))}</td>"
                f"<td>{esc('—' if stats.get('top5') is None else str(stats.get('top5')))}</td>"
                f"<td>{_fmt_pct(stats.get('precision'))}</td>"
                f"<td>{_fmt_num(stats.get('mrr'))}</td>"
                f"<td>{_fmt_num(stats.get('ndcg'))}</td></tr>"
            )
        parts.append('</table></div>')
    else:
        parts.append('<p>Nenhum relatório externo das 13 consultas foi anexado (use <code>--reference-report</code> para exibir aqui sem misturar com o conjunto ampliado).</p>')

    # 5. Detalhe por consulta
    parts.append('<h2>5. Detalhe por consulta</h2>')
    for r in result['rows']:
        ans_badge = '<span class="badge ok">respondível</span>' if r['answerable'] else '<span class="badge partial">sem resposta</span>'
        parts.append(
            f"<article id='{esc(r['id'])}'><b>{esc(r['id'])} · {esc(r['category'])} · {esc(r['theme'])} · escopo: {esc(r['scope'])}</b> {ans_badge}"
            f"<h3>{esc(r['query'])}</h3><p>{esc(r['criterion'])}</p><div class='grid'>"
        )
        for m in modes:
            md = r['modes'][m]
            parts.append(f"<div><b>{esc(MODE_NAMES.get(m, m))}</b> · {md['latency_ms']:.2f} ms")
            if md['insufficient']:
                parts.append(' <span class="badge partial">alerta: insuficiente</span>')
            for idx, h in enumerate(md['hits'], 1):
                auto_badge = '<span class="badge ok">auto: alvo</span>' if h['auto_passage_match'] else (
                    '<span class="badge partial">auto: fonte</span>' if h['auto_source_match'] else '<span class="badge miss">auto: fora</span>'
                )
                hg = h.get('human_grade')
                if hg is None:
                    hum_badge = '<span class="badge na">humana: pendente</span>'
                elif hg == 2:
                    hum_badge = '<span class="badge ok">humana: 2</span>'
                elif hg == 1:
                    hum_badge = '<span class="badge partial">humana: 1</span>'
                else:
                    hum_badge = '<span class="badge miss">humana: 0</span>'
                if h['kind'] == 'document':
                    label = f"@{h['key']}" if h.get('key') else (h.get('relative_path') or 'documento')
                    loc = f"{label} · p. {h['page']}"
                else:
                    loc = h.get('relative_path') or 'nota'
                parts.append(
                    f"<details{' open' if idx == 1 else ''}><summary>{idx}º · {esc(loc)} · {auto_badge}{hum_badge}</summary>"
                    f"<small>id: {esc(h['passage_id'])} · tipo: {esc(h['kind'])} · score: {h['score']:.4f}</small>"
                    f"<p>{esc(h['text'])}</p></details>"
                )
            if not md['hits']:
                parts.append('<p><small>Nenhum trecho retornado.</small></p>')
            parts.append('</div>')
        parts.append('</div><a href="#inicio">Voltar ao início</a></article>')

    parts.append('</main></html>')
    target = out_dir / 'avaliacao_ampliada.html'
    target.write_text('\n'.join(parts), encoding='utf-8')
    return target
