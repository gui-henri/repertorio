from html import escape as esc
from refined_eval import ALL

NAMES=['Semântica','Híbrida','Cross-Encoder','Refinada']

def render(root,d):
    html="""<!doctype html><html lang="pt-BR"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Repertório · Comparação dos quatro métodos</title>
<style>
*{box-sizing:border-box}body{background:#f6f7f2;color:#19333a;margin:0;font:16px/1.55 system-ui}
main{max-width:1260px;margin:auto;padding:4vw}a,b,summary{color:#106151}h1,h2{font:normal 2.4em/1.2 Georgia,serif;max-width:960px}h2{font-size:1.65em}p{max-width:920px}
table{border-collapse:collapse;width:100%;font-variant-numeric:tabular-nums}td,th{padding:10px 5px;text-align:center;border-bottom:1px solid #ccdbd5}th{font-size:.87em}td:first-child,th:first-child{text-align:left}td a{text-decoration:none}
.wrap{overflow:auto}details{background:white;border:1px solid #d7dfdb;border-radius:8px;padding:10px;margin:7px 0;overflow-wrap:anywhere}summary{cursor:pointer}
.grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:18px}article{border-top:2px solid #a8c6bc;margin:44px 0;padding-top:16px}
span{display:inline-block;padding:2px 6px;border-radius:4px;margin:1px;font-size:13px;font-weight:bold}
.g0{background:#f9dede;color:#853936}.g1{background:#f8e7bf;color:#815700}.g2,mark{color:#144d41;background:#d5efe5}
small{display:block;color:#476461}aside{padding:14px;border-left:4px solid #147665;background:#e4f0ea}
@media(max-width:820px){.grid{grid-template-columns:1fr}body{font-size:14px}}
</style><main id="inicio"><b>REPERTÓRIO · FASE 3</b> &nbsp; <a href="refinado.json">Dados e notas</a> · <a href="relevancia.html">Ensaio anterior</a>
<h1>Qual busca recupera evidência direta?</h1>
<p>13 perguntas · 7 artigos · 4 métodos · 260 resultados. Os três primeiros preservam os trechos e as notas do ensaio anterior. A busca refinada agrega contexto e pode mostrar dois trechos na mesma página.</p>
<aside>O modo refinado oferece mais respostas diretas entre as cinco opções, mas acerta menos vezes de primeira. Compare o <a href="#q8">balanceamento de carga</a> e os <a href="#q6">custos de 5G</a>.</aside>"""
    for label,stats in d['summary'].items():
        html+=f'<h2>{label} · {stats["cross"]["n"]} perguntas</h2><div class="wrap"><table><tr><th>Método</th><th>Página 1º</th><th>Página top 5</th><th>Direta 1º</th><th>Direta top 5</th><th>Precisão@5</th><th>MRR@5</th><th>nDCG@5</th></tr>'
        for name,m in zip(NAMES,ALL):
            s=stats[m]
            html+=f"""<tr><td>{name}</td><td>{s['page1']}</td><td>{s['page5']}</td><td>{s['top1']}</td><td>{s['top5']}</td><td>{s['precision']:.1%}</td><td>{s['mrr']:.3f}</td><td>{s['ndcg']:.3f}</td></tr>"""
        html+='</table></div>'
    html+="""<details><summary>Critérios e limites da comparação</summary>
    <p>Página conta perguntas com uma página-alvo da lista original. Direta conta perguntas com uma passagem de nota 2. Precisão é a fração dos resultados com nota 2. MRR é a média do inverso da posição da primeira nota 2, ou zero na ausência.</p>
    <p>O nDCG@5 foi recalculado para os quatro métodos usando como referência a união atual dos textos distintos por pergunta. Ganhos 0, 1 e 3 para notas 0, 1 e 2. O valor não é diretamente comparável ao do ensaio anterior, que tinha um conjunto ideal menor.</p>
    <p>As notas do assistente seguem a mesma rubrica, sem revisão independente. O texto avaliado inclui o contexto visível. As passagens refinadas são mais longas e podem ter sobreposição. Os quatro ajustes foram avaliados em conjunto. Não há estimativa isolada do efeito de cada mudança.</p></details>
    <h2>Quando faltou evidência?</h2>
    <p>O aviso aparece se todos os resultados exibidos têm logit negativo. Comparamos o aviso com a ausência de nota 2 entre os cinco resultados. É uma heurística de afinidade, sem garantia de verificação de uma afirmação.</p>
    <p>Alertas corretos em <a href="#q6">5G</a> e <a href="#q9">perda de conexão</a>. Alerta indevido em <a href="#q13">CAPEX</a>. Faltou aviso em <a href="#q12">MQTT</a>. As outras nove consultas trouxeram pelo menos uma resposta direta sem alerta.</p>
    <h2>Notas por ordem de recuperação</h2>
    <p><span class="g2">2 · direta</span> <span class="g1">1 · parcial</span> <span class="g0">0 · sem apoio</span> Cada sequência vai do primeiro ao quinto resultado. Escolha uma pergunta para comparar os trechos.</p>
    <div class="wrap"><table><tr><th>Pergunta</th>"""+''.join(f'<th>{name}</th>' for name in NAMES)+'</tr>'
    def badge(h):
        return f'<span class="g{h["grade"]}">{h["grade"]}</span>'
    for i,r in enumerate(d['rows'],1):
        html+=f'<tr><td><a href="#q{i}">{i}. {esc(r["q"])}</a></td>'
        for m in ALL:
            html+='<td style="white-space:nowrap">'+''.join(map(badge,r[m]))+'</td>'
        html+='</tr>'
    html+='</table></div>'
    for i,r in enumerate(d['rows'],1):
        html+=f'<article id="q{i}"><b>{i:02} · {esc(r["filter"] or "Todo o acervo")}</b><h2>{esc(r["q"])}</h2><p>{esc(r["criterion"])}</p>'
        if r['refined'][0]['insufficient']:html+='<aside>O modo refinado sinalizou possível evidência insuficiente.</aside>'
        html+='<div class="grid">'
        for m,name in zip(ALL,NAMES):
            html+=f'<div><b>{name}</b>'
            for j,h in enumerate(r[m],1):
                content=esc(h['text'])
                if m=='refined':
                    content=esc(h['before'])+' <mark>'+esc(h['core'])+'</mark> '+esc(h['after'])
                html+=f"""<details{' open' if j==1 else ''}><summary>{j}º · {badge(h)} @{esc(h['key'])} · p. {h['page']}</summary>
                <small>{esc(h['mode'])} · {esc(h.get('section',''))}</small><p lang="en">{content}</p>
                <a href="pdf/{esc(h['item'])}.pdf#page={h['page']}" target="_blank" rel="noopener">Conferir no PDF</a></details>"""
            html+='</div>'
        html+='</div><a href="#inicio">Voltar ao resumo</a></article>'
    (root/'refinado.html').write_text(html+'</main></html>',encoding='utf8')
