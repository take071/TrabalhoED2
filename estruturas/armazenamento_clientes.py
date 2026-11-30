"""
Armazenamento dos registros completos dos clientes em disco (formato JSON Lines).

Objetivo:
A Árvore B passa a ser apenas um ÍNDICE (ID do cliente -> posição do registro no
arquivo). Os registros completos ficam neste arquivo e só são lidos do disco quando
alguém realmente precisa deles.

Formato (arquivos/clientes.jsonl): um registro JSON por linha, codificado em UTF-8.
O "ponteiro" guardado na árvore é o deslocamento (offset, em bytes) do início da
linha no arquivo, o que permite ler UM registro com seek + readline, sem carregar
o arquivo inteiro.

Regras de escrita (append-only):
- Novo cliente: a linha é anexada ao final do arquivo.
- Alteração: a nova versão do registro é anexada ao final e a árvore passa a
  apontar para o novo offset. A linha antiga fica no arquivo como "lixo" (pode ser
  removida por uma compactação futura).
- Na recarga, o arquivo é varrido na ordem: a primeira ocorrência de um ID insere
  na árvore e as ocorrências seguintes apenas atualizam o ponteiro (a última
  versão vence). Como a ordem da primeira ocorrência é a ordem de inserção, a
  árvore reconstruída é idêntica à anterior.

Todo acesso ao arquivo é feito em modo binário: assim os offsets são exatos em
qualquer sistema operacional (em modo texto, o Windows converte "\\n" em "\\r\\n").

Referência do formato: https://jsonlines.org/
"""

import json
import os
import threading


class ArmazenamentoClientes:
    """Arquivo JSON Lines com acesso aleatório por offset."""

    def __init__(self, caminho: str):
        self.caminho = caminho
        self._trava_escrita = threading.Lock()
        pasta = os.path.dirname(caminho)
        if pasta:
            os.makedirs(pasta, exist_ok=True)

    # ------------------------------------------------------------------
    # Escrita
    # ------------------------------------------------------------------
    @staticmethod
    def _serializar(registro: dict) -> bytes:
        """Uma linha JSON compacta terminada em '\\n' (o JSON escapa quebras de linha)."""
        texto = json.dumps(registro, ensure_ascii=False, separators=(",", ":"))
        return (texto + "\n").encode("utf-8")

    def anexar(self, registro: dict) -> int:
        """
        Anexa o registro ao final do arquivo e retorna o offset (ponteiro) da linha.
        """
        dados = self._serializar(registro)
        with self._trava_escrita:
            with open(self.caminho, "a+b") as f:
                f.seek(0, os.SEEK_END)
                # Se a última linha foi truncada (queda durante a escrita), fecha-a
                # para que o novo registro não fique colado nela.
                if f.tell() > 0:
                    f.seek(-1, os.SEEK_END)
                    ultimo_byte = f.read(1)
                    f.seek(0, os.SEEK_END)
                    if ultimo_byte != b"\n":
                        f.write(b"\n")
                offset = f.tell()
                f.write(dados)
        return offset

    # ------------------------------------------------------------------
    # Leitura sob demanda
    # ------------------------------------------------------------------
    def ler(self, offset: int) -> dict:
        """Lê SOMENTE o registro que começa em `offset` (seek + readline)."""
        with open(self.caminho, "rb") as f:
            f.seek(offset)
            return json.loads(f.readline().decode("utf-8"))

    def ler_varios(self, offsets):
        """
        Gerador: lê os registros dos `offsets` informados (na mesma ordem), um por
        vez, abrindo o arquivo uma única vez. Nunca mantém todos na memória.
        """
        with open(self.caminho, "rb") as f:
            for offset in offsets:
                f.seek(offset)
                yield json.loads(f.readline().decode("utf-8"))

    def varrer(self):
        """
        Gerador usado na carga inicial: percorre o arquivo do início ao fim e produz
        (offset, registro). Linhas inválidas produzem (offset, None).
        """
        if not os.path.exists(self.caminho):
            return
        offset = 0
        with open(self.caminho, "rb") as f:
            for linha in f:
                if linha.strip():
                    try:
                        registro = json.loads(linha.decode("utf-8"))
                        if not isinstance(registro, dict):
                            registro = None
                    except (ValueError, UnicodeDecodeError):
                        registro = None
                    yield offset, registro
                offset += len(linha)

    # ------------------------------------------------------------------
    # Migração do formato antigo (array JSON) para JSON Lines
    # ------------------------------------------------------------------
    def migrar_de_json_legado(self, caminho_json: str) -> int:
        """
        Converte o antigo arquivos/clientes.json (um array JSON) para o arquivo
        JSON Lines, uma única vez: só age se o arquivo novo ainda não existir.
        Preserva a ordem do arquivo e mantém a regra antiga de ignorar IDs
        duplicados (vale o primeiro) e registros sem ID válido.
        Retorna a quantidade de registros migrados. O arquivo antigo não é alterado.
        """
        if os.path.exists(self.caminho) or not os.path.exists(caminho_json):
            return 0

        try:
            with open(caminho_json, "r", encoding="utf-8") as f:
                dados = json.load(f)
        except Exception as e:
            print(f"Erro ao ler {caminho_json} para migração: {e}")
            return 0
        if not isinstance(dados, list):
            print(f"Aviso: {caminho_json} não contém uma lista de clientes; migração ignorada.")
            return 0

        temporario = self.caminho + ".tmp"
        vistos = set()
        total = 0
        with open(temporario, "wb") as f:
            for item in dados:
                try:
                    chave = int(item["id"])
                except (KeyError, TypeError, ValueError):
                    continue
                if chave in vistos:
                    continue
                vistos.add(chave)
                f.write(self._serializar(item))
                total += 1
        os.replace(temporario, self.caminho)
        print(f"Migração concluída: {total} cliente(s) de {caminho_json} para {self.caminho}.")
        return total