"""Comparação local. Preserva os resultados anteriores em consultas.json."""
import json
from catalog import Catalog,ROOT
from semantic import Search,Encoder
from hybrid import expand

# Páginas de referência selecionadas manualmente. Não são exaustivas.
TARGETS=[
 ('cavalcanti2025',[4],'Critério de atribuição no Midd4VC.'),
 ('gong2023',[6,7],'Seleção de trabalhadores e algoritmo de escalonamento.'),
 ('gong2023',[2,6,13],'Estratégias para reduzir consumo de energia.'),
 ('balen2023',[1,3,4],'Uso de veículos parados em estacionamentos.'),
 ('oroszScrum',[22],'Autonomia das equipes e adoção de Scrum.'),
 ('patane2025',[10,11,12],'Comparação de custos e economia estimada.'),
 ('whaiduzzaman2014',[12,13,14,15,16,18],'Discussão dos riscos de segurança e privacidade.'),
 ('cavalcanti2025',[4],'Definição da estratégia de distribuição de carga.'),
 ('cavalcanti2025',[3],'Reconexão, timeout e reenvio. A página não garante um comportamento para toda queda.'),
]
EXTRA=[
 ('O que significa LJAS?',('cavalcanti2025',[4],'Definição de LJAS.')),
 ('Como funciona o algoritmo SCOCC?',('gong2023',[6,7],'Descrição do algoritmo.')),
 ('Como o MQTT trata a reconexão no Midd4VC?',('cavalcanti2025',[3],'Cliente MQTT e lógica de reconexão.')),
 ('Qual o papel do CAPEX na comparação de custos?',('patane2025',[10,11],'Investimento e análise de custos.')),
]

def rank(hits,target):
    return next((i for i,h in enumerate(hits,1) if h['key']==target[0] and h['page'] in target[1]),None)

def metrics(rows,mode):
    pos=[row[mode+'_rank'] for row in rows]
    return [sum(bool(x and x<=k) for x in pos) for k in [1,3,5]]+[round(sum(1/x for x in pos if x)/len(pos),3)]

def run(c):
    engine=Search(c,Encoder())
    old=json.loads((c.root/'consultas.json').read_text('utf8'))
    if len(old)!=len(TARGETS):
        raise ValueError('Conjunto de consultas incompatível')
    tests=[(r['pergunta'],r['filtro'],t,r['resultados']) for r,t in zip(old,TARGETS)]
    tests.extend((q,None,t,None) for q,t in EXTRA)
    rows=[]
    for i,(q,key,target,previous) in enumerate(tests,1):
        a=engine.find(q,5,key)
        b=engine.find(q,5,key,hybrid=True)
        if previous and [(h['item'],h['page'],h['text']) for h in previous]!=[(h['item'],h['page'],h['text']) for h in a]:
            raise ValueError(f'Busca anterior mudou na consulta {i}. Confira o acervo e o modelo.')
        row=dict(q=q,filter=key,target=target,terms=expand(q),semantic=a,hybrid=b,
                 semantic_rank=rank(a,target),hybrid_rank=rank(b,target))
        rows.append(row)
        print(i,row['semantic_rank'],row['hybrid_rank'],b[0]['key'],b[0]['page'],b[0]['text'][:88])
    for part in (rows[:9],rows[9:]):
        print([metrics(part,m) for m in ('semantic','hybrid')])
    (c.root/'comparacao.json').write_text(json.dumps(rows,ensure_ascii=False,indent=2),'utf8')
    from comparison_view import render
    render(c,rows,metrics)
    return rows

if __name__=='__main__':
    c=Catalog(ROOT/'data')
    try:
        run(c)
    finally:
        c.db.close()
