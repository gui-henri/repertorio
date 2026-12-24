import unittest
from hybrid import expand,Lexical,fuse
from compare import metrics

class HybridTests(unittest.TestCase):
    def test_lexicon(self):
        self.assertIn('privacy',expand('Privacidade!'))
        self.assertIn('5g',expand('rede 5G'))
        self.assertEqual(expand('como uma?'),[])

    def test_lexical(self):
        lex=Lexical([(0,0,0,0,'parking vehicles'),(0,0,0,0,'worker MQTT')])
        self.addCleanup(lex.db.close)
        self.assertEqual(lex.rank('estacionados'),[0])
        self.assertEqual(lex.rank('"MQTT" OR * ('),[1])
        self.assertEqual(lex.rank('???'),[])

    def test_fusion(self):
        self.assertEqual(fuse([1,3,2],[])[0],[1,3,2])
        order,values,ranks=fuse([1,3,2],[3])
        self.assertEqual(order,[3,1,2])
        self.assertAlmostEqual(values[3],1/17+.55/16)
        self.assertEqual(ranks[3],1)

    def test_metrics(self):
        self.assertEqual(metrics([{'x_rank':r} for r in (1,3,5,None)],'x'),[1,2,3,.383])
