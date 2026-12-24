"""Catálogo estático local, regenerável a partir do banco."""
import json
from html import escape as esc
from urllib.parse import quote

PAGE = """<!doctype html><html lang="pt-BR"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Repertório · Biblioteca</title>
<style>
*{box-sizing:border-box}body{background:#f7f7f1;color:#172f32;font:16px/1.55 system-ui;margin:0}
main{max-width:1000px;padding:4vw;margin:auto}header,nav,footer{display:flex;gap:12px;align-items:center;flex-wrap:wrap}
header{justify-content:space-between;border-bottom:1px solid #b9ccc4;padding-bottom:16px}
b,small{color:#146450;font-weight:650}b{letter-spacing:2px;font-size:13px}
h1,h2{font-family:Georgia,serif;font-weight:400;line-height:1.2}h1{font-size:46px;margin:32px 0 8px}
h2{margin:8px 0;font-size:24px}a{color:#076350;font-weight:600}
input,button{background:white;border:1px solid #aabcb5;border-radius:8px;padding:10px 14px;font:inherit;color:inherit}
input{width:100%;padding:15px;margin:20px 0 14px}button{cursor:pointer;font-size:14px}
button[aria-pressed=true]{background:#134f47;color:white}article{border-top:1px solid #c5d4cd;padding:22px 0}
small{font-size:13px}p{margin:6px 0 10px;color:#415758}footer{font-size:14px}summary{cursor:pointer}
pre{white-space:pre-wrap;overflow-wrap:anywhere;background:white;padding:16px;border-radius:8px}
code{font-size:14px;color:#624c14}#total{margin:18px 0 12px;font-size:14px}
</style><main><header><b>REPERTÓRIO &nbsp; / &nbsp; BIBLIOTECA LOCAL</b><a href="referencias.bib" download>Baixar BibTeX</a></header>
<h1>Meu acervo</h1><p>Pesquise títulos, autores, chaves, DOI e o conteúdo das notas.</p>
<input type="search" id="q" aria-label="Pesquisar acervo" placeholder="Ex.: Midd4VC, Patanè, redundância…">
<nav><button aria-pressed="true" data-k="">Tudo</button><button data-k="pdf">Artigos com PDF</button>
<button data-k="note">Notas</button><button data-k="ref">Referências sem PDF</button></nav>
<p id="total" aria-live="polite"></p>
"""
SCRIPT = """</main><script>
const q=document.querySelector('#q'),buttons=[...document.querySelectorAll('button')];
let filter='';
const norm=s=>s.normalize('NFD').replace(/[\u0300-\u036f]/g,'').toLowerCase();
function run(){let n=0;const terms=norm(q.value).trim().split(/\\s+/);
for(const a of document.querySelectorAll('article')){
 a.hidden=!!((filter&&filter!==a.dataset.k)||!terms.every(t=>norm(a.textContent).includes(t)));
 if(!a.hidden)n++}
document.getElementById('total').textContent=n===1?'1 resultado':n+' resultados'}
buttons.forEach(b=>b.onclick=()=>{filter=b.dataset.k;buttons.forEach(x=>x.setAttribute('aria-pressed',String(x===b)));run()});
q.oninput=run;run()</script></html>"""


def render(c):
    cards=[]
    docs={}
    out=c.root/'pdf'
    out.mkdir(exist_ok=True)
    for path,kind,n,title,keys in c.rows():
        if kind=='bibliography':
            continue
        item,_=c.find(path)
        raw=c.read_version(item,n)
        if kind=='note':
            cards.append((1,title,f'<article data-k="note"><small>NOTA · v{n}</small><h2>{esc(title)}</h2>'
                          f'<code>{esc(keys)}</code><details><summary>Ler nota</summary><pre>{esc(raw.decode("utf-8-sig"))}</pre></details></article>'))
        else:
            file=out/f'{item}.pdf'
            if not file.exists() or file.read_bytes()!=raw:
                file.write_bytes(raw)
            link=f'<a href="pdf/{file.name}" target="_blank" rel="noopener">Abrir PDF</a>'
            if keys:
                docs.setdefault(keys,[]).append(link)
            else:
                cards.append((0,title,f'<article data-k="pdf"><small>SEM REFERÊNCIA</small><h2>{esc(title)}</h2>{link}</article>'))
    for key,title,meta,raw in c.db.execute('SELECT citation_key,title,metadata,bibtex FROM work'):
        f=json.loads(meta)
        category='pdf' if key in docs else 'ref'
        links=' '.join(docs.get(key,[]))
        if f.get('doi'):
            links+=f' <a href="https://doi.org/{quote(f["doi"])}">DOI</a>'
        elif f.get('url','').startswith('https://'):
            links+=f' <a href="{esc(f["url"])}">Fonte</a>'
        venue=next((f[k] for k in ('journal','booktitle','howpublished') if k in f),'Referência')
        year=f.get('year','s.d.')
        cards.append((0 if category=='pdf' else 2,title,f'<article data-k="{category}"><small>{esc(year)} · {esc(venue)}</small>'
                      f'<h2>{esc(title)}</h2><p>{esc(f.get("author","").replace(" and "," · "))}</p>'
                      f'<footer><code>@{esc(key)}</code>{links}</footer><details><summary>BibTeX</summary><pre>{esc(raw)}</pre></details></article>'))
    (c.root/'index.html').write_text(PAGE+'\n'.join(x[2] for x in sorted(cards))+SCRIPT,encoding='utf-8')
