"""Relatório local autocontido com referências aos PDFs do catálogo."""
from html import escape as esc
from passage_eval import MODES

NAMES=['Semântica','Híbrida','Híbrida + Cross-Encoder']
LABELS=['Sem apoio','Parcial','Direta']

def render(root,result):
    rows=result['rows']
    html="""<!doctype html><html lang="pt-BR"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Repertório · Relevância por trecho</title>
<style>
*{box-sizing:border-box}body{font:16px/1.56 system-ui;margin:0;background:#f6f7f3;color:#162f37}
main{max-width:1440px;margin:auto;padding:4vw}header{border-bottom:1px solid #a9bfba;padding-bottom:14px}
a,b,summary{color:#125b53}h1,h2{font:normal 2.6em/1.17 Georgia,serif;max-width:900px}
h2{font-size:1.7em;margin:1em 0 .6em}h3{font-size:16px}p{max-width:920px}
.top{overflow:auto}table{border-collapse:collapse;width:100%;font-variant-numeric:tabular-nums}
td,th{text-align:center;padding:10px 7px;border-bottom:1px solid #cbd7d3}
td:first-child,th:first-child{text-align:left}th{font-size:14px}td a{text-decoration:none}td a:hover{text-decoration:underline}
.grid{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:16px}
details{background:white;border:1px solid #d7dedb;border-radius:9px;padding:11px;margin:8px 0;overflow-wrap:anywhere}
summary{cursor:pointer;font-weight:600}small{color:#476361;display:block}section{margin:55px 0;border-top:2px solid #accaBD;padding-top:15px}
em{font:600 13px system-ui;display:inline-block;border-radius:6px;padding:4px 7px;white-space:nowrap}
.g2{color:#11553d;background:#cceede}.g1{color:#704806;background:#ffebba}.g0{color:#6e4141;background:#f4dfda}
.note{padding:14px 20px;border-left:4px solid #007766;background:#e3eee9}
@media(max-width:900px){.grid{grid-template-columns:1fr}body{font-size:14px}td{padding:5px}}
</style><main id="inicio"><header><b>REPERTÓRIO &nbsp; / &nbsp; FASE 3</b> &nbsp; · &nbsp;
<a href="relevancia.json">Dados e notas em JSON</a></header>
<h1>O trecho responde à pergunta?</h1>
<p>13 perguntas em português · 7 artigos em inglês · 5 páginas distintas por método. O Cross-Encoder lê a pergunta junto com cada um dos 24 primeiros trechos híbridos antes de agrupar por página.</p>
<p class="note">A nota 2 exige uma resposta direta ao critério da pergunta. A nota 1 indica apoio parcial. A nota 0 indica que a passagem não sustenta a resposta. Cada par pergunta–trecho recebeu uma única nota do assistente, reutilizada entre métodos. Avaliação exploratória, sem revisão independente.</p>"""
    for group,stats in result['summary'].items():
        n={'Todas':13,'Originais':9,'Técnicas':4}[group]
        html+=f'<h2>{group} · {n} perguntas</h2><div class="top"><table><tr><th>Busca</th><th>Página 1º</th><th>Página top 5</th><th>Direta 1º</th><th>Direta top 5</th><th>Precisão@5</th><th>MRR@5</th><th>nDCG@5</th></tr>'
        for label,m in zip(NAMES,MODES):
            s=stats[m]
            html+=f"""<tr><td>{label}</td><td>{s['page1']}/{n}</td><td>{s['page5']}/{n}</td><td>{s['top1']}/{n}</td><td>{s['top5']}/{n}</td><td>{s['precision']:.1%}</td><td>{s['mrr']:.3f}</td><td>{s['ndcg']:.3f}</td></tr>"""
        html+='</table></div>'
    html+="""<details><summary>Como interpretar</summary>
    <p>Página usa as referências da comparação anterior, que não são exaustivas. Direta indica perguntas com pelo menos uma nota 2 na posição ou faixa. Precisão é a fração de passagens com nota 2. MRR é a média do inverso da primeira posição com nota 2, ou zero quando ausente.</p>
    <p>nDCG considera também as parciais. Os ganhos de 0, 1 e 2 são 0, 1 e 3. A ordenação ideal usa apenas a união dos trechos únicos recuperados pelos três métodos para a pergunta e exclui perguntas sem ganho possível. Uma correspondência de página pode apontar para uma passagem irrelevante. Uma passagem útil pode estar em outra página.</p>
    <p>As escalas de cosseno, RRF e logit diferem. O logit do Cross-Encoder não é uma probabilidade de acerto. A classificação pode variar por interpretação. Verifique a fonte, sobretudo em trechos de OCR.</p></details>
    <h2>Primeiro trecho de cada busca</h2><div class="top"><table><tr><th>Pergunta</th><th>Semântica</th><th>Híbrida</th><th>Cross-Encoder</th></tr>"""
    def badge(g):
        return f'<em class="g{g}">{g} · {LABELS[g]}</em>'
    for i,row in enumerate(rows,1):
        html+=f'<tr><td><a href="#q{i}">{i}. {esc(row["q"])}</a></td>'+''.join('<td>'+badge(row[m][0]['grade'])+'</td>' for m in MODES)+'</tr>'
    html+='</table></div>'
    for i,row in enumerate(rows,1):
        key,pages,_=row['target']
        html+=f"""<section id="q{i}"><b>{i:02} / {esc(row['filter'] or 'Todo o acervo')}</b>
        <h2>{esc(row['q'])}</h2><p>{esc(row['criterion'])}</p><small>Referência anterior · @{esc(key)} · p. {', '.join(map(str,pages))}</small><div class="grid">"""
        for title,m in zip(NAMES,MODES):
            html+=f'<div><h3>{title}</h3>'
            for j,h in enumerate(row[m],1):
                score={'semantic':'score','hybrid':'rrf','cross':'logit'}[m]
                extra=f" · trecho híbrido #{h['hybrid_chunk_rank']}" if m=='cross' else ''
                label={'semantic':'Cosseno','hybrid':'RRF','cross':'Logit'}[m]
                html+=f"""<details{' open' if j==1 else ''}><summary>{j}. {badge(h['grade'])} @{esc(h['key'])} · p. {h['page']}</summary>
                <small>{label} {h[score]:.4f}{extra} · {esc(h['mode'])}</small><p lang="en">{esc(h['text'])}</p>
                <a href="pdf/{esc(h['item'])}.pdf#page={h['page']}" target="_blank" rel="noopener">Ver página no PDF</a></details>"""
            html+='</div>'
        html+='</div><a href="#inicio">Voltar ao resumo</a></section>'
    (root/'relevancia.html').write_text(html+'</main></html>',encoding='utf8')
