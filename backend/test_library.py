import sqlite3
import tempfile
import unittest
from library import Library, checksum


class Tests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.lib = Library(temp.name)
        self.db = self.lib.db
        self.addCleanup(self.db.close)
        self.f = self.lib.register('pc','estudos')

    def send(self, text=b'primeiro', base=0, name='notas/a.md'):
        return self.lib.ingest(self.f, name, text, checksum(text), base)

    def test_retry_and_conflict(self):
        item, n = self.send()
        self.assertEqual(self.send(), (item,1))
        self.assertEqual(self.send(b'segundo',n),(item,2))
        with self.assertRaisesRegex(ValueError,'Conflito'):
            self.send(b'antigo',1)
        self.assertEqual(self.lib.search('primeiro'),[])
        self.assertEqual(self.lib.search('segundo'),[(item,2,'segundo')])
        self.assertEqual(self.lib.read_version(item,1),b'primeiro')

    def test_reopen_and_restore(self):
        item,_ = self.send()
        self.send(b'novo',1)
        self.db.close()
        other = Library(self.lib.root)
        self.addCleanup(other.db.close)
        data = other.read_version(item,1)
        self.assertEqual(other.ingest(self.f,'notas/a.md',data,checksum(data),2),(item,3))
        self.assertEqual(len(list(other.objects.iterdir())),2)
        self.assertEqual(other.db.execute('PRAGMA integrity_check').fetchone()[0],'ok')
        self.assertEqual(other.db.execute('PRAGMA foreign_key_check').fetchall(),[])

    def test_reject(self):
        for name in ['../a.md','C:/a.md','/a.md','a.exe','a.pdf','a//b.md']:
            with self.assertRaises(ValueError):
                self.send(name=name)
        with self.assertRaises(ValueError):
            self.lib.ingest(self.f,'a.md',b'x','invalido',0)
        self.db.execute('UPDATE folder SET enabled=0')
        self.db.commit()
        with self.assertRaises(PermissionError):
            self.send()

    def test_pdf_bib(self):
        self.send(b'%PDF-1.4 mock',name='a.pdf')
        self.send(b'@misc{a,title={A}}',name='r.bib')
        self.assertEqual(self.db.execute("SELECT count(*) FROM extraction WHERE status='pending'").fetchone()[0],2)

    def test_corruption(self):
        item,_ = self.send()
        next(self.lib.objects.iterdir()).write_bytes(b'x')
        with self.assertRaises(OSError):
            self.lib.read_version(item,1)
        with self.assertRaises(OSError):
            self.send()

    def test_metadata(self):
        item,_ = self.send()
        self.db.execute("INSERT INTO work(id,citation_key,entry_type,title,bibtex) VALUES('1','ref','misc','A','@misc{ref}')")
        self.db.execute("INSERT INTO item_work VALUES(?,'1','related','p. 3')",(item,))
        self.db.execute("INSERT INTO embedding_model VALUES('m','teste','1',2)")
        self.db.execute("INSERT INTO embedding VALUES(1,'m',2,zeroblob(8))")
        for sql in ["UPDATE revision SET number=5","DELETE FROM revision",
                    "INSERT INTO item_tag VALUES('ausente',1)",
                    "UPDATE embedding SET dimensions=3,vector=zeroblob(12)",
                    "UPDATE embedding SET vector=zeroblob(2)"]:
            with self.assertRaises(sqlite3.IntegrityError):
                self.db.execute(sql)

    def test_migration_v1_to_v2_preserves_data(self):
        from pathlib import Path
        with tempfile.TemporaryDirectory() as old_tmp:
            old_root = Path(old_tmp)
            (old_root / 'objects').mkdir()
            sql_v1 = Path(__file__).with_name('001.sql').read_text('utf-8')
            conn = sqlite3.connect(old_root / 'library.db')
            try:
                conn.executescript(sql_v1)
                data = b'# Nota antiga\nConteudo preservado na migracao.'
                digest = checksum(data)
                (old_root / 'objects' / digest).write_bytes(data)
                with conn:
                    conn.execute("INSERT INTO device(id,name) VALUES('d1','pc')")
                    conn.execute("INSERT INTO folder(id,device_id,label) VALUES('f1','d1','estudos')")
                    conn.execute("INSERT INTO item(id,kind,title) VALUES('i1','note','Nota antiga')")
                    conn.execute("INSERT INTO sync_file(item_id,folder_id,relative_path,path_key) VALUES('i1','f1','notas/a.md','notas/a.md')")
                    conn.execute("INSERT INTO object_store VALUES(?,?)", (digest, len(data)))
                    rev = conn.execute("INSERT INTO revision(item_id,number,digest) VALUES('i1',1,?)", (digest,)).lastrowid
                    conn.execute("INSERT INTO extraction(revision_id,status,text_content) VALUES(?,'ready',?)", (rev, data.decode('utf-8')))
                    conn.execute("INSERT INTO chunk(revision_id,position,content) VALUES(?,0,?)", (rev, data.decode('utf-8')))
                    conn.execute("INSERT INTO work(id,citation_key,entry_type,title,bibtex) VALUES('w1','ref1','misc','Obra','@misc{ref1}')")
                    conn.execute("INSERT INTO item_work VALUES('i1','w1','related','')")
                    conn.execute("INSERT INTO tag(id,name) VALUES(1,'migracao')")
                    conn.execute("INSERT INTO item_tag VALUES('i1',1)")
                self.assertEqual(conn.execute('PRAGMA user_version').fetchone()[0], 1)
            finally:
                conn.close()

            migrated = Library(old_root)
            try:
                self.assertEqual(migrated.db.execute('PRAGMA user_version').fetchone()[0], 3)
                self.assertEqual(migrated.db.execute('PRAGMA integrity_check').fetchone()[0], 'ok')
                self.assertEqual(migrated.db.execute('PRAGMA foreign_key_check').fetchall(), [])
                self.assertEqual(migrated.read_version('i1', 1), data)
                self.assertEqual(migrated.db.execute('SELECT active FROM sync_file WHERE item_id=?', ('i1',)).fetchone()[0], 1)
                self.assertEqual(migrated.db.execute('SELECT archived_at FROM item WHERE id=?', ('i1',)).fetchone()[0], None)
                self.assertEqual(migrated.db.execute('SELECT citation_key FROM item_work JOIN work ON work.id=work_id WHERE item_id=?', ('i1',)).fetchone()[0], 'ref1')
                self.assertEqual(migrated.db.execute('SELECT name FROM item_tag JOIN tag ON tag.id=tag_id WHERE item_id=?', ('i1',)).fetchone()[0], 'migracao')
                self.assertEqual(len(migrated.search('preservado')), 1)
                self.assertIsNotNone(migrated.db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='citation_occurrence'"
                ).fetchone())
            finally:
                migrated.db.close()

    def test_migration_v2_to_v3_and_backup_preserve_citations(self):
        from pathlib import Path
        from backup import create_backup, restore_and_verify
        with tempfile.TemporaryDirectory() as v2_tmp, tempfile.TemporaryDirectory() as bkp_tmp:
            v2_root = Path(v2_tmp)
            (v2_root / 'objects').mkdir()
            sql_v1 = Path(__file__).with_name('001.sql').read_text('utf-8')
            sql_v2 = Path(__file__).with_name('002.sql').read_text('utf-8')
            conn = sqlite3.connect(v2_root / 'library.db')
            try:
                conn.executescript(sql_v1)
                conn.executescript(sql_v2)
                data = b'%PDF-1.4 synthetic v2'
                digest = checksum(data)
                (v2_root / 'objects' / digest).write_bytes(data)
                with conn:
                    conn.execute("INSERT INTO device(id,name) VALUES('d1','pc')")
                    conn.execute("INSERT INTO folder(id,device_id,label) VALUES('f1','d1','estudos')")
                    conn.execute("INSERT INTO item(id,kind,title) VALUES('doc1','document','Artigo V2')")
                    conn.execute("INSERT INTO sync_file(item_id,folder_id,relative_path,path_key,active) VALUES('doc1','f1','artigos/v2.pdf','artigos/v2.pdf',1)")
                    conn.execute("INSERT INTO object_store VALUES(?,?)", (digest, len(data)))
                    rev = conn.execute("INSERT INTO revision(item_id,number,digest) VALUES('doc1',1,?)", (digest,)).lastrowid
                    conn.execute("INSERT INTO extraction(revision_id,status,text_content) VALUES(?,'ready','texto pdf')", (rev,))
                    conn.execute("INSERT INTO work(id,citation_key,entry_type,title,bibtex) VALUES('w1','souza2025','article','Artigo V2','@article{souza2025}')")
                    conn.execute("INSERT INTO item_work VALUES('doc1','w1','identifies','')")
                    conn.execute("INSERT INTO tag(id,name) VALUES(1,'pesquisa')")
                    conn.execute("INSERT INTO item_tag VALUES('doc1',1)")
                self.assertEqual(conn.execute('PRAGMA user_version').fetchone()[0], 2)
            finally:
                conn.close()

            migrated = Library(v2_root)
            try:
                self.assertEqual(migrated.db.execute('PRAGMA user_version').fetchone()[0], 3)
                self.assertEqual(migrated.db.execute('PRAGMA integrity_check').fetchone()[0], 'ok')
                self.assertEqual(migrated.db.execute('PRAGMA foreign_key_check').fetchall(), [])
                self.assertEqual(migrated.read_version('doc1', 1), data)
                with migrated.db:
                    migrated.db.execute(
                        """INSERT INTO citation_occurrence(
                            id, doc_key, doc_path, citation_key, work_id,
                            source_item_id, source_revision_id, source_revision,
                            source_kind, source_title, source_relative_path,
                            page, excerpt, context, ocr, extraction_mode,
                            anchor_prefix, anchor_suffix, anchor_sentence,
                            anchor_offset, anchor_occurrence
                        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (
                            'occ-1', '/tmp/tese.typ', '/tmp/tese.typ', 'souza2025', 'w1',
                            'doc1', rev, 1, 'document', 'Artigo V2', 'artigos/v2.pdf',
                            3, 'Trecho citado da pagina tres.', '{"section":"2.1 Metodo"}',
                            1, 'OCR', 'Conforme demonstrado em', 'e confirmado nos testes.',
                            'Conforme demonstrado em e confirmado nos testes.', 24, 0,
                        ),
                    )
                row = migrated.db.execute(
                    'SELECT citation_key, page, ocr, excerpt FROM citation_occurrence WHERE id=?',
                    ('occ-1',),
                ).fetchone()
                self.assertEqual(row, ('souza2025', 3, 1, 'Trecho citado da pagina tres.'))
            finally:
                migrated.db.close()

            bkp_zip = Path(bkp_tmp) / 'backup.zip'
            restore_dir = Path(bkp_tmp) / 'restored'
            create_backup(v2_root, bkp_zip)
            summary = restore_and_verify(bkp_zip, restore_dir)
            self.assertEqual(summary['objects_verified'], 1)
            restored = Library(restore_dir)
            try:
                self.assertEqual(restored.db.execute('PRAGMA user_version').fetchone()[0], 3)
                restored_row = restored.db.execute(
                    'SELECT doc_path, source_revision, page, ocr, excerpt FROM citation_occurrence WHERE id=?',
                    ('occ-1',),
                ).fetchone()
                self.assertEqual(
                    restored_row,
                    ('/tmp/tese.typ', 1, 3, 1, 'Trecho citado da pagina tres.'),
                )
            finally:
                restored.db.close()

    def test_move_archive_and_restore_library(self):
        item_a, rev_a = self.send(b'conteudo unico', name='notas/orig.md')
        self.db.execute("INSERT INTO work(id,citation_key,entry_type,title,bibtex) VALUES('w1','ref1','misc','Obra','@misc{ref1}')")
        self.db.execute("INSERT INTO item_work VALUES(?,'w1','related','')", (item_a,))
        self.db.execute("INSERT INTO tag(id,name) VALUES(1,'estudo')")
        self.db.execute("INSERT INTO item_tag VALUES(?,1)", (item_a,))
        self.db.commit()

        # Mover mantém identidade, revisão, vínculos e busca
        moved = self.lib.move_item(item_a, 'notas/sub/novo.md', folder_id=self.f)
        self.assertEqual(moved['item_id'], item_a)
        self.assertEqual(moved['relative_path'], 'notas/sub/novo.md')
        self.assertEqual(self.lib.search('conteudo unico'), [(item_a, rev_a, 'conteudo unico')])
        self.assertEqual(self.db.execute('SELECT work_id FROM item_work WHERE item_id=?', (item_a,)).fetchall(), [('w1',)])
        self.assertEqual(self.db.execute('SELECT tag_id FROM item_tag WHERE item_id=?', (item_a,)).fetchall(), [(1,)])

        # Arquivar oculta da busca e desativa sync_file, mas preserva histórico
        self.assertTrue(self.lib.archive_item(item_a, folder_id=self.f))
        self.assertEqual(self.db.execute('SELECT active FROM sync_file WHERE item_id=?', (item_a,)).fetchone()[0], 0)
        self.assertEqual(self.lib.search('conteudo unico'), [])
        self.assertEqual(len(self.lib.search('conteudo unico', include_archived=True)), 1)
        self.assertEqual(self.lib.read_version(item_a, 1), b'conteudo unico')

        # Novo item ativo pode ocupar o mesmo caminho após arquivamento
        item_b, _ = self.send(b'novo conteudo no mesmo caminho', name='notas/sub/novo.md')
        self.assertNotEqual(item_b, item_a)

        # Restaurar item_a no mesmo caminho ocupado por item_b falha
        with self.assertRaises(sqlite3.IntegrityError):
            self.lib.restore_item(item_a, folder_id=self.f)

        # Restaurar em caminho livre reativa item_a na busca e nos vínculos
        self.assertTrue(self.lib.restore_item(item_a, relative_path='notas/restaurada.md', folder_id=self.f))
        self.assertEqual(self.db.execute('SELECT active FROM sync_file WHERE item_id=?', (item_a,)).fetchone()[0], 1)
        self.assertEqual(self.lib.search('conteudo unico'), [(item_a, rev_a, 'conteudo unico')])

        # Arquivar e reenviar mesmos bytes no mesmo caminho restaura automaticamente sem criar v2
        self.assertTrue(self.lib.archive_item(item_a, folder_id=self.f))
        self.assertEqual(self.send(b'conteudo unico', base=0, name='notas/restaurada.md'), (item_a, 1))
        self.assertEqual(self.lib.search('conteudo unico'), [(item_a, 1, 'conteudo unico')])


if __name__ == '__main__':
    unittest.main()
