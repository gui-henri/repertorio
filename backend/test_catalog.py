import sqlite3
import tempfile
import unittest
from pathlib import Path
from catalog import Catalog, parse


class CatalogTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path=Path(temp.name)
        self.c=Catalog(self.path/'data')
        self.addCleanup(self.c.db.close)
        self.bib=self.path/'base.bib'
        self.bib.write_text('@article{a,title={{GPU} e dados},year=2025,doi={10.1/a}}','utf-8')
        self.c.save(self.bib,'base.bib')
        self.note=self.path/'a.md'
        self.note.write_text('# Nota\ntexto <script>teste()</script>','utf-8')

    def test_edit(self):
        self.c.save(self.note,'a.md',keys=['a'])
        self.note.write_text('# Revisão\nnovo','utf-8')
        self.c.save(self.note,'a.md',1)
        self.assertEqual(self.c.rows()[0][2:],(2,'Revisão','a'))
        self.bib.write_text('@article{a,title="Título novo"}','utf-8')
        self.c.save(self.bib,'base.bib',1)
        self.c.export()
        self.assertEqual(list(parse((self.c.root/'referencias.bib').read_text('utf-8')))[0][2]['title'],'Título novo')
        self.assertEqual(self.c.rows()[0][-1],'a')

    def test_rollback(self):
        with self.assertRaises(ValueError):
            self.c.save(self.note,'a.md',keys=['semchave'])
        with self.assertRaises(ValueError):
            self.c.save(self.bib,'outra.bib')
        self.bib.write_text('@article{b,title={A}} @article{c,title={aberto','utf-8')
        with self.assertRaises(ValueError):
            self.c.save(self.bib,'base.bib',1)
        self.assertEqual(len(self.c.rows()),1)
        self.assertEqual(self.c.db.execute('SELECT citation_key FROM work').fetchall(),[('a',)])

    def test_associations(self):
        item,_=self.c.save(self.note,'a.md')
        self.c.associate(item,'a')
        self.c.associate(item,'a')
        self.assertEqual(self.c.rows()[0][-1],'a')
        self.c.associate(item,'a',True)
        self.assertEqual(self.c.rows()[0][-1],'')
        self.c.export()
        self.assertIn('&lt;script&gt;teste()', (self.c.root/'index.html').read_text('utf-8'))

    def test_doi(self):
        self.bib.write_text('@article{b,title={Test},doi={10.1/A}}','utf-8')
        with self.assertRaises(sqlite3.IntegrityError):
            self.c.save(self.bib,'b.bib')
        self.assertEqual(len(self.c.rows()),1)

