"""Preserva a comparação anterior e avalia a mesma passagem uma vez por pergunta."""
from pathlib import Path
import json
import math
import time
from catalog import Catalog,ROOT
from semantic import Search,Encoder
from compare import rank
from library import checksum
from reranker import MODEL,VERSION,POOL

MODES=('semantic','hybrid','cross')
RUBRIC=[
    "Mostra qual critério o Midd4VC usa para selecionar o veículo.",
    "Descreve uma regra de escolha do executor, como carga ou tempo de conexão.",
    "Explica uma ação de escalonamento que reduz o consumo de energia.",
    "Explica como reunir ou oferecer capacidade computacional de veículos estacionados.",
    "Dá uma razão para a baixa adoção do Scrum em grandes empresas de tecnologia.",
    "Apresenta valor, fórmula ou condição de custo que compara as duas soluções.",
    "Descreve ao menos um risco concreto de segurança ou privacidade veicular.",
    "Explica como o Midd4VC distribui a carga, com o mecanismo de escolha.",
    "Explicita a resposta do sistema à desconexão. Timeout ou reenvio isolado é parcial.",
    "Expande a sigla LJAS ou explica inequivocamente o seu mecanismo.",
    "Explica a lógica do SCOCC, além de mencionar resultados ou seu objetivo.",
    "Descreve como ocorre a reconexão MQTT. Só mencionar que existe lógica é parcial.",
    "Explica como o investimento de capital afeta o custo comparativo."
]

def passage_id(hit):
    return checksum((hit['item']+'|'+str(hit['page'])+'|'+hit['text']).encode())[:16]

def collect(c):
    old=json.loads((c.root/'comparacao.json').read_text('utf8'))
    assert len(old)==len(RUBRIC)
    engine=Search(c,Encoder())
    for i,r in enumerate(old,1):
        for mode in MODES[:2]:
            new=engine.find(r['q'],5,r['filter'],hybrid=mode=='hybrid')
            if list(map(passage_id,new))!=list(map(passage_id,r[mode])):
                raise ValueError(f'Acervo ou referência incompatível na consulta {i}')
        start=time.perf_counter()
        r['cross']=engine.find(r['q'],5,r['filter'],rerank=True)
        r['seconds']=time.perf_counter()-start
        r['cross_rank']=rank(r['cross'],r['target'])
        print(i,round(r['seconds'],2),flush=True)
    (c.root/'tripla.json').write_text(json.dumps(old,ensure_ascii=False,indent=2),'utf8')


def pool(row):
    return sorted({passage_id(h):h for m in MODES for h in row.get(m,[])}.items())


def stats(rows,mode):
    def mean(vals):return sum(vals)/len(vals)
    def gain(gs):return sum((2**g-1)/math.log2(i+2) for i,g in enumerate(gs))
    lists=[[h['grade'] for h in r[mode]] for r in rows]
    quotients=[]
    for row,gs in zip(rows,lists):
        ideal=gain(sorted([h['grade'] for _,h in pool(row)],reverse=True)[:5])
        if ideal:
            quotients.append(gain(gs)/ideal)
    return dict(top1=sum(gs[0]==2 for gs in lists),top5=sum(2 in gs for gs in lists),
        page1=sum(r[mode+'_rank']==1 for r in rows),page5=sum(bool(r[mode+'_rank']) for r in rows),
        mrr=mean([next((1/i for i,g in enumerate(gs,1) if g==2),0) for gs in lists]),
        precision=mean([gs.count(2)/len(gs) for gs in lists]),
        ndcg=mean(quotients) if quotients else None,ndcg_n=len(quotients))


def report(root):
    rows=json.loads((root/'tripla.json').read_text('utf8'))
    grades=json.loads(Path(__file__).with_name('judgments.json').read_text('utf8'))
    for i,r in enumerate(rows,1):
        r['criterion']=RUBRIC[i-1]
        for m in MODES:
            for h in r[m]:
                h['grade']=grades[str(i)][passage_id(h)]
                if h['grade'] not in (0,1,2):raise ValueError('Nota inválida')
    summary={label:{m:stats(part,m) for m in MODES} for label,part in [
        ('Todas',rows),('Originais',rows[:9]),('Técnicas',rows[9:])]}
    result=dict(model=MODEL,revision=VERSION,candidates=POOL,summary=summary,rows=rows)
    (root/'relevancia.json').write_text(json.dumps(result,ensure_ascii=False,indent=2),'utf8')
    print(summary['Todas'])
    from relevance_view import render
    render(root,result)


if __name__=='__main__':
    import sys
    if '--coletar' in sys.argv:
        c=Catalog(ROOT/'data')
        try: collect(c)
        finally: c.db.close()
    else:
        report(ROOT/'data')
