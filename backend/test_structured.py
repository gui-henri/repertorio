import unittest
from structured import choose,expanded,paragraphs,split_block,insufficient
from refined_eval import alerts


class TestStructured(unittest.TestCase):
    def test_breaks(self):
        groups,_=paragraphs("3.2. Networking\nA connected vehicle provides compu-\ntational power.\n\nMore resources are used.\n\nIV. RESULTS\nOther content.")
        self.assertEqual(len(groups),3)
        self.assertEqual(groups[0],('3.2. Networking','A connected vehicle provides computational power.'))
        self.assertNotEqual(groups[1][0],groups[2][0])

    def test_sentences(self):
        s=' '.join(['A short sentence about connected vehicles.']*40)
        self.assertEqual(' '.join(split_block(s)),s)
        self.assertTrue(all(len(b)<=850 for b in split_block(s)))

    def test_limit(self):
        rows=[('doc',None,None,p,t) for p,t in [(1,'a'),(1,'A'),(1,'b'),(1,'c'),(2,'d')]]
        self.assertEqual(list(choose(rows,range(5),4)),[0,2,4])
        self.assertEqual(expanded((1,'OCR','label','main','left','right')),'left\n\nmain\n\nright')

    def test_choose_cross_item_dedup(self):
        dup='Este paragrafo repetido serve para validar deduplicacao entre itens distintos.'
        rows=[
            ('doc1',None,None,1,dup),
            ('doc2',None,None,1,'  '+dup.upper()+'  '),
            ('doc3',None,None,1,'Outro paragrafo suficientemente longo e totalmente diferente.'),
        ]
        self.assertEqual(list(choose(rows,range(3),3)),[0,2])

    def test_warning(self):
        self.assertTrue(insufficient([-2,-.3]))
        self.assertFalse(insufficient([-2,0]))
        rows=[{'refined':[{'insufficient':flag,'grade':g}]} for flag in (True,False) for g in (1,2)]
        self.assertEqual(set(alerts(rows).values()),{1})
