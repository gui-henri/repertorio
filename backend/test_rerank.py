import unittest
from reranker import reorder,POOL
from passage_eval import stats,passage_id


class Fake:
    def score(self,q,rows):
        self.rows=rows
        return [float(s) for s in rows]


class TestRerank(unittest.TestCase):
    def test_pool(self):
        rows=[('id','','',i,str(i)) for i in range(30)]
        order,logits=reorder(rows,list(range(30)),'consulta',Fake(),5)
        self.assertEqual(order,list(reversed(range(POOL))))
        self.assertNotIn(POOL,logits)

    def test_page_fallback(self):
        rows=[('id','','',max(0,i-23),str(i)) for i in range(30)]
        order,_=reorder(rows,list(range(30)),'consulta',Fake(),5)
        self.assertEqual(len({rows[j][3] for j in order}),5)

    def test_grading(self):
        def hit(rank,grade):
            return dict(item='paper',page=rank,text=str(rank),grade=grade)
        def row(gs):
            hits=[hit(i,g) for i,g in enumerate(gs)]
            return dict(semantic=hits,semantic_rank=1,hybrid=hits,cross=hits)
        result=stats([row([1,2,0,0,0]),row([0]*5)],'semantic')
        self.assertEqual(result['top1'],0)
        self.assertEqual(result['top5'],1)
        self.assertEqual(result['mrr'],.25)
        self.assertEqual(result['precision'],.1)
        self.assertEqual(result['ndcg_n'],1)
        self.assertAlmostEqual(result['ndcg'],(1+3/1.5849625)/(3+1/1.5849625))

    def test_same_page_distinct_passages(self):
        a=dict(item='a',page=1,text='A')
        self.assertNotEqual(passage_id(a),passage_id(dict(a,text='B')))
        self.assertEqual(passage_id(a),passage_id(dict(a,score=12)))
