"""Relatório reproduzível de consultas reais. Não altera o índice."""
import html
import json
from catalog import Catalog,ROOT
from desktop import EXAMPLES
from semantic import Search,Encoder

def evaluate(c):
    search=Search(c,Encoder())
    queries=[(q,None) for q in EXAMPLES]+[
      ('Como funciona o balanceamento de carga na atribuição de tarefas aos veículos?', 'cavalcanti2025'),
      ('O que acontece quando o veículo perde a conexão com o coordenador?', 'cavalcanti2025'),
    ]
    esc=html.escape
    report=[]
    for i,(q,key) in enumerate(queries):
        hits=search.find(q,5,key)
        report.append({'pergunta':q,'filtro':key,'resultados':hits})
        print(i+1,[(h['key'],h['page'],round(h['score'],3)) for h in hits[:3]])
    (c.root/'consultas.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),'utf8')
    doc="""<!doctype html><html lang="pt-BR"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Repertório · Testes da busca</title>
<style>
body{background:#f8f7f1;color:#19393c;margin:42px auto;padding:0 5%;max-width:900px;font:16px/1.6 system-ui}
b,a,summary{color:#106553}h1,h2{font-family:Georgia,serif;line-height:1.23;font-weight:normal}
h1{font-size:40px}h2{font-size:27px}details{background:white;border:1px solid #d2dfdb;border-radius:8px;padding:12px;margin:8px 0}
summary{cursor:pointer;font-weight:600}blockquote{margin:14px 6px;border-left:3px solid #e2b061;padding-left:16px;overflow-wrap:anywhere}
section{margin-top:38px}small{color:#47565d}
</style><b>REPERTÓRIO &nbsp; / &nbsp; BIBLIOTECA</b>
<h1>Perguntas em português, fontes em inglês</h1>
<p>A primeira passagem de cada busca aparece aberta. Clique nas demais para comparar.
O cosseno indica proximidade entre os textos. Confira a página antes de citar, especialmente quando houver OCR.
O número corresponde à página do arquivo PDF.</p><ol>"""
    for i,r in enumerate(report):
        doc+=f'<li><a href="#q{i}">{esc(r["pergunta"])}</a></li>'
    doc+='</ol>'
    for i,r in enumerate(report):
        doc+=f'<section id="q{i}"><b>{i+1:02} · {esc(r["filtro"] or "Todo o acervo")}</b><h2>{esc(r["pergunta"])}</h2>'
        for j,h in enumerate(r['resultados']):
            url=f'pdf/{h["item"]}.pdf#page={h["page"]}'
            opened=' open' if j==0 else ''
            doc+=f"""<details{opened}><summary>{j+1} · @{esc(h['key'])} · p. {h['page']} · cosseno {h['score']:.3f}</summary>
            <small>{esc(h['title'])} · {esc(h['mode'])}</small>
            <blockquote lang="en">{esc(h['text'])}</blockquote>
            <a href="{url}" target="_blank" rel="noopener">Conferir no PDF</a></details>"""
        doc+='</section>'
    (c.root/'testes.html').write_text(doc+'</html>',encoding='utf-8')


if __name__=='__main__':
    catalog=Catalog(ROOT/'data')
    try:
        evaluate(catalog)
    finally:
        catalog.db.close()
