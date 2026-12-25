"""Índice paralelo. Preserva o índice original e as revisões dos artigos."""
import json
import re
import sqlite3
from collections import Counter
from semantic import Encoder, MODEL_ID, HERE, clean, body_end, np
from catalog import Catalog

FORMAT='paragraph-v1:'+MODEL_ID
HEADER=re.compile(r'^(?:(?:\d+(?:\.\d+)*\.?|[A-Z]\.|[IVX]+\.)\s+[A-Z][a-zA-Z]|(?:Abstract|Introduction|Conclusion|Results|Discussion|References)$)')
SENTENCE=re.compile(r'(?<=[.!?])\s+(?=[A-Z])')


def heading(s):
    return (3<len(s)<86 and not s.endswith(('.',',',';')) and
            (HEADER.match(s) or (s.isupper() and len(s.split())>1 and s.isascii())))


def paragraphs(raw,section=''):
    """Preserva as quebras do OCR e estima limites onde não há linhas vazias."""
    raw=raw.replace('\r','').replace('\x02','')
    width=np.median([len(t) for t in raw.splitlines() if len(t)>35] or [65])
    groups=[]
    lines=[]
    def flush():
        s=clean('\n'.join(lines))
        lines.clear()
        if s:groups.append((section,s))
    for line in raw.splitlines():
        line=line.strip()
        if not line:
            flush()
        elif heading(line):
            flush()
            section=line
        else:
            if lines and lines[-1].endswith(('.','?','!')) and (len(lines[-1])<width*.82 or len(' '.join(lines))>540):
                flush()
            lines.append(line)
    flush()
    return groups,section


def split_block(text):
    while len(text)>850:
        ends=[m.start() for m in SENTENCE.finditer(text) if 310<=m.start()<=850]
        end=ends[-1] if ends else text.rfind(' ',310,850)
        if end<0:end=850
        yield text[:end]
        text=text[end:].lstrip()
    if text:yield text


def neighbor(text,left):
    sentences=SENTENCE.split(text)
    part=sentences[-1 if left else 0]
    if len(part)>380:
        return '… '+part[-370:].partition(' ')[2] if left else part[:370].rpartition(' ')[0]+' …'
    return part


def segment_pages(pages_data):
    """Segmenta páginas (modo, texto) em parágrafos com contexto vizinho."""
    data=list(pages_data)
    full='\n'.join(clean(s) for _,s in data)
    cutoff=body_end(full)
    offset=0
    section=''
    for number,(mode,raw) in enumerate(data,1):
        if offset>=cutoff:break
        text=clean(raw)
        if offset+len(text)>cutoff:
            raw=re.split(r'\b(?:REFERENCES|References|BIBLIOGRAPHY|Bibliography)\b',raw)[0]
        offset+=len(text)+1
        groups,section=paragraphs(raw,section)
        blocks=[]
        for label,s in groups:
            for part in split_block(s):
                if len(re.findall('[a-zA-Z]',part))<24:continue
                if blocks and blocks[-1][0]==label and len(blocks[-1][1])+len(part)<680 and min(len(blocks[-1][1]),len(part))<180:
                    blocks[-1]=(label,blocks[-1][1]+'\n'+part)
                else:
                    blocks.append((label,part))
        for i,(label,part) in enumerate(blocks):
            prev=neighbor(blocks[i-1][1],True) if i and blocks[i-1][0]==label else ''
            after=neighbor(blocks[i+1][1],False) if i+1<len(blocks) and blocks[i+1][0]==label else ''
            yield number,mode,label,part,prev,after


def segment(group):
    return segment_pages([json.loads(p.read_text('utf8')) for _,_,p in group])


def build(c,force=False):
    from pages import jobs
    db=sqlite3.connect(c.root/'structured.db')
    try:
        db.execute('''CREATE TABLE IF NOT EXISTS passages(
            digest TEXT, fmt TEXT, pos INTEGER, page INTEGER, mode TEXT, heading TEXT,
            body TEXT, before_text TEXT, after_text TEXT, vector BLOB,
            PRIMARY KEY(digest,fmt,pos))''')
        encoder=None
        for path,group in jobs(c):
            digest=group[0][0].name
            if not force and db.execute('SELECT 1 FROM passages WHERE digest=? AND fmt=?',(digest,FORMAT)).fetchone():
                continue
            blocks=list(segment(group))
            if not blocks:raise ValueError(path)
            print(path,len(blocks),flush=True)
            if encoder is None:encoder=Encoder()
            vectors=encoder.encode([(' '.join([b[2],b[3]])).strip() for b in blocks],'passage')
            with db:
                db.execute('DELETE FROM passages WHERE digest=? AND fmt=?',(digest,FORMAT))
                db.executemany('INSERT INTO passages VALUES(?,?,?,?,?,?,?,?,?,?)',
                   [(digest,FORMAT,i,*b,v.tobytes()) for i,(b,v) in enumerate(zip(blocks,vectors,strict=True))])
    finally:
        db.close()


