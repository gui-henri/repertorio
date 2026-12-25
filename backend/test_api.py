"""Testes de integração da API HTTP local e do envio recursivo de pasta fictícia."""
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest

from config import bootstrap_paths

bootstrap_paths()

from fastapi.testclient import TestClient

from api import create_app
from catalog import associate_item
from library import Library, checksum
from semantic import DIM, MODEL_ID, np
from structured import FORMAT

PROTOTIPOS = Path(__file__).resolve().parents[1] / 'prototipos'
if str(PROTOTIPOS) not in sys.path:
    sys.path.insert(0, str(PROTOTIPOS))

from enviar_pasta import FolderSyncClient


class FakeEncoder:
    def __init__(self):
        self.calls = 0

    def encode(self, texts, prefix):
        self.calls += 1
        return np.repeat(np.eye(1, DIM, dtype='<f4'), len(texts), axis=0)


class FakeReranker:
    def __init__(self, scores=None):
        self.scores = scores or [1.5, 0.2, -0.5]
        self.calls = 0

    def score(self, query, texts):
        self.calls += 1
        return [float(self.scores[i % len(self.scores)]) for i in range(len(texts))]


class ApiTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.data_dir = self.root / 'data'
        self.encoder = FakeEncoder()
        self.reranker = FakeReranker()
        self.app = create_app(data_dir=self.data_dir, encoder=self.encoder, reranker=self.reranker)
        self.client = TestClient(self.app)
        self.addCleanup(self.client.close)

    def register(self, device='pc-teste', label='estudos', device_id=None):
        payload = {'device_name': device, 'label': label}
        if device_id is not None:
            payload['device_id'] = device_id
        resp = self.client.post('/v1/folders', json=payload)
        return resp

    def upload(self, folder_id, rel_path, content, base_version=0, sha256=None, citation_keys=None):
        data = {'folder_id': folder_id, 'relative_path': rel_path,
                'sha256': sha256 if sha256 is not None else checksum(content),
                'base_version': str(base_version)}
        if citation_keys:
            data['citation_keys'] = list(citation_keys)
        return self.client.post(
            '/v1/imports',
            data=data,
            files={'file': (Path(rel_path).name, content, 'application/octet-stream')},
        )

    def seed_indexed_pdf(self, folder_id, rel_path='artigos/estudo.pdf', key='silva2025',
                         doi='10.1000/silva2025', mode='OCR'):
        bib = (f'@article{{{key}, title={{Estudo sobre nuvem veicular}}, '
               f'year=2025, doi={{{doi}}}}}').encode('utf-8')
        r_bib = self.upload(folder_id, 'referencias/base.bib', bib)
        self.assertEqual(r_bib.status_code, 201, r_bib.text)

        pdf_bytes = b'%PDF-1.4 fake document content'
        r_pdf = self.upload(folder_id, rel_path, pdf_bytes, citation_keys=[key])
        self.assertEqual(r_pdf.status_code, 201, r_pdf.text)
        item_id = r_pdf.json()['item_id']
        digest = r_pdf.json()['sha256']

        lib = Library(self.data_dir)
        try:
            rev_id = lib.db.execute(
                'SELECT id FROM current_revision WHERE item_id=?', (item_id,)
            ).fetchone()[0]
            with lib.db:
                lib.db.execute('INSERT OR IGNORE INTO embedding_model VALUES(?,?,?,?)',
                               (MODEL_ID, 'fixture', '1', DIM))
                for idx, (page, body) in enumerate([
                    (1, 'Load balancing distributes vehicular tasks across idle nodes.'),
                    (2, 'Security and privacy challenges remain open in vehicular clouds.'),
                ]):
                    cid = lib.db.execute(
                        '''INSERT INTO chunk(revision_id,position,content,section,page_start,page_end)
                        VALUES(?,?,?,?,?,?)''',
                        (rev_id, idx, body, mode, page, page),
                    ).lastrowid
                    lib.db.execute('INSERT INTO embedding VALUES(?,?,?,?)',
                                   (cid, MODEL_ID, DIM, np.eye(1, DIM, k=idx, dtype='<f4').tobytes()))
                lib.db.execute(
                    "UPDATE extraction SET text_content='body text', status='ready' WHERE revision_id=?",
                    (rev_id,),
                )
        finally:
            lib.db.close()

        sdb = sqlite3.connect(self.data_dir / 'structured.db')
        try:
            with sdb:
                sdb.execute('''CREATE TABLE IF NOT EXISTS passages(
                    digest TEXT, fmt TEXT, pos INTEGER, page INTEGER, mode TEXT, heading TEXT,
                    body TEXT, before_text TEXT, after_text TEXT, vector BLOB,
                    PRIMARY KEY(digest,fmt,pos))''')
                for idx, (page, heading, body, before, after) in enumerate([
                    (1, '3.1 Load Balancing',
                     'Load balancing distributes vehicular tasks across idle nodes.',
                     'Previously we defined the scheduler.', 'Next we evaluate latency.'),
                    (2, '4. Security',
                     'Security and privacy challenges remain open in vehicular clouds.',
                     'Privacy matters for drivers.', 'Encryption adds overhead.'),
                ]):
                    sdb.execute(
                        'INSERT INTO passages VALUES(?,?,?,?,?,?,?,?,?,?)',
                        (digest, FORMAT, idx, page, mode, heading, body, before, after,
                         np.eye(1, DIM, k=idx, dtype='<f4').tobytes()),
                    )
        finally:
            sdb.close()
        return item_id, key, doi

    def test_health_and_folders(self):
        h = self.client.get('/health')
        self.assertEqual(h.status_code, 200)
        self.assertEqual(h.json()['status'], 'ok')
        self.assertEqual(h.json()['schema_version'], 2)

        r1 = self.register('notebook', 'mestrado')
        self.assertEqual(r1.status_code, 201)
        device_id = r1.json()['device_id']

        r2 = self.register('notebook', 'projetos', device_id=device_id)
        self.assertEqual(r2.status_code, 201)
        self.assertEqual(r2.json()['device_id'], device_id)

        dup = self.register('notebook', 'mestrado', device_id=device_id)
        self.assertEqual(dup.status_code, 409)

        missing = self.register('notebook', 'outra', device_id='nao-existe')
        self.assertEqual(missing.status_code, 404)

        listed = self.client.get('/v1/folders')
        self.assertEqual(listed.status_code, 200)
        self.assertEqual(len(listed.json()['folders']), 2)

    def test_note_lifecycle_conflict_and_content(self):
        folder_id = self.register().json()['folder_id']
        v1_bytes = '# Primeira ideia\nBalanceamento de carga em nuvem veicular.\n'.encode('utf-8')
        r1 = self.upload(folder_id, 'notas/ideia.md', v1_bytes, base_version=0)
        self.assertEqual(r1.status_code, 201, r1.text)
        body1 = r1.json()
        item_id = body1['item_id']
        self.assertEqual(body1['revision'], 1)
        self.assertTrue(body1['created'])
        self.assertEqual(body1['title'], 'Primeira ideia')
        self.assertEqual(body1['extraction_status'], 'ready')
        self.assertTrue(body1['indexed'])

        # Reenvio idempotente retorna 200 e mesma revisão
        dup = self.upload(folder_id, 'notas/ideia.md', v1_bytes, base_version=0)
        self.assertEqual(dup.status_code, 200, dup.text)
        self.assertEqual(dup.json()['item_id'], item_id)
        self.assertEqual(dup.json()['revision'], 1)
        self.assertFalse(dup.json()['created'])

        # Edição gera revisão 2
        v2_bytes = '# Segunda ideia\nTexto revisado com foco em latência.\n'.encode('utf-8')
        r2 = self.upload(folder_id, 'notas/ideia.md', v2_bytes, base_version=1)
        self.assertEqual(r2.status_code, 201, r2.text)
        self.assertEqual(r2.json()['revision'], 2)
        self.assertTrue(r2.json()['created'])
        self.assertEqual(r2.json()['title'], 'Segunda ideia')

        # Conflito com base antiga retorna 409 com detalhes e não sobrescreve
        conflict = self.upload(folder_id, 'notas/ideia.md', b'# Conflito\nNao salvar', base_version=1)
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(conflict.json()['item_id'], item_id)
        self.assertEqual(conflict.json()['current_version'], 2)
        self.assertEqual(conflict.json()['base_version'], 1)

        items = self.client.get('/v1/items', params={'folder_id': folder_id, 'kind': 'note'})
        self.assertEqual(items.status_code, 200)
        self.assertEqual(items.json()['total'], 1)
        self.assertEqual(items.json()['items'][0]['current_version'], 2)

        versions = self.client.get(f'/v1/items/{item_id}/versions')
        self.assertEqual(versions.status_code, 200)
        self.assertEqual([v['revision'] for v in versions.json()['versions']], [1, 2])

        c1 = self.client.get(f'/v1/items/{item_id}/versions/1/content')
        self.assertEqual(c1.status_code, 200)
        self.assertEqual(c1.content, v1_bytes)
        self.assertEqual(c1.headers['x-content-sha256'], checksum(v1_bytes))
        self.assertEqual(c1.headers['etag'], f'"{checksum(v1_bytes)}"')

        c2 = self.client.get(f'/v1/items/{item_id}/versions/2/content')
        self.assertEqual(c2.status_code, 200)
        self.assertEqual(c2.content, v2_bytes)

        c9 = self.client.get(f'/v1/items/{item_id}/versions/9/content')
        self.assertEqual(c9.status_code, 404)

    def test_bibtex_pdf_and_validation_errors(self):
        folder_id = self.register().json()['folder_id']

        # PDF sem referência é aceito e fica pendente de indexação
        pdf_orphan = self.upload(folder_id, 'artigos/sem-ref.pdf', b'%PDF-1.4 orphan')
        self.assertEqual(pdf_orphan.status_code, 201, pdf_orphan.text)
        self.assertEqual(pdf_orphan.json()['extraction_status'], 'pending')
        self.assertFalse(pdf_orphan.json()['indexed'])

        # BibTeX válido fica ready
        bib = b'@article{a,title={Titulo A},year=2025,doi={10.1/a}}'
        r_bib = self.upload(folder_id, 'refs/a.bib', bib)
        self.assertEqual(r_bib.status_code, 201, r_bib.text)
        self.assertEqual(r_bib.json()['extraction_status'], 'ready')

        # BibTeX inválido retorna 400 e não persiste
        bad_bib = b'@article{b,title={Aberto'
        self.assertEqual(self.upload(folder_id, 'refs/b.bib', bad_bib).status_code, 400)

        # DOI duplicado em outra chave retorna 409
        dup_doi = b'@article{c,title={Outro},doi={10.1/A}}'
        self.assertEqual(self.upload(folder_id, 'refs/c.bib', dup_doi).status_code, 409)

        # Pasta desconhecida retorna 403
        self.assertEqual(self.upload('pasta-invalida', 'notas/a.md', b'ola').status_code, 403)

        # Caminhos inválidos retornam 400
        for bad_path in ['../a.md', '/abs.md', 'C:/a.md', '.oculto.md', 'a.exe']:
            self.assertEqual(self.upload(folder_id, bad_path, b'ola').status_code, 400, bad_path)

        # Hash divergente retorna 400
        self.assertEqual(
            self.upload(folder_id, 'notas/h.md', b'conteudo', sha256='0' * 64).status_code, 400
        )

        # Arquivo acima de 32 MiB retorna 413 durante a recepção
        oversized = b'%PDF-' + (b'0' * (32 * 1024 * 1024))
        self.assertEqual(self.upload(folder_id, 'artigos/grande.pdf', oversized).status_code, 413)

        # Apenas 1 PDF e 1 BibTeX válidos foram persistidos
        items = self.client.get('/v1/items').json()
        self.assertEqual(items['total'], 2)

    def test_search_without_index_is_graceful(self):
        folder_id = self.register().json()['folder_id']
        self.upload(folder_id, 'notas/n.md', '# Nota\nBalanceamento de carga distribuido'.encode('utf-8'))
        r = self.client.post('/v1/search', json={
            'query': 'Balanceamento de carga',
            'mode': 'hybrid',
            'scope': 'documents',
        })
        self.assertEqual(r.status_code, 200)
        self.assertFalse(r.json()['index_ready'])
        self.assertEqual(r.json()['results'], [])

        ra = self.client.post('/v1/search', json={
            'query': 'Balanceamento de carga',
            'mode': 'hybrid',
            'scope': 'all',
        })
        self.assertEqual(ra.status_code, 200)
        self.assertTrue(ra.json()['index_ready'])
        self.assertEqual(len(ra.json()['results']), 1)
        self.assertEqual(ra.json()['results'][0]['kind'], 'note')

        rn = self.client.post('/v1/search', json={'query': 'Balanceamento de carga', 'mode': 'notes'})
        self.assertEqual(rn.status_code, 200)
        self.assertEqual(len(rn.json()['results']), 1)

    def test_search_all_modes_and_model_reuse(self):
        folder_id = self.register().json()['folder_id']
        item_id, key, doi = self.seed_indexed_pdf(folder_id)

        # Nota associada para testar modo notes com filtro
        r_note = self.upload(
            folder_id, 'notas/resumo.md',
            '# Resumo\nBalanceamento de carga reduz latencia'.encode('utf-8'),
            citation_keys=[key],
        )
        self.assertEqual(r_note.status_code, 201)

        for mode in ('semantic', 'hybrid', 'rerank', 'refined'):
            resp = self.client.post('/v1/search', json={
                'query': 'balanceamento de carga',
                'mode': mode,
                'citation_key': key,
                'limit': 3,
            })
            self.assertEqual(resp.status_code, 200, resp.text)
            body = resp.json()
            self.assertTrue(body['index_ready'])
            self.assertGreaterEqual(len(body['results']), 1)
            hit = body['results'][0]
            self.assertEqual(hit['item_id'], item_id)
            self.assertEqual(hit['revision'], 1)
            self.assertEqual(hit['citation_key'], key)
            self.assertEqual(hit['doi'], doi)
            self.assertTrue(hit['ocr'])
            self.assertEqual(hit['page'], 1)
            if mode == 'refined':
                self.assertIsNotNone(hit['context'])
                self.assertEqual(hit['context']['section'], '3.1 Load Balancing')
                self.assertIn('Previously', hit['context']['before'])
            else:
                self.assertIsNone(hit['context'])

        # Filtro por DOI (case-insensitive)
        by_doi = self.client.post('/v1/search', json={
            'query': 'balanceamento',
            'mode': 'hybrid',
            'doi': doi.upper(),
        })
        self.assertEqual(by_doi.status_code, 200)
        self.assertEqual(by_doi.json()['citation_key'], key)
        self.assertGreaterEqual(len(by_doi.json()['results']), 1)

        # DOI inexistente retorna vazio
        no_doi = self.client.post('/v1/search', json={
            'query': 'balanceamento',
            'mode': 'hybrid',
            'doi': '10.9999/inexistente',
        })
        self.assertEqual(no_doi.status_code, 200)
        self.assertEqual(no_doi.json()['results'], [])

        # Modo notes filtrado por DOI
        notes_resp = self.client.post('/v1/search', json={
            'query': 'Balanceamento de carga',
            'mode': 'notes',
            'doi': doi,
        })
        self.assertEqual(notes_resp.status_code, 200)
        self.assertEqual(len(notes_resp.json()['results']), 1)
        self.assertIsNone(notes_resp.json()['results'][0]['page'])

        # Aviso de evidência insuficiente quando todos os logits são negativos no modo refinado
        self.reranker.scores = [-2.5, -1.2]
        warn_resp = self.client.post('/v1/search', json={
            'query': 'pergunta fora do tema',
            'mode': 'refined',
        })
        self.assertEqual(warn_resp.status_code, 200)
        self.assertTrue(warn_resp.json()['insufficient_evidence'])
        self.assertIsNotNone(warn_resp.json()['warning'])
        self.assertIsNotNone(warn_resp.json()['results'][0]['warning'])

    def test_paragraphs_mode_and_fallback_without_cross_encoder(self):
        # Cria app sem reranker e com models_dir vazio (sem cross/)
        empty_models = self.root / 'no_models'
        empty_models.mkdir()
        app_no_cross = create_app(
            data_dir=self.data_dir,
            models_dir=empty_models,
            encoder=self.encoder,
            reranker=None,
            auto_worker=False,
        )
        with TestClient(app_no_cross) as client:
            health = client.get('/health').json()
            self.assertFalse(health['models']['e5'])
            self.assertFalse(health['models']['cross'])

            folder_id = client.post('/v1/folders', json={'device_name': 'pc', 'label': 'p'}).json()['folder_id']
            self.seed_indexed_pdf(folder_id)

            # Modo paragraphs devolve contexto sem Cross-Encoder nem logit
            p_resp = client.post('/v1/search', json={
                'query': 'balanceamento de carga',
                'mode': 'paragraphs',
                'limit': 2,
            })
            self.assertEqual(p_resp.status_code, 200, p_resp.text)
            p_body = p_resp.json()
            self.assertTrue(p_body['index_ready'])
            self.assertFalse(p_body['insufficient_evidence'])
            self.assertIsNotNone(p_body['results'][0]['context'])
            self.assertIsNone(p_body['results'][0]['logit'])

            # Sem cross/, refined e rerank fazem fallback gracioso em vez de falhar
            ref_resp = client.post('/v1/search', json={
                'query': 'balanceamento de carga',
                'mode': 'refined',
            })
            self.assertEqual(ref_resp.status_code, 200)
            self.assertIsNotNone(ref_resp.json()['results'][0]['context'])
            self.assertIsNone(ref_resp.json()['results'][0]['logit'])

            rr_resp = client.post('/v1/search', json={
                'query': 'balanceamento de carga',
                'mode': 'rerank',
            })
            self.assertEqual(rr_resp.status_code, 200)
            self.assertEqual(rr_resp.json()['mode'], 'hybrid')
            self.assertGreaterEqual(len(rr_resp.json()['results']), 1)

    def test_note_tags_embeddings_and_unified_search(self):
        app = create_app(
            data_dir=self.data_dir,
            encoder=self.encoder,
            reranker=self.reranker,
            auto_worker=True,
        )
        def up(folder_id, rel_path, content, citation_keys=None):
            data = {'folder_id': folder_id, 'relative_path': rel_path,
                    'sha256': checksum(content), 'base_version': '0'}
            if citation_keys:
                data['citation_keys'] = list(citation_keys)
            return client.post('/v1/imports', data=data,
                               files={'file': (Path(rel_path).name, content, 'application/octet-stream')})

        with TestClient(app) as client:
            folder_id = client.post('/v1/folders', json={'device_name': 'pc', 'label': 'bib'}).json()['folder_id']
            self.seed_indexed_pdf(folder_id)

            note_yaml = (
                '---\n'
                'tags: [blog, sistemas-distribuidos]\n'
                '---\n\n'
                '# Como escrever sobre latência\n\n'
                'Balanceamento de carga ajuda a reduzir latência em artigos técnicos.\n'
            ).encode('utf-8')
            r_n1 = up(folder_id, 'notas/blog/latencia.md', note_yaml)
            self.assertEqual(r_n1.status_code, 201, r_n1.text)
            self.assertEqual(r_n1.json()['title'], 'Como escrever sobre latência')
            self.assertEqual(r_n1.json()['tags'], ['blog', 'sistemas-distribuidos'])

            note_plain = (
                '# Anotação simples\n\n'
                'Tags: mestrado, #escrita\n\n'
                'Autoridade técnica se constrói revisando evidências primárias.\n'
            ).encode('utf-8')
            r_n2 = up(folder_id, 'notas/mestrado/autoridade.md', note_plain)
            self.assertEqual(r_n2.status_code, 201, r_n2.text)
            self.assertEqual(r_n2.json()['tags'], ['escrita', 'mestrado'])

            self.assertTrue(app.state.service.wait_for_indexing(timeout=10.0))

            tags_resp = client.get('/v1/tags').json()
            tag_names = [t['name'] for t in tags_resp['tags']]
            self.assertEqual(tag_names, ['blog', 'escrita', 'mestrado', 'sistemas-distribuidos'])

            by_tag = client.get('/v1/items', params={'tag': 'blog'}).json()
            self.assertEqual(by_tag['total'], 1)
            self.assertEqual(by_tag['items'][0]['relative_path'], 'notas/blog/latencia.md')

            # Busca unificada (PDF + notas)
            unified = client.post('/v1/search', json={
                'query': 'balanceamento latência',
                'mode': 'hybrid',
                'scope': 'all',
                'limit': 5,
            }).json()
            kinds = {r['kind'] for r in unified['results']}
            self.assertIn('document', kinds)
            self.assertIn('note', kinds)

            # Filtro por escopo notes + tag
            only_blog = client.post('/v1/search', json={
                'query': 'latência',
                'mode': 'hybrid',
                'scope': 'notes',
                'tag': 'blog',
            }).json()
            self.assertEqual(len(only_blog['results']), 1)
            self.assertEqual(only_blog['results'][0]['kind'], 'note')
            self.assertEqual(only_blog['results'][0]['relative_path'], 'notas/blog/latencia.md')

            # Filtro por escopo documents retorna apenas PDF
            only_docs = client.post('/v1/search', json={
                'query': 'balanceamento',
                'mode': 'paragraphs',
                'scope': 'documents',
            }).json()
            self.assertTrue(only_docs['results'])
            self.assertTrue(all(r['kind'] == 'document' for r in only_docs['results']))

    def test_notes_fts_tokenized_fallback_without_embeddings(self):
        empty_models = self.root / 'empty_models'
        empty_models.mkdir()
        app = create_app(
            data_dir=self.data_dir,
            models_dir=empty_models,
            encoder=None,
            auto_worker=False,
        )
        with TestClient(app) as client:
            folder_id = client.post('/v1/folders', json={'device_name': 'pc', 'label': 'n'}).json()['folder_id']
            content = '# Ideia\n\nEscrita técnica melhora muito quando construímos autoridade com fontes reais.\n'.encode('utf-8')
            self.assertEqual(self.upload(folder_id, 'notas/ideia.md', content).status_code, 201)

            # Palavras não adjacentes agora são encontradas via BM25 OR
            resp = client.post('/v1/search', json={
                'query': 'escrita autoridade',
                'mode': 'notes',
            }).json()
            self.assertEqual(len(resp['results']), 1)
            self.assertEqual(resp['results'][0]['kind'], 'note')

    def test_folder_sync_client_end_to_end(self):
        watch_dir = self.root / 'pasta_ficticia'
        state_file = self.root / 'estado_sync.json'
        (watch_dir / 'notas').mkdir(parents=True)
        (watch_dir / 'referencias').mkdir(parents=True)
        (watch_dir / 'artigos').mkdir(parents=True)

        note = watch_dir / 'notas' / 'ideia.md'
        note.write_bytes('# Ideia inicial\nConteudo v1'.encode('utf-8'))
        (watch_dir / 'referencias' / 'obras.bib').write_bytes(
            b'@article{k1,title={Obra Ficticia},year=2026}'
        )
        (watch_dir / 'artigos' / 'paper.pdf').write_bytes(b'%PDF-1.4 ficticio')
        # Arquivos que devem ser ignorados
        (watch_dir / '.oculto.md').write_bytes(b'ignorar')
        (watch_dir / '~temp.md').write_bytes(b'ignorar')
        (watch_dir / 'outro.txt').write_bytes(b'ignorar')

        sync = FolderSyncClient(
            folder=watch_dir,
            api_url='http://testserver',
            device_name='pc-ficticio',
            label='acervo-ficticio',
            state_file=state_file,
            client=self.client,
        )
        first = sync.scan(require_stability=True)
        self.assertEqual(first['notas/ideia.md']['status'], 'aguardando_estabilidade')
        self.assertNotIn('.oculto.md', first)

        second = sync.scan(require_stability=True)
        self.assertEqual(second['notas/ideia.md']['status'], 'enviado')
        self.assertEqual(second['referencias/obras.bib']['status'], 'enviado')
        self.assertEqual(second['artigos/paper.pdf']['status'], 'enviado')
        self.assertEqual(len(second), 3)

        # Reenvio sem alterações não duplica
        third = sync.scan(require_stability=True)
        self.assertEqual(third['notas/ideia.md']['status'], 'inalterado')

        # Edição gera revisão 2
        note.write_bytes('# Ideia editada\nConteudo v2'.encode('utf-8'))
        self.assertEqual(sync.scan(require_stability=True)['notas/ideia.md']['status'],
                         'aguardando_estabilidade')
        edited = sync.scan(require_stability=True)
        self.assertEqual(edited['notas/ideia.md']['status'], 'enviado')
        self.assertEqual(edited['notas/ideia.md']['revision'], 2)
        item_id = edited['notas/ideia.md']['item_id']

        # Exclusão local nunca apaga a cópia remota nem o histórico
        note.unlink()
        sync.scan(require_stability=True)
        versions = self.client.get(f'/v1/items/{item_id}/versions').json()
        self.assertEqual(versions['current_version'], 2)
        self.assertEqual(
            self.client.get(f'/v1/items/{item_id}/versions/1/content').content,
            b'# Ideia inicial\nConteudo v1',
        )

    def test_reconcile_move_rename_preserves_identity_and_rejects_ambiguous_copies(self):
        folder_id = self.register().json()['folder_id']
        bib = b'@article{silva2025,title={Obra Reconcile},year=2025,doi={10.1000/rec}}'
        self.assertEqual(self.upload(folder_id, 'referencias/base.bib', bib).status_code, 201)

        v1 = '# Titulo Fixo\nNota sobre reconciliacao segura.\n'.encode('utf-8')
        v2 = '# Titulo Fixo\nNota revisada sobre reconciliacao segura.\n'.encode('utf-8')
        r1 = self.upload(folder_id, 'notas/orig.md', v1, citation_keys=['silva2025'])
        self.assertEqual(r1.status_code, 201)
        item_id = r1.json()['item_id']
        r2 = self.upload(folder_id, 'notas/orig.md', v2, base_version=1)
        self.assertEqual(r2.status_code, 201)

        # Move/rename 1-para-1 preserva item_id, revisões, título e vínculo
        rec = self.client.post(f'/v1/folders/{folder_id}/reconcile', json={
            'files': [
                {'relative_path': 'referencias/base.bib', 'sha256': checksum(bib)},
                {'relative_path': 'notas/pasta/renomeada.md', 'sha256': checksum(v2)},
            ],
        })
        self.assertEqual(rec.status_code, 200, rec.text)
        body = rec.json()
        self.assertEqual(len(body['moved']), 1)
        self.assertEqual(body['moved'][0]['item_id'], item_id)
        self.assertEqual(body['moved'][0]['old_relative_path'], 'notas/orig.md')
        self.assertEqual(body['moved'][0]['relative_path'], 'notas/pasta/renomeada.md')
        self.assertEqual(body['archived'], [])

        vers = self.client.get(f'/v1/items/{item_id}/versions').json()
        self.assertEqual([v['revision'] for v in vers['versions']], [1, 2])
        self.assertEqual(vers['relative_path'], 'notas/pasta/renomeada.md')
        self.assertEqual(vers['title'], 'Titulo Fixo')
        items = self.client.get('/v1/items', params={'citation_key': 'silva2025'}).json()
        self.assertEqual(items['total'], 1)
        self.assertEqual(items['items'][0]['item_id'], item_id)

        # Cópias ambíguas: 2 ausentes com mesmo hash e 1 novo -> NÃO unir
        dup_bytes = '# Copia Dupla\nTexto identico duplicado.\n'.encode('utf-8')
        dup_sha = checksum(dup_bytes)
        d1 = self.upload(folder_id, 'notas/copia1.md', dup_bytes)
        d2 = self.upload(folder_id, 'notas/copia2.md', dup_bytes)
        self.assertEqual(d1.status_code, 201)
        self.assertEqual(d2.status_code, 201)
        self.assertNotEqual(d1.json()['item_id'], d2.json()['item_id'])

        rec_amb = self.client.post(f'/v1/folders/{folder_id}/reconcile', json={
            'files': [
                {'relative_path': 'referencias/base.bib', 'sha256': checksum(bib)},
                {'relative_path': 'notas/pasta/renomeada.md', 'sha256': checksum(v2)},
                {'relative_path': 'notas/copia-nova.md', 'sha256': dup_sha},
            ],
        })
        self.assertEqual(rec_amb.status_code, 200)
        amb_body = rec_amb.json()
        self.assertEqual(amb_body['moved'], [])
        self.assertEqual(len(amb_body['ambiguous']), 1)
        self.assertEqual(len(amb_body['archived']), 2)

        # Novo caminho entra como item independente
        d3 = self.upload(folder_id, 'notas/copia-nova.md', dup_bytes)
        self.assertEqual(d3.status_code, 201)
        self.assertNotIn(d3.json()['item_id'], {d1.json()['item_id'], d2.json()['item_id']})

        # Cópia sem remoção do original não une
        rec_copy = self.client.post(f'/v1/folders/{folder_id}/reconcile', json={
            'files': [
                {'relative_path': 'referencias/base.bib', 'sha256': checksum(bib)},
                {'relative_path': 'notas/pasta/renomeada.md', 'sha256': checksum(v2)},
                {'relative_path': 'notas/copia-nova.md', 'sha256': dup_sha},
                {'relative_path': 'notas/copia-extra.md', 'sha256': dup_sha},
            ],
        })
        self.assertEqual(rec_copy.status_code, 200)
        self.assertEqual(rec_copy.json()['moved'], [])
        self.assertEqual(rec_copy.json()['archived'], [])

        # Renomeação apenas de maiúsculas/minúsculas mantém identidade
        rec_case = self.client.post(f'/v1/folders/{folder_id}/reconcile', json={
            'files': [
                {'relative_path': 'referencias/base.bib', 'sha256': checksum(bib)},
                {'relative_path': 'notas/Pasta/Renomeada.md', 'sha256': checksum(v2)},
                {'relative_path': 'notas/copia-nova.md', 'sha256': dup_sha},
            ],
        })
        self.assertEqual(rec_case.status_code, 200)
        self.assertEqual(len(rec_case.json()['moved']), 1)
        self.assertEqual(rec_case.json()['moved'][0]['item_id'], item_id)
        self.assertEqual(rec_case.json()['moved'][0]['relative_path'], 'notas/Pasta/Renomeada.md')

    def test_archive_hides_from_search_and_allows_restore(self):
        folder_id = self.register().json()['folder_id']
        pdf_id, key, _doi = self.seed_indexed_pdf(folder_id)
        note_bytes = '---\ntags: [arquivotest]\n---\n# Nota Teste\nBalanceamento de carga secreto.\n'.encode('utf-8')
        note_res = self.upload(folder_id, 'notas/secreta.md', note_bytes, citation_keys=[key])
        self.assertEqual(note_res.status_code, 201)
        note_id = note_res.json()['item_id']

        # Antes de arquivar, ambos aparecem
        self.assertEqual(self.client.get('/v1/items').json()['total'], 3)
        self.assertEqual(self.client.get('/v1/tags').json()['total'], 1)
        self.assertEqual(self.client.get('/health').json()['archived_items'], 0)

        # Arquivar PDF oculta de todas as buscas de documento, inclusive ao limpar cache
        arch_pdf = self.client.post(f'/v1/items/{pdf_id}/archive')
        self.assertEqual(arch_pdf.status_code, 200)
        self.assertTrue(arch_pdf.json()['archived'])
        self.assertEqual(self.client.get('/v1/items').json()['total'], 2)
        self.assertEqual(self.client.get('/v1/items', params={'include_archived': True}).json()['total'], 3)
        self.assertEqual(self.client.get('/v1/items', params={'archived_only': True}).json()['total'], 1)
        self.assertEqual(self.client.get('/health').json()['archived_items'], 1)
        self.assertEqual(self.client.post(f'/v1/items/{pdf_id}/reindex').status_code, 409)

        for mode in ('hybrid', 'semantic', 'rerank', 'paragraphs', 'refined'):
            sr = self.client.post('/v1/search', json={
                'query': 'balanceamento de carga',
                'mode': mode,
                'scope': 'documents',
            })
            self.assertEqual(sr.status_code, 200)
            self.assertEqual(sr.json()['results'], [], mode)

        # Arquivar nota oculta de notes, tags e list_items
        arch_note = self.client.post(f'/v1/items/{note_id}/archive')
        self.assertEqual(arch_note.status_code, 200)
        self.assertEqual(self.client.get('/v1/tags').json()['total'], 0)
        notes_sr = self.client.post('/v1/search', json={'query': 'secreto', 'mode': 'notes'}).json()
        self.assertEqual(notes_sr['results'], [])
        self.assertEqual(self.client.get('/v1/items', params={'q': 'secreto'}).json()['total'], 0)
        self.assertEqual(self.client.get('/v1/items', params={'q': 'secreto', 'include_archived': True}).json()['total'], 1)

        # Conteúdo histórico continua disponível enquanto arquivado
        self.assertEqual(self.client.get(f'/v1/items/{note_id}/versions/1/content').content, note_bytes)

        # Restaurar ambos devolve à busca, às tags e ao health
        self.assertEqual(self.client.post(f'/v1/items/{pdf_id}/restore').status_code, 200)
        self.assertEqual(self.client.post(f'/v1/items/{note_id}/restore').status_code, 200)
        self.assertEqual(self.client.get('/health').json()['archived_items'], 0)
        self.assertEqual(self.client.get('/v1/tags').json()['total'], 1)
        notes_sr2 = self.client.post('/v1/search', json={'query': 'secreto', 'mode': 'notes'}).json()
        self.assertEqual(len(notes_sr2['results']), 1)
        doc_sr2 = self.client.post('/v1/search', json={
            'query': 'balanceamento de carga',
            'mode': 'refined',
            'scope': 'documents',
        }).json()
        self.assertGreaterEqual(len(doc_sr2['results']), 1)
        self.assertTrue(all(r['item_id'] == pdf_id for r in doc_sr2['results']))

    def test_reconcile_blocks_mass_archive_on_disconnected_or_empty_folder(self):
        folder_id = self.register().json()['folder_id']
        for i in range(6):
            r = self.upload(folder_id, f'notas/n{i}.md', f'# Nota {i}\nTexto {i}.'.encode('utf-8'))
            self.assertEqual(r.status_code, 201)

        # 1) root_available=False bloqueia qualquer arquivamento
        r_unavail = self.client.post(f'/v1/folders/{folder_id}/reconcile', json={
            'files': [],
            'root_available': False,
        })
        self.assertEqual(r_unavail.status_code, 200)
        self.assertTrue(r_unavail.json()['mass_archive_blocked'])
        self.assertEqual(r_unavail.json()['block_reason'], 'folder_unavailable')
        self.assertEqual(self.client.get('/v1/items').json()['total'], 6)

        # 2) Snapshot vazio com >= 2 ativos bloqueia arquivamento em massa
        r_empty = self.client.post(f'/v1/folders/{folder_id}/reconcile', json={
            'files': [],
            'root_available': True,
        })
        self.assertEqual(r_empty.status_code, 200)
        self.assertTrue(r_empty.json()['mass_archive_blocked'])
        self.assertEqual(r_empty.json()['block_reason'], 'empty_snapshot')
        self.assertEqual(self.client.get('/v1/items').json()['total'], 6)

        # 3) >= 5 ausentes e >= 80% do acervo bloqueia arquivamento em massa
        r_thresh = self.client.post(f'/v1/folders/{folder_id}/reconcile', json={
            'files': [{'relative_path': 'notas/n0.md', 'sha256': checksum(b'# Nota 0\nTexto 0.')}],
            'root_available': True,
        })
        self.assertEqual(r_thresh.status_code, 200)
        self.assertTrue(r_thresh.json()['mass_archive_blocked'])
        self.assertEqual(r_thresh.json()['block_reason'], 'mass_archive_threshold')
        self.assertEqual(self.client.get('/v1/items').json()['total'], 6)

        # 4) Override explícito allow_mass_archive=True permite arquivar
        r_allow = self.client.post(f'/v1/folders/{folder_id}/reconcile', json={
            'files': [{'relative_path': 'notas/n0.md', 'sha256': checksum(b'# Nota 0\nTexto 0.')}],
            'root_available': True,
            'allow_mass_archive': True,
        })
        self.assertEqual(r_allow.status_code, 200)
        self.assertFalse(r_allow.json()['mass_archive_blocked'])
        self.assertEqual(len(r_allow.json()['archived']), 5)
        self.assertEqual(self.client.get('/v1/items').json()['total'], 1)
        self.assertEqual(self.client.get('/v1/items', params={'archived_only': True}).json()['total'], 5)


if __name__ == '__main__':
    unittest.main()
