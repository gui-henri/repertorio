"""Cadastro local. BibTeX com valores entre chaves, aspas ou números."""
import argparse
import json
import re
import sqlite3
from pathlib import Path
from uuid import uuid4
from library import Library, checksum, validate_path

ROOT = Path(__file__).resolve().parents[1]


def parse(text):
    text = re.sub(r'(?m)^[ \t]*%.*$', '', text)
    pos = 0
    def take(pattern):
        nonlocal pos
        match = re.compile(pattern).match(text, pos)
        if not match:
            raise ValueError(f'BibTeX não reconhecido na posição {pos}')
        pos = match.end()
        return match
    seen = set()
    while pos < len(text):
        take(r'\s*')
        if pos == len(text):
            break
        start = pos
        kind, key = take(r'@(\w+)\s*\{\s*([\w.:-]+)\s*,\s*').groups()
        if key in seen:
            raise ValueError('Chave duplicada: '+key)
        seen.add(key)
        fields = {}
        while text[pos:pos+1] != '}':
            name = take(r'([\w-]+)\s*=\s*')[1].lower()
            if name in fields:
                raise ValueError('Campo repetido: '+name)
            if text[pos:pos+1] in ('{','"'):
                opening = text[pos]
                pos += 1
                first, depth = pos, 0
                while pos < len(text):
                    c = text[pos]
                    if c == '\\':
                        pos += 2
                        continue
                    if depth == 0 and c == ('}' if opening=='{' else '"'):
                        break
                    depth += int(c=='{') - int(c=='}')
                    pos += 1
                if pos >= len(text):
                    raise ValueError('Campo incompleto em '+key)
                fields[name] = text[first:pos].strip()
                pos += 1
            else:
                fields[name] = take(r'\d+')[0]
            take(r'\s*(?:,\s*|(?=\}))')
        pos += 1
        if not fields.get('title'):
            raise ValueError('Título ausente em '+key)
        yield kind.lower(), key, fields, text[start:pos]
    if not seen:
        raise ValueError('Sem referências')


def references(db, rev, text):
    for kind,key,fields,raw in parse(text):
        existing = db.execute('''SELECT w.id, r.item_id, s.item_id FROM work w
            LEFT JOIN revision r ON r.id=w.source_revision JOIN revision s ON s.id=?
            WHERE citation_key=?''',(rev,key)).fetchone()
        if existing and existing[1] != existing[2]:
            raise ValueError('Chave já cadastrada por outra fonte: '+key)
        year = fields.get('year','')
        values = (str(uuid4()),key,kind,re.sub('[{}]','',fields['title']),
                  int(year) if re.fullmatch(r'\d{4}',year) else None,
                  fields.get('doi') or None,raw,json.dumps(fields,ensure_ascii=False),rev)
        db.execute('''INSERT INTO work VALUES(?,?,?,?,?,?,?,?,?)
            ON CONFLICT(citation_key) DO UPDATE SET entry_type=excluded.entry_type,
            title=excluded.title, year=excluded.year, doi=excluded.doi,
            bibtex=excluded.bibtex, metadata=excluded.metadata,
            source_revision=excluded.source_revision''',values)
    db.execute("UPDATE extraction SET status='ready' WHERE revision_id=?",(rev,))


def associate_item(db, item, key, remove=False):
    work = db.execute('SELECT id,title FROM work WHERE citation_key=?', (key,)).fetchone()
    if not work:
        raise ValueError('Referência desconhecida: ' + key)
    doc = db.execute('SELECT kind FROM item WHERE id=?', (item,)).fetchone()[0] == 'document'
    if remove:
        db.execute('DELETE FROM item_work WHERE item_id=? AND work_id=?', (item, work[0]))
    else:
        db.execute('''INSERT INTO item_work(item_id,work_id,relation) VALUES(?,?,?)
            ON CONFLICT(item_id,work_id,relation,locator) DO NOTHING''',
            (item, work[0], 'identifies' if doc else 'related'))
        if doc:
            db.execute('UPDATE item SET title=? WHERE id=?', (work[1], item))


def _normalize_tags(raw_tags):
    seen = set()
    result = []
    for raw in raw_tags:
        tag = str(raw).strip().lstrip('#').strip().casefold()
        if not tag or len(tag) > 50 or tag in seen:
            continue
        seen.add(tag)
        result.append(tag)
    return result


