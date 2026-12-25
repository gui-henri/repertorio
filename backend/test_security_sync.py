"""Testes de segurança, sincronizador contínuo, isolamento de PDF, backup e aceite da Fase 4."""
from pathlib import Path
import tempfile
import unittest
import zipfile

from config import ROOT, bootstrap_paths

bootstrap_paths()

import httpx
from fastapi.testclient import TestClient

from api import create_app
from auth import AuthStore
from backup import create_backup, restore_and_verify
from library import checksum
from semantic import DIM, np
from server import validate_server_config
from sync_client import SyncAgent, validate_watch_dir
from test_reliability import build_minimal_pdf


class FakeEncoder:
    def encode(self, texts, prefix):
        out = np.zeros((len(texts), DIM), dtype='<f4')
        for idx, text in enumerate(texts):
            low = text.casefold()
            if 'latencia' in low or 'latency' in low or 'balanceamento' in low or 'balancing' in low:
                out[idx, 0] = 1.0
            else:
                out[idx, 1] = 1.0
        return out


class FakeReranker:
    def score(self, query, texts):
        return [1.2 for _ in texts]


class SecurityAndSyncTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.data_dir = self.root / 'data'

    def test_auth_device_isolation_and_revocation(self):
        auth = AuthStore(self.data_dir)
        tok_a = auth.issue_token('notebook-a')
        tok_b = auth.issue_token('notebook-b')

        app = create_app(data_dir=self.data_dir, encoder=FakeEncoder(), auto_worker=False, require_auth=True)
        with TestClient(app) as client:
            # /health mínimo sem token; completo com token
            self.assertEqual(client.get('/health').json(), {'status': 'ok'})
            h_auth = client.get('/health', headers={'Authorization': f"Bearer {tok_a['token']}"}).json()
            self.assertIn('items', h_auth)

            # /v1/* sem token -> 401
            self.assertEqual(client.get('/v1/items').status_code, 401)
            self.assertEqual(client.get('/v1/items', headers={'Authorization': 'Bearer invalido'}).status_code, 401)

            hdr_a = {'Authorization': f"Bearer {tok_a['token']}"}
            hdr_b = {'Authorization': f"Bearer {tok_b['token']}"}

            # Dispositivo A não pode criar pasta em nome de B
            bad_dev = client.post(
                '/v1/folders',
                json={'device_name': 'notebook-b', 'label': 'invasao', 'device_id': tok_b['device_id']},
                headers=hdr_a,
            )
            self.assertEqual(bad_dev.status_code, 403)

            # Dispositivo A cria sua pasta e envia uma nota
            r_folder = client.post(
                '/v1/folders',
                json={'device_name': 'notebook-a', 'label': 'mestrado'},
                headers=hdr_a,
            )
            self.assertEqual(r_folder.status_code, 201, r_folder.text)
            folder_a = r_folder.json()['folder_id']

            note = b'# Nota privada\nConteudo protegido.\n'
            imp_a = client.post(
                '/v1/imports',
                data={'folder_id': folder_a, 'relative_path': 'notas/a.md',
                      'sha256': checksum(note), 'base_version': '0'},
                files={'file': ('a.md', note, 'text/markdown')},
                headers=hdr_a,
            )
            self.assertEqual(imp_a.status_code, 201, imp_a.text)

            # Dispositivo B conhece folder_id e sha256 mas recebe 403
            imp_b = client.post(
                '/v1/imports',
                data={'folder_id': folder_a, 'relative_path': 'notas/evil.md',
                      'sha256': checksum(note), 'base_version': '0'},
                files={'file': ('evil.md', note, 'text/markdown')},
                headers=hdr_b,
            )
            self.assertEqual(imp_b.status_code, 403)

            # Revogação imediata
            self.assertTrue(auth.revoke_token(tok_a['token_id']))
            self.assertEqual(client.get('/v1/items', headers=hdr_a).status_code, 401)
            self.assertEqual(client.get('/v1/items', headers=hdr_b).status_code, 200)

    def test_reconcile_and_lifecycle_auth_isolation(self):
        auth = AuthStore(self.data_dir)
        tok_a = auth.issue_token('dev-a')
        tok_b = auth.issue_token('dev-b')
        hdr_a = {'Authorization': f"Bearer {tok_a['token']}"}
        hdr_b = {'Authorization': f"Bearer {tok_b['token']}"}

        app = create_app(data_dir=self.data_dir, encoder=FakeEncoder(), auto_worker=False, require_auth=True)
        with TestClient(app) as client:
            folder_a = client.post(
                '/v1/folders', json={'device_name': 'dev-a', 'label': 'pasta-a'}, headers=hdr_a
            ).json()['folder_id']
            note = b'# Nota privada\nTexto protegido.\n'
            imp = client.post(
                '/v1/imports',
                data={'folder_id': folder_a, 'relative_path': 'notas/priv.md',
                      'sha256': checksum(note), 'base_version': '0'},
                files={'file': ('priv.md', note, 'text/markdown')},
                headers=hdr_a,
            )
            self.assertEqual(imp.status_code, 201)
            item_id = imp.json()['item_id']

            # Sem token -> 401
            self.assertEqual(client.post(f'/v1/items/{item_id}/move', json={'relative_path': 'notas/x.md'}).status_code, 401)
            self.assertEqual(client.post(f'/v1/items/{item_id}/archive').status_code, 401)
            self.assertEqual(client.post(f'/v1/items/{item_id}/restore').status_code, 401)
            self.assertEqual(client.post(f'/v1/folders/{folder_a}/reconcile', json={'files': []}).status_code, 401)

            # Dispositivo B -> 403
            self.assertEqual(
                client.post(f'/v1/items/{item_id}/move', json={'relative_path': 'notas/x.md'}, headers=hdr_b).status_code,
                403,
            )
            self.assertEqual(client.post(f'/v1/items/{item_id}/archive', headers=hdr_b).status_code, 403)
            self.assertEqual(client.post(f'/v1/items/{item_id}/restore', headers=hdr_b).status_code, 403)
            self.assertEqual(
                client.post(f'/v1/folders/{folder_a}/reconcile', json={'files': []}, headers=hdr_b).status_code,
                403,
            )

            # Dispositivo A -> 200
            self.assertEqual(
                client.post(f'/v1/items/{item_id}/move', json={'relative_path': 'notas/movida.md'}, headers=hdr_a).status_code,
                200,
            )
            self.assertEqual(client.post(f'/v1/items/{item_id}/archive', headers=hdr_a).status_code, 200)
            self.assertEqual(client.post(f'/v1/items/{item_id}/restore', headers=hdr_a).status_code, 200)
            self.assertEqual(
                client.post(
                    f'/v1/folders/{folder_a}/reconcile',
                    json={'files': [{'relative_path': 'notas/movida.md', 'sha256': checksum(note)}]},
                    headers=hdr_a,
                ).status_code,
                200,
            )

    def test_rate_limit_and_server_tls_guard(self):
        app = create_app(
            data_dir=self.data_dir, encoder=FakeEncoder(), auto_worker=False,
            rate_limit_per_minute=3,
        )
        with TestClient(app) as client:
            for _ in range(3):
                self.assertEqual(client.get('/v1/items').status_code, 200)
            blocked = client.get('/v1/items')
            self.assertEqual(blocked.status_code, 429)
            self.assertIn('retry-after', blocked.headers)

        # Trava de segurança impede expor fora do loopback sem auth e TLS
        with self.assertRaises(ValueError):
            validate_server_config('0.0.0.0', require_auth=False, behind_https_proxy=True)
        with self.assertRaises(ValueError):
            validate_server_config('0.0.0.0', require_auth=True, behind_https_proxy=False)
        validate_server_config('0.0.0.0', require_auth=True, behind_https_proxy=True)
        validate_server_config('127.0.0.1', require_auth=False, behind_https_proxy=False)

    def test_web_ui_and_separate_web_upload_folder(self):
        app = create_app(data_dir=self.data_dir, encoder=FakeEncoder(), auto_worker=False)
        with TestClient(app) as client:
            ui = client.get('/')
            self.assertEqual(ui.status_code, 200)
            self.assertIn('text/html', ui.headers['content-type'])
            self.assertIn('Buscar evidências', ui.text)
            self.assertIn('web-upload', ui.text)

            f_web = client.post('/v1/folders', json={'device_name': 'interface-web', 'label': 'web-upload'})
            self.assertEqual(f_web.status_code, 201)
            f_pc = client.post('/v1/folders', json={'device_name': 'pc', 'label': 'estudos'})
            self.assertEqual(f_pc.status_code, 201)

            data = b'# Nota via web\nConteudo de teste.\n'
            r = client.post(
                '/v1/imports',
                data={'folder_id': f_web.json()['folder_id'], 'relative_path': 'notas/web.md',
                      'sha256': checksum(data), 'base_version': '0'},
                files={'file': ('web.md', data, 'text/markdown')},
            )
            self.assertEqual(r.status_code, 201)
            self.assertEqual(client.get('/v1/items', params={'folder_id': f_pc.json()['folder_id']}).json()['total'], 0)
            self.assertEqual(client.get('/v1/items', params={'folder_id': f_web.json()['folder_id']}).json()['total'], 1)

    def test_sync_agent_scope_backoff_reconcile_rename_and_delete(self):
        # Recusa monitorar raiz do projeto ou repertorio/
        with self.assertRaises(ValueError):
            validate_watch_dir(ROOT)
        with self.assertRaises(ValueError):
            validate_watch_dir(ROOT.parent)

        watch_dir = self.root / 'autorizada'
        (watch_dir / 'notas').mkdir(parents=True)
        # Recusa state_file dentro da pasta vigiada
        with self.assertRaises(ValueError):
            SyncAgent(watch_dir, 'http://testserver', state_file=watch_dir / 'estado.json')

        state_file = self.root / 'sync_state.json'
        note = watch_dir / 'notas' / 'ideia.md'
        note.write_bytes(b'# Ideia\nPrimeira versao estavel.\n')
        (watch_dir / '.oculta.md').write_bytes(b'ignorar')
        (watch_dir / 'rascunho.tmp').write_bytes(b'ignorar')
        (watch_dir / '~temp.md').write_bytes(b'ignorar')

        now = [100.0]

        class FlakyClient:
            def __init__(self, inner):
                self.inner = inner
                self.fail_posts = 3

            def post(self, url, *args, **kwargs):
                if url == '/v1/imports' and self.fail_posts > 0:
                    self.fail_posts -= 1
                    raise httpx.ConnectError('Rede indisponivel')
                return self.inner.post(url, *args, **kwargs)

            def get(self, url, *args, **kwargs):
                return self.inner.get(url, *args, **kwargs)

        app = create_app(data_dir=self.data_dir, encoder=FakeEncoder(), auto_worker=False)
        with TestClient(app) as client:
            flaky = FlakyClient(client)
            agent = SyncAgent(
                folder=watch_dir,
                api_url='http://testserver',
                state_file=state_file,
                client=flaky,
                base_backoff=2.0,
                max_backoff=60.0,
                clock=lambda: now[0],
            )
            r1 = agent.run_once(require_stability=True)
            self.assertEqual(r1['notas/ideia.md']['status'], 'aguardando_estabilidade')
            self.assertNotIn('.oculta.md', r1)
            self.assertNotIn('rascunho.tmp', r1)

            # 1ª falha -> delay 2s
            r2 = agent.run_once(require_stability=True)
            self.assertEqual(r2['notas/ideia.md']['status'], 'retry')
            self.assertEqual(r2['notas/ideia.md']['delay'], 2.0)

            # Antes de 2s -> aguardando backoff
            now[0] += 1.0
            r_wait = agent.run_once(require_stability=True)
            self.assertEqual(r_wait['notas/ideia.md']['status'], 'aguardando_backoff')

            # Em t=102 -> 2ª falha -> delay 4s
            now[0] += 1.0
            r3 = agent.run_once(require_stability=True)
            self.assertEqual(r3['notas/ideia.md']['delay'], 4.0)

            # Em t=106 -> 3ª falha -> delay 8s
            now[0] += 4.0
            r4 = agent.run_once(require_stability=True)
            self.assertEqual(r4['notas/ideia.md']['delay'], 8.0)

            # Simula reinício do agente com fila persistida e rede restaurada
            now[0] += 8.0
            agent2 = SyncAgent(
                folder=watch_dir,
                api_url='http://testserver',
                state_file=state_file,
                client=client,
                base_backoff=2.0,
                clock=lambda: now[0],
            )
            self.assertEqual(agent2.reconcile()['status'], 'reconciliado')
            r5 = agent2.run_once(require_stability=True)
            self.assertEqual(r5['notas/ideia.md']['status'], 'enviado')
            self.assertEqual(r5['notas/ideia.md']['revision'], 1)

            # Renomear cria nova entrada; excluir local preserva remoto
            renamed = watch_dir / 'notas' / 'ideia-renomeada.md'
            note.rename(renamed)
            agent2.run_once(require_stability=True)
            r_ren = agent2.run_once(require_stability=True)
            self.assertEqual(r_ren['notas/ideia-renomeada.md']['status'], 'enviado')
            self.assertEqual(client.get('/v1/items').json()['total'], 2)

            renamed.unlink()
            agent2.run_once(require_stability=True)
            self.assertEqual(client.get('/v1/items').json()['total'], 2)

    def test_subprocess_pdf_isolation(self):
        good_pdf = build_minimal_pdf(
            'Vehicular cloud load balancing reduces task latency across distributed parked vehicles.'
        )
        bad_pdf = b'%PDF-1.4 corrupted garbage that cannot be parsed cleanly'

        app = create_app(data_dir=self.data_dir, encoder=FakeEncoder(), auto_worker=True, pdf_timeout=30)
        with TestClient(app) as client:
            folder_id = client.post('/v1/folders', json={'device_name': 'pc', 'label': 'pdfs'}).json()['folder_id']
            r_bad = client.post(
                '/v1/imports',
                data={'folder_id': folder_id, 'relative_path': 'artigos/corrompido.pdf',
                      'sha256': checksum(bad_pdf), 'base_version': '0'},
                files={'file': ('corrompido.pdf', bad_pdf, 'application/pdf')},
            )
            self.assertEqual(r_bad.status_code, 201)
            r_good = client.post(
                '/v1/imports',
                data={'folder_id': folder_id, 'relative_path': 'artigos/valido.pdf',
                      'sha256': checksum(good_pdf), 'base_version': '0'},
                files={'file': ('valido.pdf', good_pdf, 'application/pdf')},
            )
            self.assertEqual(r_good.status_code, 201)

            self.assertTrue(app.state.service.wait_for_indexing(timeout=25.0))

            # Servidor continua saudável após erro no PDF corrompido
            health = client.get('/health').json()
            self.assertEqual(health['status'], 'ok')
            self.assertEqual(health['failed_extractions'], 1)
            self.assertEqual(health['pending_extractions'], 0)

            bad_vers = client.get(f"/v1/items/{r_bad.json()['item_id']}/versions").json()
            self.assertEqual(bad_vers['versions'][0]['extraction_status'], 'error')

            good_vers = client.get(f"/v1/items/{r_good.json()['item_id']}/versions").json()
            self.assertEqual(good_vers['versions'][0]['extraction_status'], 'ready')

    def test_backup_restore_and_tamper_detection(self):
        auth = AuthStore(self.data_dir)
        tok = auth.issue_token('notebook')
        hdr = {'Authorization': f"Bearer {tok['token']}"}

        app = create_app(data_dir=self.data_dir, encoder=FakeEncoder(), auto_worker=False, require_auth=True)
        with TestClient(app) as client:
            folder_id = client.post(
                '/v1/folders', json={'device_name': 'notebook', 'label': 'backup-test'}, headers=hdr
            ).json()['folder_id']
            note = b'# Backup\nNota importante preservada.\n'
            r = client.post(
                '/v1/imports',
                data={'folder_id': folder_id, 'relative_path': 'notas/bkp.md',
                      'sha256': checksum(note), 'base_version': '0'},
                files={'file': ('bkp.md', note, 'text/markdown')},
                headers=hdr,
            )
            item_id = r.json()['item_id']

        bkp_zip = self.root / 'backup.zip'
        meta = create_backup(self.data_dir, bkp_zip)
        self.assertGreaterEqual(meta['files'], 3)

        restored_dir = self.root / 'restored'
        report = restore_and_verify(bkp_zip, restored_dir)
        self.assertTrue(report['auth_db_restored'])
        self.assertEqual(report['objects_verified'], 1)

        # Nova API no diretório restaurado lê a nota e aceita o mesmo token
        app2 = create_app(data_dir=restored_dir, encoder=FakeEncoder(), auto_worker=False, require_auth=True)
        with TestClient(app2) as client2:
            got = client2.get(f'/v1/items/{item_id}/versions/1/content', headers=hdr)
            self.assertEqual(got.status_code, 200)
            self.assertEqual(got.content, note)

        # Adulteração de objeto dentro do zip é detectada
        tampered_zip = self.root / 'tampered.zip'
        with zipfile.ZipFile(bkp_zip, 'r') as src, zipfile.ZipFile(tampered_zip, 'w') as dst:
            for info in src.infolist():
                payload = src.read(info.filename)
                if info.filename.startswith('objects/'):
                    payload = b'adulterado'
                dst.writestr(info.filename, payload)
        with self.assertRaises(ValueError):
            restore_and_verify(tampered_zip, self.root / 'restored_bad')

    def test_phase_4_acceptance_scenario(self):
        """Aceite da Fase 4: editar, reconectar, conflito, recuperar, apagar local e buscar PDF em PT."""
        auth = AuthStore(self.data_dir)
        tok = auth.issue_token('pc-guilherme')
        hdr = {'Authorization': f"Bearer {tok['token']}"}

        watch_dir = self.root / 'pasta_aceite'
        (watch_dir / 'notas').mkdir(parents=True)
        (watch_dir / 'artigos').mkdir(parents=True)
        note = watch_dir / 'notas' / 'leitura.md'
        v1 = b'# Leitura v1\nNotas iniciais sobre balanceamento de carga.\n'
        note.write_bytes(v1)
        pdf_bytes = build_minimal_pdf(
            'Load balancing distributes vehicular cloud tasks efficiently to reduce latency.'
        )
        (watch_dir / 'artigos' / 'carga.pdf').write_bytes(pdf_bytes)

        app = create_app(
            data_dir=self.data_dir,
            encoder=FakeEncoder(),
            reranker=FakeReranker(),
            auto_worker=True,
            require_auth=True,
        )
        with TestClient(app) as client:
            agent = SyncAgent(
                folder=watch_dir,
                api_url='http://testserver',
                state_file=self.root / 'aceite_state.json',
                device_name='pc-guilherme',
                label='aceite',
                token=tok['token'],
                client=client,
            )
            # 1) Sincroniza nota e PDF (estabilidade em 2 ciclos)
            agent.run_once(require_stability=True)
            res = agent.run_once(require_stability=True)
            self.assertEqual(res['notas/leitura.md']['status'], 'enviado')
            self.assertEqual(res['artigos/carga.pdf']['status'], 'enviado')
            note_id = res['notas/leitura.md']['item_id']

            # 2) Edita nota e reconecta sem duplicar
            v2 = b'# Leitura v2\nNotas revisadas apos experimento.\n'
            note.write_bytes(v2)
            agent.run_once(require_stability=True)
            res2 = agent.run_once(require_stability=True)
            self.assertEqual(res2['notas/leitura.md']['revision'], 2)
            # Reenvio idempotente da versão atual não duplica
            dup = client.post(
                '/v1/imports',
                data={'folder_id': agent.state['folder_id'], 'relative_path': 'notas/leitura.md',
                      'sha256': checksum(v2), 'base_version': '2'},
                files={'file': ('leitura.md', v2, 'text/markdown')},
                headers=hdr,
            )
            self.assertEqual(dup.status_code, 200)
            self.assertFalse(dup.json()['created'])

            # 3) Conflito com base antiga não destrói dados
            conflict = client.post(
                '/v1/imports',
                data={'folder_id': agent.state['folder_id'], 'relative_path': 'notas/leitura.md',
                      'sha256': checksum(b'divergente'), 'base_version': '1'},
                files={'file': ('leitura.md', b'divergente', 'text/markdown')},
                headers=hdr,
            )
            self.assertEqual(conflict.status_code, 409)

            # 4) Recupera versão 1 intacta
            got_v1 = client.get(f'/v1/items/{note_id}/versions/1/content', headers=hdr)
            self.assertEqual(got_v1.status_code, 200)
            self.assertEqual(got_v1.content, v1)

            # 5) Apagar arquivo local não apaga a cópia remota
            note.unlink()
            agent.run_once(require_stability=True)
            self.assertEqual(
                client.get(f'/v1/items/{note_id}/versions/2/content', headers=hdr).content,
                v2,
            )

            # 6) Busca em português encontra trecho do PDF em inglês indexado pelo subprocesso
            self.assertTrue(app.state.service.wait_for_indexing(timeout=25.0))
            hits = client.post(
                '/v1/search',
                json={'query': 'Como o balanceamento reduz a latencia?', 'mode': 'hybrid', 'scope': 'documents'},
                headers=hdr,
            ).json()
            self.assertTrue(hits['index_ready'])
            self.assertEqual(len(hits['results']), 1)
            self.assertEqual(hits['results'][0]['kind'], 'document')
            self.assertIn('Load balancing', hits['results'][0]['text'])


if __name__ == '__main__':
    unittest.main()
