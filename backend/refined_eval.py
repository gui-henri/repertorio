"""Comparação pareada com o relatório de três métodos preservado."""
from passage_eval import ROOT, Catalog, Search, Encoder, passage_id, MODES
from compare import rank
import json, time, math, statistics
from pathlib import Path

ALL=(*MODES,'refined')
LABELS=Path(__file__).with_name('refined_grades.json')

def collect(c):
    old=json.loads((c.root/'relevancia.json').read_text('utf8'))
    s=Search(c,Encoder())
    if len(old['rows'])!=13:raise ValueError('Esperadas as 13 perguntas originais')
    for i,r in enumerate(old['rows'],1):
        start=time.perf_counter()
        hits=s.find(r['q'],5,r['filter'],refined=True)
        r['refined_seconds']=time.perf_counter()-start
        if len(hits)!=5:raise ValueError('Conjunto incompleto')
        r['refined']=hits
        r['refined_rank']=rank(hits,r['target'])
        print(i,round(r['refined_seconds'],2),flush=True)
    (c.root/'refined_raw.json').write_text(json.dumps(old['rows'],ensure_ascii=False,indent=2),'utf8')


def dcg(gs):
    return sum((2**g-1)/math.log2(i+2) for i,g in enumerate(gs))


def summarize(rows,m):
    scores=[[h['grade'] for h in r[m]] for r in rows]
    n=len(rows)
    values=[]
    for r,g in zip(rows,scores):
        pool={passage_id(h):h['grade'] for method in ALL for h in r[method]}
        best=dcg(sorted(pool.values(),reverse=True)[:5])
        if best:values.append(dcg(g)/best)
    return dict(n=n,top1=sum(g[0]==2 for g in scores),top5=sum(2 in g for g in scores),
        page1=sum(r[m+'_rank']==1 for r in rows),page5=sum(bool(r[m+'_rank']) for r in rows),
        direct=sum(g.count(2) for g in scores),precision=sum(g.count(2) for g in scores)/(5*n),
        mrr=sum(next((1/i for i,v in enumerate(g,1) if v==2),0) for g in scores)/n,
        ndcg=statistics.mean(values) if values else None)


def alerts(rows):
    counts={'correto':0,'falso':0,'omitido':0,'sem_alerta_correto':0}
    for row in rows:
        warning=row['refined'][0]['insufficient']
        helpful=any(h['grade']==2 for h in row['refined'])
        counts[('falso' if helpful else 'correto') if warning else
               ('sem_alerta_correto' if helpful else 'omitido')]+=1
    return counts


def report(root):
    rows=json.loads((root/'refined_raw.json').read_text('utf8'))
    labels=json.loads(LABELS.read_text('utf8'))
    for i,r in enumerate(rows,1):
        known={passage_id(h):h['grade'] for m in MODES for h in r[m]}
        for h in r['refined']:
            key=passage_id(h)
            grade=labels[str(i)][key]
            if grade not in (0,1,2) or grade!=known.get(key,grade):raise ValueError((i,key))
            h['grade']=grade
    groups={'Todas':rows,'Originais':rows[:9],'Técnicas':rows[9:]}
    summary={k:{m:summarize(part,m) for m in ALL} for k,part in groups.items()}
    data=dict(summary=summary,alerts=alerts(rows),rows=rows)
    print(summary['Todas'],data['alerts'])
    (root/'refinado.json').write_text(json.dumps(data,ensure_ascii=False,indent=2),'utf8')
    from refined_view import render
    render(root,data)


if __name__=='__main__':
    import sys
    if '--coletar' in sys.argv:
        c=Catalog(ROOT/'data')
        try:collect(c)
        finally:c.db.close()
    else: report(ROOT/'data')