def extract_note_metadata(text):
    """Extrai título (# Título) e tags (frontmatter YAML ou linha 'Tags:') de uma nota Markdown."""
    raw = text.lstrip('\ufeff')
    body = raw
    raw_tags = []

    if raw.startswith('---'):
        match = re.match(r'^---[ \t]*\r?\n([\s\S]*?)\r?\n---[ \t]*(?:\r?\n|$)', raw)
        if match:
            fm = match.group(1)
            body = raw[match.end():]
            inline = re.search(r'(?im)^tags[ \t]*:[ \t]*(.+)$', fm)
            if inline:
                val = inline.group(1).strip()
                if val.startswith('[') and val.endswith(']'):
                    val = val[1:-1]
                raw_tags.extend(p.strip().strip('"\'') for p in val.split(','))
            else:
                block = re.search(r'(?im)^tags[ \t]*:[ \t]*\r?\n((?:[ \t]*-[ \t]*.+(?:\r?\n|$))+)', fm)
                if block:
                    for line in block.group(1).splitlines():
                        item = re.sub(r'^[ \t]*-[ \t]*', '', line).strip().strip('"\'')
                        if item:
                            raw_tags.append(item)

    if not raw_tags:
        body_tags = re.search(r'(?im)^tags[ \t]*:[ \t]*(.+)$', body)
        if body_tags:
            raw_tags.extend(p.strip().strip('"\'') for p in body_tags.group(1).split(','))

    title = None
    for line in body.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith('# ') and stripped[2:].strip():
            title = stripped[2:].strip()
        break

    return title, _normalize_tags(raw_tags)


def sync_item_tags(db, item_id, tags):
    db.execute('DELETE FROM item_tag WHERE item_id=?', (item_id,))
    for name in _normalize_tags(tags):
        db.execute('INSERT OR IGNORE INTO tag(name) VALUES(?)', (name,))
        tag_id = db.execute('SELECT id FROM tag WHERE name=?', (name,)).fetchone()[0]
        db.execute('INSERT OR IGNORE INTO item_tag(item_id,tag_id) VALUES(?,?)', (item_id, tag_id))


def import_bytes(library, folder_id, path, data, expected, base=0, keys=()):
    """Importa bytes com processamento transacional de BibTeX, título/tags de nota e vínculos."""
    def populate(db, item, rev):
        if path.lower().endswith('.bib'):
            references(db, rev, data.decode('utf-8-sig'))
        elif path.lower().endswith('.md'):
            title, tags = extract_note_metadata(data.decode('utf-8-sig'))
            if title:
                db.execute('UPDATE item SET title=? WHERE id=?', (title, item))
            sync_item_tags(db, item, tags)
        for key in keys:
            associate_item(db, item, key)
    return library.ingest(folder_id, path, data, expected, base, on_revision=populate)


class Catalog(Library):
    def __init__(self,root):
        super().__init__(root)
        row = self.db.execute("""SELECT f.id FROM folder f JOIN device d ON d.id=f.device_id
            WHERE d.name='local' AND f.label='acervo'""").fetchone()
        self.folder = row[0] if row else self.register('local','acervo')

    def find(self,path):
        row = self.db.execute('''SELECT item_id,number FROM sync_file JOIN current_revision
            USING(item_id) WHERE folder_id=? AND path_key=? AND active=1''',(self.folder,validate_path(path))).fetchone()
        if not row:
            raise ValueError('Item desconhecido: '+path)
        return row

    def associate(self,item,key,remove=False):
        associate_item(self.db, item, key, remove)

    def save(self,source,path,base=0,keys=()):
        if source.suffix.lower()!=Path(path).suffix.lower() or source.stat().st_size>32*1024**2:
            raise ValueError('Tipo ou tamanho inválido')
        data=source.read_bytes()
        return import_bytes(self, self.folder, path, data, checksum(data), base, keys)

    def rows(self):
        return self.db.execute('''SELECT s.relative_path,i.kind,r.number,i.title,
            coalesce(group_concat(w.citation_key,', '),'') FROM item i JOIN sync_file s ON s.item_id=i.id
            JOIN current_revision r ON i.id=r.item_id LEFT JOIN item_work a ON i.id=a.item_id
            LEFT JOIN work w ON w.id=a.work_id WHERE s.folder_id=? AND i.archived_at IS NULL GROUP BY i.id ORDER BY s.relative_path''',(self.folder,)).fetchall()

    def export(self):
        (self.root/'referencias.bib').write_text('\n\n'.join(x[0] for x in self.db.execute(
            'SELECT bibtex FROM work ORDER BY citation_key'))+'\n',encoding='utf-8')
        from view import render
        render(self)


