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


def _normalize_text(text):
    return ' '.join((text or '').casefold().split())


def choose(rows,order,k):
    counts=Counter()
    seen=set()
    seen_global=set()
    picked=0
    for idx in order:
        item,_,_,pg,body,*_=rows[idx]
        page=item,pg
        normalized=_normalize_text(body)
        if counts[page]>=2 or (item,normalized) in seen:
            continue
        if len(normalized)>=24 and normalized in seen_global:
            continue
        counts[page]+=1
        seen.add((item,normalized))
        if len(normalized)>=24:
            seen_global.add(normalized)
        picked+=1
        yield idx
        if picked>=k:break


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
        self.meta=[]
        self.row_keys=[]
        vectors=[]
        source=c.root/'structured.db'
        if not source.is_file():raise ValueError('Execute indexar para preparar o índice por parágrafos.')
        keys_by_item={}
        for item_id, cite_key in c.db.execute("""SELECT a.item_id, w.citation_key
            FROM item_work a JOIN work w ON w.id=a.work_id
            ORDER BY CASE WHEN a.relation='identifies' THEN 0 ELSE 1 END, w.citation_key"""):
            keys_by_item.setdefault(item_id, []).append(cite_key)
        paths_by_item=dict(c.db.execute('SELECT item_id, relative_path FROM sync_file').fetchall())
        doc_count=0
        db=sqlite3.connect(source)
        try:
            for item,title,digest in c.db.execute("""SELECT i.id,i.title,r.digest
                FROM current_revision r JOIN item i ON r.item_id=i.id
                WHERE i.kind='document' AND i.archived_at IS NULL ORDER BY r.id"""):
                passages=db.execute('''SELECT page,mode,heading,body,before_text,after_text,vector
                    FROM passages WHERE digest=? AND fmt=? ORDER BY pos''',(digest,FORMAT)).fetchall()
                if not passages:raise ValueError('Atualize o índice por parágrafos com indexar.')
                item_keys=keys_by_item.get(item,[])
                primary_key=item_keys[0] if item_keys else ''
                key_set=frozenset(item_keys)
                rel_path=paths_by_item.get(item,'')
                for pg,mode,label,body,before,after,vector in passages:
                    self.rows.append((item,title,primary_key,pg,body,mode))
                    self.details.append((pg,mode,label,body,before,after))
                    self.meta.append(('document',rel_path))
                    self.row_keys.append(key_set)
                    vectors.append(np.frombuffer(vector,dtype='<f4'))
                    doc_count+=1
        finally:db.close()
        if not doc_count:raise ValueError('Nenhum documento ativo no índice por parágrafos.')
        for item,title,content,section,vector in c.db.execute("""SELECT i.id,i.title,
            ch.content,coalesce(ch.section,''),e.vector
            FROM embedding e JOIN chunk ch ON ch.id=e.chunk_id
            JOIN current_revision r ON r.id=ch.revision_id
            JOIN item i ON i.id=r.item_id
            WHERE e.model_id=? AND i.kind='note' AND i.archived_at IS NULL
            ORDER BY ch.id""",(MODEL_ID,)):
            item_keys=keys_by_item.get(item,[])
            primary_key=item_keys[0] if item_keys else ''
            self.rows.append((item,title,primary_key,None,content,'nota'))
            self.details.append((None,'nota',section,content,'',''))
            self.meta.append(('note',paths_by_item.get(item,'')))
            self.row_keys.append(frozenset(item_keys))
            vectors.append(np.frombuffer(vector,dtype='<f4'))
        self.matrix=np.stack(vectors)
        self.lexical=Lexical(self.rows)

    def _passage_text(self,idx):
        kind=self.meta[idx][0]
        if kind=='note':
            label=self.details[idx][2]
            body=self.details[idx][3]
            return f'{label}\n{body}'.strip() if label else body
        return expanded(self.details[idx])

    def _format_hit(self,idx,sim,rrf,hybrid_chunk_rank,logit=None,insufficient_flag=False):
        item,title,cite,page,body,mode=self.rows[idx]
        kind,rel_path=self.meta[idx]
        _,_,label,_,prev,after=self.details[idx]
        hit=dict(item=item,title=title,key=cite,page=page,mode=mode,section=label,
            kind=kind,relative_path=rel_path,score=float(sim[idx]),rrf=rrf[idx],
            hybrid_chunk_rank=hybrid_chunk_rank,insufficient=insufficient_flag)
        if kind=='note':
            hit['text']=body
        else:
            hit.update(text=expanded(self.details[idx]),core=body,before=prev,after=after)
        if logit is not None:
            hit['logit']=logit
        return hit

    def find(self,engine,q,k,key=None,use_reranker=True,scope='all',allowed_items=None):
        from hybrid import fuse
        from reranker import Reranker,POOL
        if not q or not q.strip():
            return []
        sim=self.matrix@engine.encoder.encode([q.strip()],'query')[0]
        def eligible(i):
            kind=self.meta[i][0]
            if scope=='documents' and kind!='document':
                return False
            if scope=='notes' and kind!='note':
                return False
            if allowed_items is not None and self.rows[i][0] not in allowed_items:
                return False
            if key and key not in self.row_keys[i]:
                return False
            return True
        order=[int(i) for i in np.argsort(-sim) if eligible(i)]
        if not order:return []
        valid=set(order)
        order,rrf,_=fuse(order,[i for i in self.lexical.rank(q) if i in valid])
        can_rerank = use_reranker and (engine.reranker is not None or reranker_available(self.models_dir))
        if not can_rerank:
            return [self._format_hit(j,sim,rrf,rank_pos)
                    for rank_pos,j in enumerate(choose(self.rows,order,k),1)]
        pool=list(choose(self.rows,order,max(POOL,k)))
        if engine.reranker is None:engine.reranker=Reranker(self.models_dir)
        contents={i:self._passage_text(i) for i in pool}
        logits=dict(zip(pool,engine.reranker.score(q,list(contents.values())),strict=True))
        hyb_rank={idx:r for r,idx in enumerate(order,1)}
        result=[self._format_hit(j,sim,rrf,hyb_rank[j],logit=logits[j])
                for j in choose(self.rows,sorted(pool,key=logits.get,reverse=True),k)]
        warning=insufficient([h['logit'] for h in result])
        for h in result:h['insufficient']=warning
        return result


if __name__=='__main__':
    c=Catalog(HERE)
    try:build(c)
    finally:c.db.close()
