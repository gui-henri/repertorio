"""Busca multilíngue por similaridade de cosseno em trechos de artigos."""
import json
import re
import sys
from pathlib import Path
from config import bootstrap_paths, get_settings
from library import checksum

_CFG = bootstrap_paths()
HERE = _CFG.data_dir
import numpy as np

MODEL='Xenova/multilingual-e5-small'
VERSION='761b726dd34fb83930e26aab4e9ac3899aa1fa78'
DIGEST='f80102d3f2a1229f387d3c81909990d8945513e347b0eab049f7de3c6f98c193'
MODEL_ID='e5-q8-'+VERSION
DIM=384


def clean(text):
    text=re.sub(r'Authorized licensed use limited to:.*',' ',text,flags=re.I)
    text=re.sub(r'(?<=[a-z])-\s*\n\s*(?=[a-z])','',text)
    return ' '.join(text.split())


def fragments(text):
    """Cada janela pertence a uma única página. Deslocamentos em caracteres."""
    start=0
    while start<len(text):
        end=min(len(text),start+760)
        if end<len(text):
            stop=max(text.rfind(p,start+450,end) for p in ['. ','? ','! '])
            if stop<0:
                stop=text.rfind(' ',start+450,end)
            if stop>=0:
                end=stop+1
        part=text[start:end].rstrip()
        if len(re.findall('[a-zA-Z]',part))>=35:
            yield start,part
        if end>=len(text):
            break
        overlap=text.find(' ',end-145,end)
        start=overlap+1 if overlap>=0 else end


class Encoder:
    def __init__(self, models_dir=None):
        from tokenizers import Tokenizer
        import onnxruntime as ort
        base = Path(models_dir) if models_dir is not None else get_settings().models_dir
        model=base/'e5'/'model.onnx'
        if not model.is_file() or checksum(model.read_bytes())!=DIGEST:
            raise ValueError('Modelo ausente, incompleto ou divergente.')
        self.tok=Tokenizer.from_file(str(model.with_name('tokenizer.json')))
        if hasattr(self.tok,'compile'):
            self.tok=self.tok.compile()
        opts=ort.SessionOptions()
        opts.intra_op_num_threads=2
        self.session=ort.InferenceSession(str(model),sess_options=opts,providers=['CPUExecutionProvider'])

    def encode(self, texts, prefix):
        vectors=[]
        for start in range(0,len(texts),6):
            tokens=self.tok.encode_batch([prefix+': '+s for s in texts[start:start+6]])
            ids=[list(t.ids)[:511]+[2] if len(t.ids)>512 else list(t.ids) for t in tokens]
            width=max(map(len,ids))
            padded=np.array([row+[1]*(width-len(row)) for row in ids],dtype=np.int64)
            mask=(padded!=1).astype(np.int64)
            inputs={'input_ids':padded,
                    'attention_mask':mask,'token_type_ids':np.zeros_like(mask)}
            states=self.session.run(None,{i.name:inputs[i.name] for i in self.session.get_inputs()})[0]
            pooled=(states*mask[...,None].astype(np.float32)).sum(axis=1)
            lengths=np.linalg.norm(pooled,axis=1,keepdims=True)
            if not (np.isfinite(lengths).all() and (lengths>0).all()):
                raise ValueError('Embedding inválido')
            vectors.extend((pooled/lengths).astype('<f4'))
        return np.array(vectors,dtype='<f4')


def index(c,encoder,force=False):
    from pages import jobs
    db=c.db
    for path,group in jobs(c):
        item,n=c.find(path)
        rev=db.execute('SELECT id FROM revision WHERE item_id=? AND number=?',(item,n)).fetchone()[0]
        if not force and db.execute('''SELECT 1 FROM embedding e JOIN chunk ch ON ch.id=e.chunk_id
            WHERE ch.revision_id=? AND e.model_id=?''',(rev,MODEL_ID)).fetchone():
            continue
        blocks=[]
        whole=''
        for _,page,out in group:
            mode,raw=json.loads(out.read_text('utf-8'))
            text=clean(raw)
            for start,part in fragments(text):
                offset=len(whole)+start
                blocks.append((rev,len(blocks),part,mode,page+1,page+1,offset,offset+len(part)))
            whole+=text+'\n'
        if not blocks:
            raise ValueError('PDF sem texto recuperável: '+path)
        print(path,len(blocks),'trechos',flush=True)
        vectors=encoder.encode([b[2] for b in blocks],'passage')
        with db:
            db.execute('INSERT OR IGNORE INTO embedding_model VALUES(?,?,?,?)',(MODEL_ID,MODEL,VERSION,DIM))
            db.execute('DELETE FROM chunk WHERE revision_id=?',(rev,))
            for values,vector in zip(blocks,vectors,strict=True):
                cid=db.execute('''INSERT INTO chunk(revision_id,position,content,section,page_start,
                    page_end,start_offset,end_offset) VALUES(?,?,?,?,?,?,?,?)''',values).lastrowid
                db.execute('INSERT INTO embedding VALUES(?,?,?,?)',(cid,MODEL_ID,DIM,vector.tobytes()))
            db.execute("UPDATE extraction SET text_content=?,status='ready',error=NULL WHERE revision_id=?",
                       (whole,rev))