def expanded(b):
    return '\n\n'.join(v for v in (b[4],b[3],b[5]) if v)


def choose(rows,order,k):
    counts=Counter()
    seen=set()
    for idx in order:
        item,_,_,pg,body,*_=rows[idx]
        page=item,pg
        normalized=' '.join(body.casefold().split())
        if counts[page]>=2 or (item,normalized) in seen:
            continue
        counts[page]+=1
        seen.add((item,normalized))
        yield idx
        if len(seen)>=k:break


def insufficient(logits):
    # Limiar exploratório de afinidade, sem conversão para probabilidade.
    return not logits or max(logits)<0


def reranker_available(models_dir=None):
    from pathlib import Path
    from config import get_settings
    from reranker import FILES
    base = Path(models_dir) if models_dir is not None else get_settings().models_dir
    root = base / 'cross'
    return all((root / name).is_file() for name in FILES)


class Refined:
    def __init__(self,c,models_dir=None):
        from hybrid import Lexical
        self.models_dir=models_dir
        self.rows=[]
        self.details=[]
        vectors=[]
        source=c.root/'structured.db'
        if not source.is_file():raise ValueError('Execute indexar para preparar o índice por parágrafos.')
        db=sqlite3.connect(source)
        try:
            for item,title,key,digest in c.db.execute("""SELECT i.id,i.title,coalesce(w.citation_key,''),r.digest
                FROM current_revision r JOIN item i ON r.item_id=i.id
                LEFT JOIN item_work a ON a.item_id=i.id AND a.relation='identifies'
                LEFT JOIN work w ON w.id=a.work_id WHERE i.kind='document' AND i.archived_at IS NULL ORDER BY r.id"""):
                passages=db.execute('''SELECT page,mode,heading,body,before_text,after_text,vector
                    FROM passages WHERE digest=? AND fmt=? ORDER BY pos''',(digest,FORMAT)).fetchall()
                if not passages:raise ValueError('Atualize o índice por parágrafos com indexar.')
                for pg,mode,label,body,before,after,vector in passages:
                    self.rows.append((item,title,key,pg,body,mode))
                    self.details.append((pg,mode,label,body,before,after))
                    vectors.append(np.frombuffer(vector,dtype='<f4'))
        finally:db.close()
        if not vectors:raise ValueError('Nenhum documento ativo no índice por parágrafos.')
        self.matrix=np.stack(vectors)
        self.lexical=Lexical(self.rows)

    def find(self,engine,q,k,key,use_reranker=True):
        from hybrid import fuse
        from reranker import Reranker,POOL
        sim=self.matrix@engine.encoder.encode([q.strip()],'query')[0]
        order=[int(i) for i in np.argsort(-sim) if not key or self.rows[i][2]==key]
        if not order:return []
        valid=set(order)
        order,rrf,_=fuse(order,[i for i in self.lexical.rank(q) if i in valid])
        can_rerank = use_reranker and (engine.reranker is not None or reranker_available(self.models_dir))
        if not can_rerank:
            result=[]
            for rank_pos, j in enumerate(choose(self.rows, order, k), 1):
                item,title,cite,page,body,mode=self.rows[j]
                _,_,label,_,prev,after=self.details[j]
                result.append(dict(item=item,title=title,key=cite,page=page,text=expanded(self.details[j]),
                    mode=mode,core=body,before=prev,after=after,section=label,
                    score=float(sim[j]),rrf=rrf[j],hybrid_chunk_rank=rank_pos,insufficient=False))
            return result
        pool=order[:POOL]
        if len(list(choose(self.rows,pool,k)))<k:
            pool.extend(i for i in list(choose(self.rows,order,k)) if i not in pool)
        if engine.reranker is None:engine.reranker=Reranker(self.models_dir)
        contents={i:expanded(self.details[i]) for i in pool}
        logits=dict(zip(pool,engine.reranker.score(q,list(contents.values())),strict=True))
        result=[]
        for j in choose(self.rows,sorted(pool,key=logits.get,reverse=True),k):
            item,title,cite,page,body,mode=self.rows[j]
            _,_,label,_,prev,after=self.details[j]
            result.append(dict(item=item,title=title,key=cite,page=page,text=contents[j],
                mode=mode,core=body,before=prev,after=after,section=label,
                score=float(sim[j]),rrf=rrf[j],logit=logits[j],hybrid_chunk_rank=order.index(j)+1))
        warning=insufficient([h['logit'] for h in result])
        for h in result:h['insufficient']=warning
        return result


if __name__=='__main__':
    c=Catalog(HERE)
    try:build(c)
    finally:c.db.close()
