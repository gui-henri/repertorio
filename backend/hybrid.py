"""Expansão lexical PT-EN e fusão das posições de trechos, antes de agrupar páginas."""
import re
import sqlite3
import unicodedata

# Vocabulário editável. Evitar que palavras funcionais em português
# concorram com siglas ou nomes próprios no texto em inglês.
LEXICON = {
    'veiculo veiculos carro carros': 'vehicle vehicles cars',
    'trabalho trabalhos tarefa tarefas': 'job jobs task tasks',
    'escolhe escolher decide selecao': 'select selects selection assignment',
    'executar execucao': 'execution execute',
    'envia enviar encaminhar': 'forwards assigned',
    'energia energetica energetico': 'energy',
    'consumo': 'consumption',
    'reducao reduzir diminuir': 'reduce reduction minimize',
    'atribuir distribuicao distribuir atribuicao escalonar escalonamento': 'scheduling assignment',
    'carga': 'load',
    'balanceamento balancear': 'balancing',
    'estacionados estacionamento estacionamentos parado parados': 'parked parking',
    'ocioso ociosos ociosas': 'idle unused',
    'recursos capacidade': 'resources capacity',
    'computacionais processamento': 'computing computational',
    'grandes': 'large big',
    'tecnologia': 'tech technology',
    'empresa empresas': 'company companies',
    'equipes': 'teams',
    'projetos': 'projects',
    'custos custo preco': 'cost costs',
    'economia economias economizar poupanca': 'savings',
    'servidores servidor': 'server servers',
    'borda': 'edge',
    'rede redes': 'network networks',
    'nuvem nuvens': 'cloud clouds',
    'seguranca': 'security',
    'privacidade': 'privacy',
    'desafios problemas': 'issues challenges',
    'conexao conectividade': 'connection connectivity',
    'perde perda desconexao desconecta': 'disconnect disconnecting disconnection reconnection',
    'coordenador': 'coordinator',
    'falha falhas': 'failure failures',
    'prazo prazos': 'deadline deadlines',
    'latencia': 'latency',
    'reenvio reenviar': 'resends retries',
    'estabilidade': 'stability',
    'mobilidade movimento': 'mobility',
    'comunicacao': 'communication',
    'tempo': 'time',
    'atraso': 'delay',
    'estrategias estrategia': 'strategy strategies',
    'mensagens': 'messages',
    'replicas redundancia': 'redundancy replication',
}
TERMS={word:terms.split() for words,terms in LEXICON.items() for word in words.split()}
STOP=set('como que com uma para dos das nos nas pela pelo qual quais porque quando onde isso entre mais por pouco que sobre uma esse what which how are from and the why does this for with'.split())


def expand(q):
    tokens=re.findall(r'[a-z0-9]+',unicodedata.normalize('NFKD',q.casefold()).encode('ascii','ignore').decode())
    return sorted({w for token in tokens[:80] if len(token)>1 and token not in STOP
                   for w in [token,*TERMS.get(token,[])]})[:128]


class Lexical:
    def __init__(self,rows):
        # Índice temporário restrito aos mesmos trechos elegíveis que o E5.
        self.db=sqlite3.connect(':memory:', check_same_thread=False)
        self.db.execute('CREATE VIRTUAL TABLE terms USING fts5(body)')
        self.db.executemany('INSERT INTO terms(rowid,body) VALUES(?,?)',
                            ((i+1,row[4]) for i,row in enumerate(rows)))
        self.db.commit()

    def rank(self,q):
        terms=expand(q)
        if not terms:
            return []
        expr=' OR '.join('"'+t+'"' for t in terms)
        return [i-1 for (i,) in self.db.execute(
            'SELECT rowid FROM terms WHERE terms MATCH ? ORDER BY bm25(terms),rowid',(expr,))]


def fuse(semantic,lexical):
    """RRF ponderado. O semântico recebe prioridade nos empates."""
    ranks={idx:r for r,idx in enumerate(lexical,1)}
    values={idx:1/(15+r)+(0.55/(15+ranks[idx]) if idx in ranks else 0)
            for r,idx in enumerate(semantic,1)}
    return sorted(semantic,key=values.get,reverse=True),values,ranks
