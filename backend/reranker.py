"""Local query–passage scoring with mMARCO MiniLM, quantized ONNX."""
from pathlib import Path
from config import get_settings
from semantic import np
from library import checksum

MODEL = 'cross-encoder/mmarco-mMiniLMv2-L12-H384-v1'
VERSION = '1427fd652930e4ba29e8149678df786c240d8825'
FILES = {
    'model_quint8_avx2.onnx':'6c2513767fb63d008a4377bef7a7a3555433d9436342bb53e35a3a72ffc52d4b',
    'tokenizer.json':'62c24cdc13d4c9952d63718d6c9fa4c287974249e16b7ade6d5a85e7bbb75626',
}
POOL = 24


class Reranker:
    def __init__(self, models_dir=None):
        import onnxruntime as ort
        from tokenizers import Tokenizer
        base = Path(models_dir) if models_dir is not None else get_settings().models_dir
        root = base/'cross'
        for name, sha in FILES.items():
            if not (root/name).is_file() or checksum((root/name).read_bytes()) != sha:
                raise ValueError(f'Arquivo do Cross-Encoder ausente ou inválido: {name}')
        tokenizer = Tokenizer.from_file(str(root/'tokenizer.json'))
        self.tokenizer = tokenizer.compile() if hasattr(tokenizer,'compile') else tokenizer
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = 2
        self.session = ort.InferenceSession(str(root/'model_quint8_avx2.onnx'),
                         sess_options=opts,providers=['CPUExecutionProvider'])

    def score(self,query,texts):
        # Formato de par do XLM-R: <s> pergunta </s></s> trecho </s>.
        ids = self.tokenizer.encode(query.strip(),add_special_tokens=False).ids[:160]
        prefix = [0]+list(ids)+[2,2]
        values = []
        for text in texts:
            body = self.tokenizer.encode(text,add_special_tokens=False).ids
            tokens = prefix + list(body[:511-len(prefix)]) + [2]
            inp = np.asarray([tokens],dtype=np.int64)
            feed = {'input_ids':inp,'attention_mask':np.ones_like(inp),'token_type_ids':np.zeros_like(inp)}
            output = self.session.run(None,{i.name:feed[i.name] for i in self.session.get_inputs()})[0]
            if output.size!=1 or not np.isfinite(output).all():
                raise ValueError('Saída inesperada do Cross-Encoder')
            values.append(float(output.item()))
        return values


def reorder(rows,order,q,scorer,k):
    # Inclui as primeiras páginas distintas mesmo se uma só página dominar o topo.
    pool = list(order[:POOL])
    seen = {(rows[j][0],rows[j][3]) for j in pool}
    for j in order[POOL:]:
        if len(seen)>=k:
            break
        page = rows[j][0],rows[j][3]
        if page not in seen:
            seen.add(page)
            pool.append(j)
    scores = dict(zip(pool,scorer.score(q,[rows[j][4] for j in pool]),strict=True))
    return sorted(pool,key=scores.get,reverse=True),scores
