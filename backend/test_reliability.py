"""Testes de confiabilidade da ingestão e processamento assíncrono por revisão."""
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import unittest

from config import bootstrap_paths

bootstrap_paths()

import httpx
from fastapi.testclient import TestClient

from api import create_app
from library import Library, checksum
from semantic import DIM, np
from worker import index_pdf_revision

PROTOTIPOS = Path(__file__).resolve().parents[1] / 'prototipos'
if str(PROTOTIPOS) not in sys.path:
    sys.path.insert(0, str(PROTOTIPOS))

from enviar_pasta import FolderSyncClient


class DummyEncoder:
    """Codificador determinístico compatível com passagens e consultas."""

    def encode(self, texts, prefix):
        out = np.zeros((len(texts), DIM), dtype='<f4')
        for idx, text in enumerate(texts):
            low = text.casefold()
            if 'alpha' in low or 'primeira' in low:
                out[idx, 0] = 1.0
            elif 'beta' in low or 'segunda' in low:
                out[idx, 1] = 1.0
            elif 'gamma' in low or 'real' in low or 'vehicular' in low:
                out[idx, 2] = 1.0
            else:
                out[idx, 3] = 1.0
        return out


class DummyReranker:
    def score(self, query, texts):
        q = query.casefold()
        scores = []
        for t in texts:
            low = t.casefold()
            scores.append(2.0 if any(tok in low for tok in q.split() if len(tok) > 3) else -1.0)
        return scores


def build_minimal_pdf(text):
    """Constrói um PDF 1.4 válido mínimo com camada de texto extraível pelo pypdfium2."""
    safe = text.replace('\\', '\\\\').replace('(', '\\(').replace(')', '\\)')
    stream = f'BT /F1 12 Tf 40 720 Td ({safe}) Tj ET'.encode('ascii')
    objects = [
        b'1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n',
        b'2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n',
        (b'3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] '
         b'/Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >> endobj\n'),
        f'4 0 obj << /Length {len(stream)} >> stream\n'.encode('ascii') + stream + b'\nendstream endobj\n',
        b'5 0 obj << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> endobj\n',
    ]
    buf = bytearray(b'%PDF-1.4\n')
    offsets = [0]
    for obj in objects:
        offsets.append(len(buf))
        buf.extend(obj)
    xref_pos = len(buf)
    buf.extend(f'xref\n0 {len(offsets)}\n'.encode('ascii'))
    buf.extend(b'0000000000 65535 f \n')
    for off in offsets[1:]:
        buf.extend(f'{off:010d} 00000 n \n'.encode('ascii'))
    buf.extend(
        f'trailer << /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n'.encode('ascii')
    )
    return bytes(buf)


class ReliabilityTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.data_dir = self.root / 'data'

    def _register(self, client, device='pc-teste', label='acervo'):
        r = client.post('/v1/folders', json={'device_name': device, 'label': label})
        self.assertEqual(r.status_code, 201, r.text)
        return r.json()['folder_id']

    def _upload(self, client, folder_id, rel_path, content, base_version=0, citation_keys=None):
        data = {
            'folder_id': folder_id,
            'relative_path': rel_path,
            'sha256': checksum(content),
            'base_version': str(base_version),
        }
        if citation_keys:
            data['citation_keys'] = list(citation_keys)
        return client.post(
            '/v1/imports',
            data=data,
            files={'file': (Path(rel_path).name, content, 'application/octet-stream')},
        )

    def test_out_of_order_pdf_then_bib_and_late_association(self):
        pages_map = {
            b'%PDF-1.4 alpha doc': [
                (1, 'texto', '3.1 Overview\nAlpha load balancing distributes vehicular computing tasks evenly across nodes.')
            ],
        }

        def extractor(src, _cache, _models):
            return pages_map[Path(src).read_bytes()]

        app = create_app(
            data_dir=self.data_dir,
            encoder=DummyEncoder(),
            reranker=DummyReranker(),
            page_extractor=extractor,
            auto_worker=True,
        )
        with TestClient(app) as client:
            folder_id = self._register(client)
            r_pdf = self._upload(client, folder_id, 'artigos/alpha.pdf', b'%PDF-1.4 alpha doc')
            self.assertEqual(r_pdf.status_code, 201, r_pdf.text)
            item_id = r_pdf.json()['item_id']

            self.assertTrue(app.state.service.wait_for_indexing(timeout=10.0))

            # Busca já encontra o PDF mesmo antes do BibTeX chegar
            s0 = client.post('/v1/search', json={'query': 'alpha balancing', 'mode': 'hybrid'}).json()
            self.assertTrue(s0['index_ready'])
            self.assertEqual(len(s0['results']), 1)
            self.assertEqual(s0['results'][0]['citation_key'], '')

            # BibTeX chega depois com duas obras
            bib = (
                b'@article{alpha2025,title={Alpha Paper},year=2025,doi={10.1000/alpha}}\n'
                b'@article{other2025,title={Other Paper},year=2025,doi={10.1000/other}}\n'
            )
            self.assertEqual(self._upload(client, folder_id, 'refs/tarde.bib', bib).status_code, 201)

            works = client.get('/v1/works').json()
            self.assertEqual(works['total'], 2)
            self.assertEqual(client.get('/v1/works', params={'q': 'alpha'}).json()['total'], 1)

            # Associação posterior atualiza busca híbrida e refinada sem reiniciar
            linked = client.post(f'/v1/items/{item_id}/works', json={'citation_key': 'alpha2025'})
            self.assertEqual(linked.status_code, 200, linked.text)
            self.assertEqual(linked.json()['citation_keys'], ['alpha2025'])
            self.assertEqual(linked.json()['title'], 'Alpha Paper')

            # Segunda obra no mesmo PDF retorna 409
            dup = client.post(f'/v1/items/{item_id}/works', json={'citation_key': 'other2025'})
            self.assertEqual(dup.status_code, 409)

            for mode in ('hybrid', 'refined'):
                res = client.post('/v1/search', json={
                    'query': 'alpha balancing',
                    'mode': mode,
                    'doi': '10.1000/alpha',
                }).json()
                self.assertEqual(len(res['results']), 1)
                self.assertEqual(res['results'][0]['citation_key'], 'alpha2025')
                self.assertEqual(res['results'][0]['doi'], '10.1000/alpha')

            # Desassociar e associar nova referência funciona
            unlinked = client.delete(f'/v1/items/{item_id}/works/alpha2025')
            self.assertEqual(unlinked.status_code, 200)
            self.assertEqual(unlinked.json()['citation_keys'], [])

            relinked = client.post(f'/v1/items/{item_id}/works', json={'citation_key': 'other2025'})
            self.assertEqual(relinked.status_code, 200)
            self.assertEqual(relinked.json()['citation_keys'], ['other2025'])
            res2 = client.post('/v1/search', json={
                'query': 'alpha balancing',
                'mode': 'hybrid',
                'citation_key': 'other2025',
            }).json()
            self.assertEqual(len(res2['results']), 1)

    def test_error_recording_and_reindex_retry(self):
        should_fail = {'flag': True}

        def flaky_extractor(_src, _cache, _models):
            if should_fail['flag']:
                raise RuntimeError('Falha temporaria no OCR')
            return [(1, 'OCR', 'Alpha recovered content describing resilient vehicular scheduling.')]

        app = create_app(
            data_dir=self.data_dir,
            encoder=DummyEncoder(),
            reranker=DummyReranker(),
            page_extractor=flaky_extractor,
            auto_worker=True,
        )
        with TestClient(app) as client:
            folder_id = self._register(client)
            r_pdf = self._upload(client, folder_id, 'artigos/falho.pdf', b'%PDF-1.4 flaky doc')
            self.assertEqual(r_pdf.status_code, 201)
            self.assertEqual(r_pdf.json()['extraction_status'], 'pending')
            item_id = r_pdf.json()['item_id']

            self.assertTrue(app.state.service.wait_for_indexing(timeout=10.0))

            health = client.get('/health').json()
            self.assertEqual(health['failed_extractions'], 1)
            versions = client.get(f'/v1/items/{item_id}/versions').json()
            self.assertEqual(versions['versions'][0]['extraction_status'], 'error')
            self.assertIn('Falha temporaria', versions['versions'][0]['error'])

            # Recupera o extrator e solicita nova tentativa
            should_fail['flag'] = False
            retry = client.post(f'/v1/items/{item_id}/reindex')
            self.assertEqual(retry.status_code, 202, retry.text)
            self.assertTrue(retry.json()['queued'])
            self.assertTrue(app.state.service.wait_for_indexing(timeout=10.0))

            health2 = client.get('/health').json()
            self.assertEqual(health2['failed_extractions'], 0)
            self.assertEqual(health2['pending_extractions'], 0)

            search = client.post('/v1/search', json={'query': 'alpha recovered', 'mode': 'hybrid'}).json()
            self.assertEqual(len(search['results']), 1)
            self.assertTrue(search['results'][0]['ocr'])

    def test_stale_revision_never_overwrites_current(self):
        v1_entered = threading.Event()
        v1_release = threading.Event()
        v1_bytes = b'%PDF-1.4 alpha revision one'
        v2_bytes = b'%PDF-1.4 beta revision two'

        def blocking_extractor(src, _cache, _models):
            raw = Path(src).read_bytes()
            if raw == v1_bytes:
                v1_entered.set()
                v1_release.wait(timeout=10.0)
                return [(1, 'texto', 'Alpha outdated text from version one describing an earlier vehicular cloud experiment.')]
            return [(1, 'texto', 'Beta current text from version two describing the updated vehicular cloud experiment.')]

        app = create_app(
            data_dir=self.data_dir,
            encoder=DummyEncoder(),
            reranker=DummyReranker(),
            page_extractor=blocking_extractor,
            auto_worker=False,
        )
        with TestClient(app) as client:
            folder_id = self._register(client)
            r1 = self._upload(client, folder_id, 'artigos/doc.pdf', v1_bytes, base_version=0)
            self.assertEqual(r1.status_code, 201)
            item_id = r1.json()['item_id']

            lib = Library(self.data_dir)
            try:
                rev1_id = lib.db.execute(
                    'SELECT id FROM revision WHERE item_id=? AND number=1', (item_id,)
                ).fetchone()[0]
            finally:
                lib.db.close()

            # Dispara processamento de v1 em thread separada e pausa no extrator
            outcome = {}

            def run_v1():
                outcome['v1'] = index_pdf_revision(
                    data_dir=self.data_dir,
                    revision_id=rev1_id,
                    get_encoder=lambda: DummyEncoder(),
                    page_extractor=blocking_extractor,
                )

            t = threading.Thread(target=run_v1)
            t.start()
            self.assertTrue(v1_entered.wait(timeout=5.0))

            # Enquanto v1 processa, v2 é enviada e indexada
            r2 = self._upload(client, folder_id, 'artigos/doc.pdf', v2_bytes, base_version=1)
            self.assertEqual(r2.status_code, 201)
            self.assertEqual(r2.json()['revision'], 2)

            lib = Library(self.data_dir)
            try:
                rev2_id = lib.db.execute(
                    'SELECT id FROM revision WHERE item_id=? AND number=2', (item_id,)
                ).fetchone()[0]
            finally:
                lib.db.close()

            res_v2 = index_pdf_revision(
                data_dir=self.data_dir,
                revision_id=rev2_id,
                get_encoder=lambda: DummyEncoder(),
                page_extractor=blocking_extractor,
            )
            self.assertEqual(res_v2, 'ready')

            # Libera v1 — ela deve ser descartada como superseded
            v1_release.set()
            t.join(timeout=5.0)
            self.assertEqual(outcome.get('v1'), 'superseded')

            # Busca (hybrid e refined) só serve v2
            for mode in ('hybrid', 'refined'):
                hits_alpha = client.post('/v1/search', json={'query': 'alpha outdated', 'mode': mode}).json()
                for h in hits_alpha['results']:
                    self.assertEqual(h['revision'], 2)
                    self.assertNotIn('outdated', h['text'].casefold())

                hits_beta = client.post('/v1/search', json={'query': 'beta current', 'mode': mode}).json()
                self.assertEqual(len(hits_beta['results']), 1)
                self.assertEqual(hits_beta['results'][0]['revision'], 2)

            # Conteúdo histórico de v1 permanece preservado
            self.assertEqual(client.get(f'/v1/items/{item_id}/versions/1/content').content, v1_bytes)
            self.assertEqual(client.get(f'/v1/items/{item_id}/versions/2/content').content, v2_bytes)

    def test_network_failures_lost_ack_conflict_and_restore(self):
        watch_dir = self.root / 'watch'
        state_file = self.root / 'state.json'
        (watch_dir / 'notas').mkdir(parents=True)
        note = watch_dir / 'notas' / 'campo.md'
        v1 = '# Campo v1\nPrimeira nota sobre balanceamento.\n'.encode('utf-8')
        note.write_bytes(v1)

        app = create_app(data_dir=self.data_dir, encoder=DummyEncoder(), auto_worker=False)
        with TestClient(app) as client:
            # 1) Falha antes do commit: cliente não alcança o servidor
            class FailingBeforeClient:
                def post(self, *args, **kwargs):
                    raise httpx.ConnectError('Sem rede')

            sync_offline = FolderSyncClient(
                folder=watch_dir, api_url='http://testserver',
                state_file=state_file, client=FailingBeforeClient(),
            )
            res_off = sync_offline.scan(require_stability=False)
            self.assertEqual(res_off['notas/campo.md']['status'], 'erro')
            self.assertEqual(client.get('/v1/items').json()['total'], 0)

            # 2) Falha após o commit (ACK perdido): servidor grava v1 mas resposta cai
            class LostAckClient:
                def __init__(self, inner):
                    self.inner = inner
                    self.dropped = False

                def post(self, url, *args, **kwargs):
                    resp = self.inner.post(url, *args, **kwargs)
                    if url == '/v1/imports' and not self.dropped:
                        self.dropped = True
                        raise httpx.ReadTimeout('ACK perdido')
                    return resp

            sync_lost = FolderSyncClient(
                folder=watch_dir, api_url='http://testserver',
                state_file=state_file, client=LostAckClient(client),
            )
            res_lost = sync_lost.scan(require_stability=False)
            self.assertEqual(res_lost['notas/campo.md']['status'], 'erro')
            self.assertEqual(client.get('/v1/items').json()['total'], 1)

            # Reinicia o cliente e reenvia os mesmos bytes com base_version=0 -> confirma v1 sem duplicar
            sync_restart = FolderSyncClient(
                folder=watch_dir, api_url='http://testserver',
                state_file=state_file, client=client,
            )
            res_retry = sync_restart.scan(require_stability=False)
            self.assertEqual(res_retry['notas/campo.md']['status'], 'ja_confirmado')
            self.assertEqual(res_retry['notas/campo.md']['revision'], 1)
            item_id = res_retry['notas/campo.md']['item_id']

            # 3) Edição com base antiga -> conflito 409 sem sobrescrever
            v2 = '# Campo v2\nSegunda nota com edicao nova.\n'.encode('utf-8')
            note.write_bytes(v2)
            res_v2 = sync_restart.scan(require_stability=False)
            self.assertEqual(res_v2['notas/campo.md']['revision'], 2)

            # Simula cliente defasado tentando enviar com base_version=1
            stale = self._upload(
                client, sync_restart.state['folder_id'], 'notas/campo.md',
                b'# Conflito\nNao deve gravar', base_version=1,
            )
            self.assertEqual(stale.status_code, 409)
            self.assertEqual(stale.json()['current_version'], 2)

            # 4) Restauração de v1 como v3 (base_version=2)
            restored_bytes = client.get(f'/v1/items/{item_id}/versions/1/content').content
            self.assertEqual(restored_bytes, v1)
            r3 = self._upload(
                client, sync_restart.state['folder_id'], 'notas/campo.md',
                restored_bytes, base_version=2,
            )
            self.assertEqual(r3.status_code, 201)
            self.assertEqual(r3.json()['revision'], 3)

            versions = client.get(f'/v1/items/{item_id}/versions').json()
            self.assertEqual([v['revision'] for v in versions['versions']], [1, 2, 3])
            notes_search = client.post('/v1/search', json={'query': 'Primeira nota', 'mode': 'notes'}).json()
            self.assertEqual(len(notes_search['results']), 1)
            self.assertEqual(notes_search['results'][0]['revision'], 3)

    def test_restart_recovers_pending_and_working_revisions(self):
        def extractor(_src, _cache, _models):
            return [(1, 'texto', f'Gamma vehicular scheduling recovered after server restart ({_src.name[:8]}).')]

        # Primeiro ciclo sem worker: deixa revisão pendente e outra simulada como 'working'
        app1 = create_app(data_dir=self.data_dir, encoder=DummyEncoder(), auto_worker=False)
        with TestClient(app1) as client1:
            folder_id = self._register(client1)
            r1 = self._upload(client1, folder_id, 'artigos/pendente.pdf', b'%PDF-1.4 pending')
            r2 = self._upload(client1, folder_id, 'artigos/travado.pdf', b'%PDF-1.4 working')
            item2_id = r2.json()['item_id']
            self.assertEqual(r1.status_code, 201)
            self.assertEqual(r2.status_code, 201)

        lib = Library(self.data_dir)
        try:
            rev2_id = lib.db.execute(
                'SELECT id FROM current_revision WHERE item_id=?', (item2_id,)
            ).fetchone()[0]
            with lib.db:
                lib.db.execute("UPDATE extraction SET status='working' WHERE revision_id=?", (rev2_id,))
        finally:
            lib.db.close()

        # Reinicia API com worker ligado: deve recuperar 'working' -> 'pending' e indexar ambas
        app2 = create_app(
            data_dir=self.data_dir,
            encoder=DummyEncoder(),
            reranker=DummyReranker(),
            page_extractor=extractor,
            auto_worker=True,
        )
        with TestClient(app2) as client2:
            self.assertTrue(app2.state.service.wait_for_indexing(timeout=10.0))
            health = client2.get('/health').json()
            self.assertEqual(health['pending_extractions'], 0)
            self.assertEqual(health['failed_extractions'], 0)
            res = client2.post('/v1/search', json={'query': 'gamma scheduling', 'mode': 'hybrid'}).json()
            self.assertEqual(len(res['results']), 2)

    def test_real_pypdfium_extraction_in_worker(self):
        pdf_bytes = build_minimal_pdf(
            'Real PDF vehicular cloud middleware reduces latency for distributed tasks across nodes.'
        )
        app = create_app(
            data_dir=self.data_dir,
            encoder=DummyEncoder(),
            reranker=DummyReranker(),
            auto_worker=True,
        )
        with TestClient(app) as client:
            folder_id = self._register(client)
            resp = self._upload(client, folder_id, 'artigos/real.pdf', pdf_bytes)
            self.assertEqual(resp.status_code, 201, resp.text)
            item_id = resp.json()['item_id']
            digest = resp.json()['sha256']

            self.assertTrue(app.state.service.wait_for_indexing(timeout=15.0))

            versions = client.get(f'/v1/items/{item_id}/versions').json()
            self.assertEqual(versions['versions'][0]['extraction_status'], 'ready')
            cache_file = self.data_dir / 'pages' / digest / '0001.json'
            self.assertTrue(cache_file.is_file())

            hits = client.post('/v1/search', json={'query': 'real vehicular latency', 'mode': 'hybrid'}).json()
            self.assertTrue(hits['index_ready'])
            self.assertEqual(len(hits['results']), 1)
            self.assertFalse(hits['results'][0]['ocr'])
            self.assertIn('middleware reduces latency', hits['results'][0]['text'])


if __name__ == '__main__':
    unittest.main()
