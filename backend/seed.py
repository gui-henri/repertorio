"""Carga inicial explícita. Nunca varre documentos pessoais."""
from catalog import Catalog, ROOT
import re

ARTICLES = {
    'balen2023':'integrating vehicular clouds.pdf',
    'cavalcanti2025':'midd4vc.pdf',
    'patane2025':'Vehicular Cloud Computing - alternative to Edge Computing - 2025.pdf',
    'boukerche2018':'vehicular cloud computing archtectures.pdf',
    'gong2023':'Vehicular Cloud Forming and Task Scheduling for.pdf',
    'whaiduzzaman2014':'Whaiduzzaman et al - A survey on vehicular cloud computing - 2014.pdf',
    'oroszScrum':'artigo.pdf'
}


def load(c):
    for bib in ('artigos.bib','biblioteca.bib'):
        c.save(ROOT/bib,bib)
    for key,name in ARTICLES.items():
        folder=ROOT.parent if key=='oroszScrum' else ROOT.parent/'projeto'/'referencias'
        c.save(folder/name,'documentos/'+key+'.pdf',keys=[key])
    for label in ['minha-analise-01','cauda','memoria','replicas','simulacao']:
        path=ROOT/'notas'/(label+'.md')
        keys=re.findall(r'^Chave: (\S+)',path.read_text('utf-8'),re.M)
        if label=='minha-analise-01':
            keys=['pilotosd06','primorac2021']
        c.save(path,'notas/'+path.name,keys=keys)
    c.export()


if __name__=='__main__':
    c=Catalog(ROOT/'data')
    try:
        load(c)
        print(c.db.execute('SELECT kind,count(*) FROM item GROUP BY kind').fetchall())
        print(c.db.execute('SELECT count(*) FROM work').fetchone()[0], 'referências')
    finally:
        c.db.close()