def body_end(text):
    # Evita o sumário e títulos de obras citadas na bibliografia final.
    match=re.compile(r'\b(?:REFERENCES|References|BIBLIOGRAPHY|Bibliography)\s+(?=[\[{A-Z]|ie\))').search(text,int(.7*len(text)))
    return match.start() if match else len(text)


class Search:
    def __init__(self,c,encoder):
        self.encoder=encoder
        limits={rev:body_end(text or '') for rev,text in c.db.execute('''SELECT x.revision_id,x.text_content
            FROM extraction x JOIN current_revision r ON r.id=x.revision_id
            JOIN item i ON i.id=r.item_id WHERE i.kind='document' AND i.archived_at IS NULL ''')}
        rows=c.db.execute("""SELECT ch.revision_id,ch.end_offset,i.kind,coalesce(s.relative_path,''),
            i.id,i.title,coalesce(w.citation_key,''),ch.page_start,
            ch.content,ch.section,e.vector FROM embedding e JOIN chunk ch ON ch.id=e.chunk_id
            JOIN current_revision r ON r.id=ch.revision_id JOIN item i ON i.id=r.item_id
            LEFT JOIN sync_file s ON s.item_id=i.id
            LEFT JOIN item_work a ON a.item_id=i.id AND a.relation='identifies'
            LEFT JOIN work w ON w.id=a.work_id WHERE e.model_id=? AND i.kind IN ('document','note')
            AND i.archived_at IS NULL
            ORDER BY ch.id""",(MODEL_ID,)).fetchall()
        filtered=[r for r in rows if r[2]=='note' or r[1] is None or r[1]<=limits.get(r[0],len(r[8])+1)]
        self.rows=[r[4:] for r in filtered]
        self.meta=[(r[2],r[3]) for r in filtered]
        if not self.rows:
            raise ValueError('Execute o comando indexar primeiro.')
        self.matrix=np.stack([np.frombuffer(r[-1],dtype='<f4') for r in self.rows])

        self.lexical=None
        self.reranker=None
        self.structured=None
        self.catalog=c

    def find(self,q,k=5,key=None,hybrid=False,rerank=False,refined=False,scope='all',allowed_items=None):
        if not q.strip():
            return []
        if refined:
            from structured import Refined
            if self.structured is None:
                self.structured=Refined(self.catalog)
            return self.structured.find(self,q,k,key)
        hybrid=hybrid or rerank
        scores=self.matrix@self.encoder.encode([q.strip()],'query')[0]
        seen=set()
        note_counts={}
        result=[]
        def eligible(i):
            kind = self.meta[i][0]
            if scope == 'documents' and kind != 'document':
                return False
            if scope == 'notes' and kind != 'note':
                return False
            if allowed_items is not None and self.rows[i][0] not in allowed_items:
                return False
            if key and self.rows[i][2] != key:
                return False
            return True
        order=[int(i) for i in np.argsort(-scores) if eligible(i)]
        if hybrid:
            from hybrid import Lexical,fuse
            if self.lexical is None:
                self.lexical=Lexical(self.rows)
            semantic_rank={idx:r for r,idx in enumerate(order,1)}
            lexical=[idx for idx in self.lexical.rank(q) if idx in semantic_rank]
            order,values,ranks=fuse(order,lexical)
        if rerank and order:
            from reranker import Reranker,reorder
            if self.reranker is None:
                self.reranker=Reranker()
            previous={idx:r for r,idx in enumerate(order,1)}
            order,logits=reorder(self.rows,order,q,self.reranker,k)
        for j in order:
            item,title,cite,page,body,mode,_=self.rows[j]
            kind,rel_path=self.meta[j]
            if kind=='document':
                if (item,page) in seen:
                    continue
                seen.add((item,page))
            else:
                if note_counts.get(item,0)>=2:
                    continue
                note_counts[item]=note_counts.get(item,0)+1
            result.append(dict(item=item,title=title,key=cite,page=page,text=body,
                               mode=mode or ('nota' if kind=='note' else 'texto'),
                               kind=kind,relative_path=rel_path,score=float(scores[j])))
            if hybrid:
                result[-1].update(rrf=values[j],semantic_rank=semantic_rank[j],lexical_rank=ranks.get(j))
            if rerank:
                result[-1].update(logit=logits[j],hybrid_chunk_rank=previous[j])
            if len(result)==k:
                break
        return result