def main():
    p=argparse.ArgumentParser()
    p.add_argument('--data',type=Path,default=ROOT/'data')
    sub=p.add_subparsers(dest='cmd',required=True)
    imp=sub.add_parser('importar')
    imp.add_argument('arquivo',type=Path)
    imp.add_argument('destino')
    imp.add_argument('--base',type=int,default=0)
    imp.add_argument('--chave',action='append',default=[])
    for verb in ['ligar','desligar']:
        a=sub.add_parser(verb)
        a.add_argument('item')
        a.add_argument('chave')
    sub.add_parser('listar')
    sub.add_parser('exportar')
    sub.add_parser('buscar').add_argument('texto')
    sub.add_parser('tela')
    idx=sub.add_parser('indexar')
    idx.add_argument('--refazer',action='store_true')
    sem=sub.add_parser('semantica',aliases=['hibrida','rerank','refinada'])
    sem.add_argument('texto')
    sem.add_argument('--chave')
    sem.add_argument('--limite',type=int,choices=range(1,21),default=5)
    get=sub.add_parser('recuperar')
    get.add_argument('item')
    get.add_argument('saida',type=Path)
    get.add_argument('--versao',type=int)
    a=p.parse_args()
    c=Catalog(a.data)
    try:
        if a.cmd=='indexar':
            from pages import extract
            from semantic import Encoder,index
            extract(c)
            index(c,Encoder(),a.refazer)
            from structured import build
            build(c,a.refazer)
        elif a.cmd=='tela':
            from desktop import launch
            return launch(c)
        elif a.cmd in ('semantica','hibrida','rerank','refinada'):
            from semantic import Search,Encoder
            results=Search(c,Encoder()).find(a.texto,a.limite,a.chave,hybrid=a.cmd=='hibrida',rerank=a.cmd=='rerank',refined=a.cmd=='refinada')
            if results and results[0].get('insufficient'):
                print('Possível evidência insuficiente. Confira a fonte antes de citar.')
            for hit in results:
                if 'logit' in hit:
                    print(f"Cross-Encoder {hit['logit']:.3f} | posição híbrida do trecho {hit['hybrid_chunk_rank']}")
                if 'lexical_rank' in hit:
                    print(f"RRF {hit['rrf']:.5f} | posição E5 {hit['semantic_rank']} | BM25 {hit['lexical_rank'] or '—'}")
                print(f"\n@{hit['key']}  |  p. {hit['page']}  |  {hit['mode']}  |  cosseno {hit['score']:.3f}")
                print(hit['title'],hit['text'],sep='\n')
            if not results:
                print('Sem trechos. Confira a chave e o índice.')
            return
        elif a.cmd=='importar':
            print(c.save(a.arquivo,a.destino,a.base,a.chave))
        elif a.cmd in ('ligar','desligar'):
            with c.db:
                c.associate(c.find(a.item)[0],a.chave,a.cmd=='desligar')
        elif a.cmd=='recuperar':
            item,n=c.find(a.item)
            data=c.read_version(item,a.versao or n)
            with a.saida.open('xb') as out:
                out.write(data)
        elif a.cmd in ('listar','buscar'):
            query=getattr(a,'texto','').casefold()
            notes={r[0] for r in c.search(query)} if query else set()
            for row in c.rows():
                if query in str(row).casefold() or c.find(row[0])[0] in notes:
                    print(*row,sep=' | ')
            for key,meta in c.db.execute('SELECT citation_key,metadata FROM work'):
                if query in (key+meta).casefold():
                    print(key,json.loads(meta)['title'])
        c.export()
    finally:
        c.db.close()


if __name__=='__main__':
    try:
        main()
    except (ValueError,OSError,sqlite3.Error) as error:
        raise SystemExit(str(error))
