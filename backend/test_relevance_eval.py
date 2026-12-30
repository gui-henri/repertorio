import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

import passage_eval
import refined_eval
from relevance_eval import (
    DEFAULT_HUMAN_JUDGMENTS,
    DEFAULT_MODES,
    DEFAULT_SUITE,
    SyntheticEncoder,
    build_synthetic_catalog,
    export_human_review_template,
    load_human_judgments,
    load_reference_13_manifest,
    load_reference_13_report,
    load_suite,
    main,
    run_synthetic_evaluation,
    stable_passage_id,
    strip_judgments_for_sharing,
    validate_judgments_privacy,
)


class TestRelevanceEval(unittest.TestCase):
    def test_reference_13_preserved(self):
        self.assertEqual(len(passage_eval.RUBRIC), 13)
        self.assertEqual(passage_eval.MODES, ('semantic', 'hybrid', 'cross'))
        self.assertEqual(refined_eval.ALL, ('semantic', 'hybrid', 'cross', 'refined'))
        manifest = load_reference_13_manifest()
        self.assertEqual(manifest['query_count'], 13)
        self.assertEqual(manifest['base_modes'], ['semantic', 'hybrid', 'cross'])
        self.assertEqual(manifest['all_modes'], ['semantic', 'hybrid', 'cross', 'refined'])
        self.assertGreater(manifest['judged_passages_base'], 0)
        self.assertGreater(manifest['judged_passages_refined'], 0)

    def test_expanded_suite_structure(self):
        suite = load_suite(DEFAULT_SUITE)
        queries = suite['queries']
        self.assertGreaterEqual(len(queries), 16)
        categories = {q['category'] for q in queries}
        self.assertEqual(categories, {'evidencia', 'nota', 'misto', 'sem_resposta'})
        themes = {q['theme'] for q in queries if q['category'] == 'evidencia'}
        self.assertGreaterEqual(len(themes), 4)
        self.assertFalse(any(t in {'veiculos', 'midd4vc', 'scrum'} for t in themes))
        unanswerable = [q for q in queries if not q['answerable']]
        self.assertGreaterEqual(len(unanswerable), 4)
        for q in unanswerable:
            self.assertEqual(q['targets'], [])

    def test_synthetic_evaluation_metrics_and_latency(self):
        result = run_synthetic_evaluation(modes=DEFAULT_MODES, k=5, repeats=2, warmup=1)
        self.assertEqual(result['modes'], list(DEFAULT_MODES))
        self.assertEqual(result['automatic']['evaluation_type'], 'automatic')
        self.assertEqual(result['human']['evaluation_type'], 'human')
        self.assertEqual(result['human']['status'], 'nao_avaliada')
        self.assertEqual(result['human']['coverage']['graded_passages'], 0)

        for slice_name in ('Todas', 'Respondiveis', 'Evidencias', 'Notas', 'Misto', 'Sem resposta'):
            self.assertIn(slice_name, result['automatic']['summary'])
            self.assertIn(slice_name, result['latency']['summary'])

        for mode in DEFAULT_MODES:
            lat = result['latency']['summary']['Todas'][mode]
            self.assertEqual(lat['samples'], 16)
            self.assertIsNotNone(lat['mean_ms'])
            self.assertIsNotNone(lat['median_ms'])
            self.assertIsNotNone(lat['p95_ms'])
            self.assertGreaterEqual(lat['p95_ms'], lat['median_ms'])

            auto_ans = result['automatic']['summary']['Respondiveis'][mode]
            self.assertEqual(auto_ans['n_answerable'], 12)
            self.assertGreaterEqual(auto_ans['top5'], auto_ans['top1'])
            self.assertGreater(auto_ans['top5'], 0)
            self.assertGreater(auto_ans['precision'], 0)
            self.assertGreater(auto_ans['mrr'], 0)

        refined_unans = result['automatic']['summary']['Sem resposta']['refined']
        self.assertEqual(refined_unans['abstention_correct'], 4)
        self.assertEqual(refined_unans['false_confident'], 0)
        for row in result['rows']:
            if not row['answerable']:
                for mode in DEFAULT_MODES:
                    for hit in row['modes'][mode]['hits']:
                        self.assertFalse(hit['auto_passage_match'])

    def test_human_and_automatic_strict_separation(self):
        # 1) Sem julgamentos humanos, nenhuma métrica humana é inventada (inclusive com hits vazios no FTS).
        no_human = run_synthetic_evaluation(modes=('semantic', 'hybrid', 'cross', 'refined', 'fts'), human_judgments=None)
        self.assertEqual(no_human['human']['status'], 'nao_avaliada')
        self.assertIsNone(no_human['human']['summary']['Respondiveis']['refined']['top1'])
        self.assertIsNone(no_human['human']['summary']['Respondiveis']['refined']['ndcg'])
        self.assertEqual(no_human['human']['summary']['Sem resposta']['fts']['n_unanswerable_evaluated'], 0)
        self.assertIsNone(no_human['human']['summary']['Sem resposta']['fts']['unanswerable_zero_rate'])
        self.assertEqual(no_human['human']['alerts']['refined']['evaluated'], 0)
        self.assertEqual(no_human['human']['alerts']['fts']['evaluated'], 0)

        # 2) Arquivo marcado como automático deve ser rejeitado como humano.
        with TemporaryDirectory() as tmp:
            bad = Path(tmp) / 'auto.json'
            bad.write_text(json.dumps({'evaluation_type': 'automatic', 'grades': {}}), encoding='utf-8')
            with self.assertRaises(ValueError):
                load_human_judgments(bad)

        # 3) Julgamento humano completo do conjunto sintético (incluindo fts com consultas sem resultado).
        human = load_human_judgments(DEFAULT_HUMAN_JUDGMENTS)
        with_human = run_synthetic_evaluation(modes=('semantic', 'hybrid', 'cross', 'refined', 'fts'), human_judgments=human)
        self.assertEqual(with_human['human']['status'], 'completa')
        self.assertEqual(with_human['human']['coverage']['pending_passages'], 0)
        for mode in (*DEFAULT_MODES, 'fts'):
            hs = with_human['human']['summary']['Respondiveis'][mode]
            auto_s = with_human['automatic']['summary']['Respondiveis'][mode]
            self.assertEqual(hs['n_answerable_evaluated'], 12)
            self.assertEqual(hs['n_answerable_evaluated'], auto_s['n_answerable'])
            self.assertIsNotNone(hs['ndcg'])
            self.assertIsNotNone(hs['mrr'])
            unans_h = with_human['human']['summary']['Sem resposta'][mode]
            self.assertEqual(unans_h['unanswerable_zero_rate'], 1.0)
            self.assertEqual(unans_h['unanswerable_false_direct'], 0)
            self.assertEqual(with_human['human']['alerts'][mode]['evaluated'], 16)

        # 3b) Rejeita suite_id divergente entre notas humanas e conjunto.
        wrong_suite = dict(human, suite_id='outro-conjunto')
        with self.assertRaises(ValueError):
            run_synthetic_evaluation(human_judgments=wrong_suite)

        # 4) Alterar uma nota humana não altera as métricas automáticas.
        tampered = json.loads(json.dumps(human))
        first_qid = 'exp-01'
        first_pid = next(iter(tampered['grades'][first_qid].keys()))
        tampered['grades'][first_qid][first_pid] = 0 if tampered['grades'][first_qid][first_pid] != 0 else 2
        res_tampered = run_synthetic_evaluation(modes=('semantic', 'hybrid', 'cross', 'refined', 'fts'), human_judgments=tampered)
        self.assertEqual(res_tampered['automatic']['summary'], with_human['automatic']['summary'])

        # 5) Cobertura parcial reporta status='parcial' e passagens pendentes.
        partial = {'evaluation_type': 'human', 'rubric_version': '0-1-2', 'evaluator': 'parcial',
                   'grades': {first_qid: {first_pid: 2}}}
        res_partial = run_synthetic_evaluation(human_judgments=partial)
        self.assertEqual(res_partial['human']['status'], 'parcial')
        self.assertEqual(res_partial['human']['coverage']['graded_passages'], 1)
        self.assertGreater(res_partial['human']['coverage']['pending_passages'], 0)

    def test_privacy_and_stable_passage_id(self):
        human_payload = json.loads(DEFAULT_HUMAN_JUDGMENTS.read_text(encoding='utf-8'))
        self.assertTrue(validate_judgments_privacy(human_payload))

        with self.assertRaises(ValueError):
            validate_judgments_privacy({'grades': {'exp-01': {'0123456789abcdef': 2}}, 'text': 'vazado'})
        with self.assertRaises(ValueError):
            validate_judgments_privacy({'grades': {'exp-01': {'notas/privada.md': 2}}})
        for forbidden_key in ('query', 'criterion', 'path', 'queries', 'passages'):
            with self.assertRaises(ValueError):
                validate_judgments_privacy({'grades': {'exp-01': {'0123456789abcdef': 2}}, forbidden_key: 'privado'})

        # Separadores Windows e Linux devem gerar o mesmo passage_id estável.
        pid_posix = stable_passage_id({'kind': 'note', 'relative_path': 'notas/a.md', 'page': None, 'text': 'Conteudo'})
        pid_win = stable_passage_id({'kind': 'note', 'relative_path': 'notas\\a.md', 'page': None, 'text': 'Conteudo'})
        self.assertEqual(pid_posix, pid_win)

        result = run_synthetic_evaluation(modes=('semantic', 'refined'))
        with TemporaryDirectory() as tmp:
            tpl_path = Path(tmp) / 'tpl.json'
            export_human_review_template(result['rows'], ('semantic', 'refined'), tpl_path, result['suite'])
            tpl = json.loads(tpl_path.read_text(encoding='utf-8'))
            tpl['queries'][0]['passages'][0]['grade'] = 2
            cleaned = strip_judgments_for_sharing(tpl)
            self.assertTrue(validate_judgments_privacy(cleaned))
            self.assertNotIn('queries', cleaned)
            self.assertEqual(len(cleaned['grades']), 1)

        # stable_passage_id independe do UUID gerado ao reconstruir o banco.
        suite = load_suite(DEFAULT_SUITE)
        enc = SyntheticEncoder()
        with TemporaryDirectory() as t1, TemporaryDirectory() as t2:
            c1 = build_synthetic_catalog(t1, suite, enc)
            c2 = build_synthetic_catalog(t2, suite, enc)
            try:
                from semantic import Search
                h1 = Search(c1, enc).find(suite['queries'][0]['query'], 3)
                h2 = Search(c2, enc).find(suite['queries'][0]['query'], 3)
                self.assertNotEqual(h1[0]['item'], h2[0]['item'])
                self.assertEqual([stable_passage_id(x) for x in h1], [stable_passage_id(x) for x in h2])
            finally:
                c1.db.close()
                c2.db.close()

    def test_reference_report_attached_without_mixing(self):
        base = run_synthetic_evaluation(modes=('semantic', 'hybrid'))
        fake_ref = {
            'summary': {
                'Todas': {
                    'semantic': {'n': 13, 'top1': 7, 'top5': 10, 'precision': 0.4, 'mrr': 0.65, 'ndcg': 0.72},
                }
            },
            'alerts': {'correto': 2, 'falso': 1, 'omitido': 1, 'sem_alerta_correto': 9},
        }
        with TemporaryDirectory() as tmp:
            ref_path = Path(tmp) / 'refinado.json'
            ref_path.write_text(json.dumps(fake_ref), encoding='utf-8')
            loaded_ref = load_reference_13_report(ref_path)
            with_ref = run_synthetic_evaluation(modes=('semantic', 'hybrid'), reference_report=loaded_ref)
            self.assertEqual(with_ref['reference_13']['report']['source_file'], 'refinado.json')
            self.assertEqual(with_ref['automatic']['summary'], base['automatic']['summary'])
            self.assertEqual(with_ref['human']['summary'], base['human']['summary'])

    def test_cli_end_to_end(self):
        with TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / 'out'
            ref_path = Path(tmp) / 'refinado.json'
            ref_path.write_text(json.dumps({'summary': {'Todas': {'semantic': {'top1': 1, 'top5': 2, 'precision': 0.5, 'mrr': 0.5, 'ndcg': 0.5}}}}), encoding='utf-8')
            rc = main([
                '--synthetic',
                '--modes', 'semantic,hybrid,cross,refined,fts',
                '--judgments', str(DEFAULT_HUMAN_JUDGMENTS),
                '--reference-report', str(ref_path),
                '--export-template',
                '--output', str(out_dir),
            ])
            self.assertEqual(rc, 0)
            json_file = out_dir / 'avaliacao_ampliada.json'
            html_file = out_dir / 'avaliacao_ampliada.html'
            tpl_file = out_dir / 'revisao_humana_template.json'
            self.assertTrue(json_file.is_file())
            self.assertTrue(html_file.is_file())
            self.assertTrue(tpl_file.is_file())

            payload = json.loads(json_file.read_text(encoding='utf-8'))
            self.assertEqual(payload['human']['status'], 'completa')
            self.assertIn('fts', payload['modes'])
            html = html_file.read_text(encoding='utf-8')
            self.assertIn('Avaliação automática', html)
            self.assertIn('Avaliação humana', html)
            self.assertIn('Latência por modo', html)
            self.assertIn('Referência preservada (13 consultas originais)', html)

            # Higienização via CLI
            cleaned_path = Path(tmp) / 'cleaned.json'
            self.assertEqual(main(['--strip-judgments', str(tpl_file), str(cleaned_path)]), 0)
            cleaned = json.loads(cleaned_path.read_text(encoding='utf-8'))
            self.assertTrue(validate_judgments_privacy(cleaned))


if __name__ == '__main__':
    unittest.main()
