import unittest
from tempfile import TemporaryDirectory
from catalog import Catalog
from semantic import clean,fragments,Search,MODEL_ID,DIM,np,body_end


class FakeEncoder:
    def encode(self,texts,prefix):
        assert prefix=='query'
        return np.eye(1,DIM,dtype='<f4')


class TestSemantic(unittest.TestCase):
    def test_references(self):
        body='References . . . . 18 '+('Research findings. '*100)
        self.assertEqual(body_end(body+'References [1] Author'),len(body))
        self.assertEqual(body_end(body),len(body))

    def test_fragments(self):
        txt=clean('park-\ning lots. '+('street applications. '*180))
        self.assertTrue(txt.startswith('parking lots'))
        chunks=list(fragments(txt))
        self.assertGreater(len(chunks),2)
        for offset,part in chunks:
            self.assertEqual(txt[offset:offset+len(part)],part)
            self.assertLessEqual(len(part),760)

    def test_current_pdf_filter(self):
        with TemporaryDirectory() as tmp:
            c=Catalog(tmp)
            try:
                from library import checksum
                data=b'%PDF-1.4 fixture'
                item,_=c.ingest(c.folder,'a.pdf',data,checksum(data),0)
                db=c.db
                rev=db.execute('SELECT id FROM current_revision WHERE item_id=?',(item,)).fetchone()[0]
                db.execute('INSERT INTO embedding_model VALUES(?,?,?,?)',(MODEL_ID,'fixture','1',DIM))
                for i,page in enumerate([1,1,2]):
                    chunk=db.execute("INSERT INTO chunk(revision_id,position,content,page_start,page_end) VALUES(?,?,?,?,?)",(rev,i,'a',page,page)).lastrowid
                    db.execute('INSERT INTO embedding VALUES(?,?,?,?)',(chunk,MODEL_ID,DIM,np.eye(1,DIM,k=i,dtype='<f4').tobytes()))
                db.commit()
                s=Search(c,FakeEncoder())
                self.assertEqual([x['page'] for x in s.find('veículo')],[1,2])
                self.assertEqual(s.find('veículo',key='fora'),[])
                self.assertEqual(s.find(' '),[])
                new=data+b' v2'
                c.ingest(c.folder,'a.pdf',new,checksum(new),1)
                with self.assertRaises(ValueError):
                    Search(c,FakeEncoder())
            finally:
                c.db.close()
