from html import escape as e


def render(c,rows,metrics):
    doc="""<!doctype html><html lang="pt-BR"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Repertório · Comparação das buscas</title>
<style>
body{margin:0;background:#f6f6ef;color:#19383b;font:16px/1.55 system-ui}
main{max-width:1120px;margin:auto;padding:4vw}h1,h2{font:normal 2.5em/1.12 Georgia,serif;margin:16px 0}
h2{font-size:1.7em}h3{margin:12px 0}b,a,summary{color:#125c50}
table{border-collapse:collapse;width:100%;font-variant-numeric:tabular-nums}td,th{text-align:center;padding:9px;border-bottom:1px solid #ccd7d1}
td:first-child,th:first-child{text-align:left}
.grid{display:grid;grid-template-columns:1fr 1fr;gap:18px}
details{background:white;border:1px solid #d7e0db;border-radius:8px;padding:12px;margin:7px 0;overflow-wrap:anywhere}
summary{cursor:pointer;font-weight:600}article{margin:40px 0;border-top:2px solid #bccfc6;padding-top:18px}
small{color:#4e6566}mark{color:#175145;background:#c7ebdb;border-radius:4px;padding:2px 5px}
section{overflow:auto}aside{padding:16px;background:#e1ede7;border-left:4px solid #236856}
@media(max-width:750px){.grid{display:block}body{font-size:14px}td,th{padding:6px}}
</style><main id="inicio"><b>REPERTÓRIO &nbsp; / &nbsp; FASE 3</b><h1>Qual busca encontra a página certa?</h1>
<p>Compare os mesmos sete artigos em inglês. Cada consulta recupera cinco páginas distintas por método.
O destaque indica uma das páginas de referência escolhidas manualmente para aquela pergunta.</p>
<aside>Uma página pode conter a evidência e ainda assim o trecho escolhido não responder à pergunta.
Abra as passagens para avaliar a qualidade. A lista de páginas é parcial e este ensaio é exploratório.</aside>"""
    for label,part,base in [('Perguntas originais',rows[:9],0),('Testes adicionais de vocabulário técnico',rows[9:],9)]:
        doc+=f'<h2>{label}</h2><section><table><tr><th>Método</th><th>Top 1</th><th>Top 3</th><th>Top 5</th><th>MRR@5</th></tr>'
        for mode,name in [('semantic','Semântica'),('hybrid','Híbrida')]:
            a,b,d,m=metrics(part,mode)
            doc+=f'<tr><td>{name}</td><td>{a}/{len(part)}</td><td>{b}/{len(part)}</td><td>{d}/{len(part)}</td><td>{m:.3f}</td></tr>'
        doc+='</table><br><table><tr><th>Primeira posição que atinge a referência</th><th>Semântica</th><th>Híbrida</th></tr>'
        for i,r in enumerate(part,base+1):
            doc+=f"""<tr><td><a href="#q{i}">{i}. {e(r['q'])}</a></td><td>{r['semantic_rank'] or '—'}</td><td>{r['hybrid_rank'] or '—'}</td></tr>"""
        doc+='</table></section>'
    doc+="""<p>O traço indica ausência nos cinco primeiros. MRR@5 é a média do inverso da primeira posição relevante, com zero para ausência. Quanto maior, melhor.</p>
    <p>A busca híbrida usa expansão por glossário, SQLite FTS5 com BM25 e soma de posições recíprocas ponderadas por trecho.
    RRF = 1/(15 + posição semântica) + 0,55/(15 + posição lexical). Sem ocorrência lexical, a segunda parcela é zero.
    Posições são calculadas antes de agrupar os trechos por página. Os valores de RRF e cosseno têm escalas diferentes.</p>"""
    for i,r in enumerate(rows,1):
        key,pages,reason=r['target']
        doc+=f"""<article id="q{i}"><b>{i:02} &nbsp; / &nbsp; {e(r['filter'] or 'Todo o acervo')}</b>
        <h2>{e(r['q'])}</h2><p><mark>@{e(key)} · p. {', '.join(map(str,pages))}</mark> {e(reason)}</p>
        <small>Termos para BM25 · {e(', '.join(r['terms']))}</small><div class="grid">"""
        for mode,name in [('semantic','Semântica'),('hybrid','Híbrida')]:
            doc+=f'<div><h3>{name}</h3>'
            for j,h in enumerate(r[mode],1):
                select=h['key']==key and h['page'] in pages
                ref=f'@{e(h["key"])} · p. {h["page"]}'
                if select:ref='<mark>'+ref+'</mark>'
                value=f"Cosseno {h['score']:.3f}"
                if mode=='hybrid':
                    value=f"RRF {h['rrf']:.5f} · E5 #{h['semantic_rank']} · BM25 {h['lexical_rank'] or '—'}"
                doc+=f"""<details{' open' if j==1 else ''}><summary>{j}. {ref}</summary>
                <small>{value} · {e(h['mode'])}</small><p lang="en">{e(h['text'])}</p>
                <a href="pdf/{e(h['item'])}.pdf#page={h['page']}" target="_blank" rel="noopener">Conferir no PDF</a></details>"""
            doc+='</div>'
        doc+='</div><a href="#inicio">Voltar ao resumo</a></article>'
    (c.root/'comparacao.html').write_text(doc+'</main></html>',encoding='utf8')
