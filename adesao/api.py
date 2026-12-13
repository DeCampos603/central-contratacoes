# -*- coding: utf-8 -*-
"""Cliente da API publica de dados abertos do Compras.gov.br (modulo-arp).

Nenhuma autenticacao e necessaria. Regras aprendidas em teste real contra o
servico (26/08/2026) e que este modulo respeita:

- `tamanhoPagina` SO aceita 10..500. Fora disso volta HTTP 400 com o texto
  "Informe um numero de paginacao no intervalo de 10 a 500".
- O envelope de resposta e sempre
  {"resultado": [...], "totalRegistros": n, "totalPaginas": n, "paginasRestantes": n}.
- Uma pagina de 500 itens de `2_consultarARPItem` volta em ~1,3 s.
- `3_consultarUnidadesItem` e `4_consultarEmpenhosSaldoItem` sao MUITO lentos
  (>90 s, as vezes >200 s). Dai o timeout separado e o cache em disco.
"""

from __future__ import annotations

import hashlib
import json
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

BASE = "https://dadosabertos.compras.gov.br"

# Endpoints do modulo de Atas de Registro de Precos.
EP_ATAS = "/modulo-arp/1_consultarARP"
EP_ATAS_FIM_VIGENCIA = "/modulo-arp/1.2_consultarARP_FimVigencia"
EP_ITENS = "/modulo-arp/2_consultarARPItem"
EP_ITENS_DA_ATA = "/modulo-arp/2.1_consultarARPItem_Id"
EP_UNIDADES_ITEM = "/modulo-arp/3_consultarUnidadesItem"
EP_EMPENHOS_ITEM = "/modulo-arp/4_consultarEmpenhosSaldoItem"
EP_ADESOES_ITEM = "/modulo-arp/5_consultarAdesoesItem"
EP_CATMAT = "/modulo-material/4_consultarItemMaterial"

# Os endpoints 3/4/5 sao por-ata e lentos; os demais respondem em segundos.
_LENTOS = (EP_UNIDADES_ITEM, EP_EMPENHOS_ITEM, EP_ADESOES_ITEM)
# A varredura de itens oscila de 1 s a mais de 90 s por pagina de 500 (medido em
# 06/12/2026); com 90 s a pagina 1 estourava seis vezes e abortava a coleta.
_MEDIOS = (EP_ITENS,)

TAM_PAGINA_MAX = 500
TAM_PAGINA_MIN = 10

USER_AGENT = "AgenteAdesaoARP/1.0 (+uso interno BCMS)"


class ApiErro(RuntimeError):
    pass


class Cliente:
    """Cliente com paginacao, backoff e cache em disco.

    O cache e por (endpoint, parametros) e vale `ttl_horas`. Sem ele, refazer
    uma busca custa os mesmos minutos da primeira vez.
    """

    def __init__(self, dir_cache: Path | str = "cache", ttl_horas: float = 12.0,
                 pausa_s: float = 0.15, log=print, workers: int = 1):
        self.dir_cache = Path(dir_cache)
        self.dir_cache.mkdir(parents=True, exist_ok=True)
        self.ttl_s = ttl_horas * 3600
        self.pausa_s = pausa_s
        self.log = log
        self.workers = workers
        self.pausa_segunda_passada = 30.0

    # ---------------------------------------------------------------- cache
    def _caminho_cache(self, endpoint: str, params: dict) -> Path:
        chave = endpoint + "?" + urllib.parse.urlencode(sorted(params.items()))
        nome = hashlib.sha1(chave.encode("utf-8")).hexdigest()[:20]
        return self.dir_cache / f"{nome}.json"

    def _ler_cache(self, caminho: Path):
        if not caminho.exists():
            return None
        if self.ttl_s and (time.time() - caminho.stat().st_mtime) > self.ttl_s:
            return None
        try:
            return json.loads(caminho.read_text(encoding="utf-8"))
        except Exception:
            return None

    # ----------------------------------------------------------------- http
    def podar_cache(self) -> int:
        """Apaga do diretorio de cache as paginas que ja passaram do TTL.

        Sem isso o cache so cresce: cada dia grava arquivos com nomes novos e o
        actions/cache leva todos adiante (chegou a 800 MB de paginas inuteis).
        Subdiretorios (como `blocos/`) nao sao tocados.
        """
        if not self.ttl_s:
            return 0
        limite = time.time() - self.ttl_s
        apagados = 0
        for arq in self.dir_cache.glob("*.json"):
            try:
                if arq.stat().st_mtime < limite:
                    arq.unlink()
                    apagados += 1
            except OSError:
                pass
        return apagados

    def _get(self, endpoint: str, params: dict, tentativas: int = 4,
             usar_cache: bool = True) -> dict:
        caminho = self._caminho_cache(endpoint, params)
        if usar_cache:
            em_cache = self._ler_cache(caminho)
            if em_cache is not None:
                return em_cache

        url = f"{BASE}{endpoint}?" + urllib.parse.urlencode(params)
        timeout = 300 if endpoint in _LENTOS else 240 if endpoint in _MEDIOS else 90
        espera = 4.0
        for tentativa in range(1, tentativas + 1):
            try:
                req = urllib.request.Request(
                    url, headers={"accept": "*/*", "User-Agent": USER_AGENT})
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    dados = json.loads(resp.read().decode("utf-8"))
                if usar_cache:
                    caminho.write_text(json.dumps(dados, ensure_ascii=False),
                                       encoding="utf-8")
                time.sleep(self.pausa_s)
                return dados
            except urllib.error.HTTPError as e:
                corpo = ""
                try:
                    corpo = e.read().decode("utf-8", "replace")[:200]
                except Exception:
                    pass
                # 400 e erro de parametro: repetir nao ajuda.
                if e.code == 400:
                    raise ApiErro(f"HTTP 400 em {endpoint}: {corpo}") from None
                if tentativa == tentativas:
                    raise ApiErro(f"HTTP {e.code} em {endpoint}: {corpo}") from None
                self.log(f"  HTTP {e.code}; nova tentativa em {espera:.0f}s")
            except Exception as e:
                if tentativa == tentativas:
                    raise ApiErro(f"falha em {endpoint}: {e}") from None
                self.log(f"  {type(e).__name__}; nova tentativa em {espera:.0f}s")
            time.sleep(espera)
            espera = min(espera * 2, 60)
        raise ApiErro("inalcancavel")

    # ------------------------------------------------------------ paginacao
    def paginar(self, endpoint: str, params: dict, tam_pagina: int = TAM_PAGINA_MAX,
                max_paginas: int = 0, rotulo: str = "") -> list[dict]:
        """Percorre todas as paginas e devolve a lista concatenada de resultados.

        Paginas que falham ganham uma segunda passada; as que falham de novo sao
        descartadas (com aviso) sem derrubar a varredura.
        """
        saida, perdidas = self._paginar(endpoint, params, tam_pagina=tam_pagina,
                                        max_paginas=max_paginas, rotulo=rotulo)
        if perdidas:
            self.log(f"  ATENCAO: {len(perdidas)} pagina(s) sem dados em "
                     f"{rotulo or endpoint}: {perdidas[:20]}")
        return saida

    def _paginar(self, endpoint: str, params: dict, *, tam_pagina: int = TAM_PAGINA_MAX,
                 max_paginas: int = 0, rotulo: str = "", usar_cache: bool = True,
                 log_cada: int = 50) -> tuple[list[dict], list[int]]:
        """Devolve (registros, paginas_perdidas).

        A pagina 1 revela o total e tem de funcionar. As demais saem em paralelo
        (`self.workers` threads). As que falharem voltam numa segunda passada, ao
        fim, quando a API ja teve tempo de se recuperar: nos logs de 13/12/2026 as
        falhas vinham em rajadas de poucos minutos, nao em paginas especificas.
        """
        tam_pagina = max(TAM_PAGINA_MIN, min(TAM_PAGINA_MAX, tam_pagina))

        def buscar(n: int) -> dict:
            return self._get(endpoint, dict(params, pagina=n, tamanhoPagina=tam_pagina),
                             tentativas=6, usar_cache=usar_cache)

        primeira = buscar(1)
        saida: list[dict] = list(primeira.get("resultado") or [])
        total_paginas = int(primeira.get("totalPaginas") or 0)
        if rotulo and total_paginas > 1:
            self.log(f"  {rotulo}: {primeira.get('totalRegistros')} registros "
                     f"em {total_paginas} paginas")
        if not saida or total_paginas <= 1:
            return saida, []

        ultima = total_paginas
        if max_paginas and total_paginas > max_paginas:
            ultima = max_paginas
            self.log(f"  {rotulo}: parando em {max_paginas} paginas "
                     f"(de {total_paginas}) por limite pedido")

        # Varreduras de milhares de paginas sempre perdem algumas para timeout;
        # abortar tudo por uma pagina jogava fora horas de coleta.
        tolerancia = max(5, int(total_paginas * 0.02))
        inicio = time.time()

        def passada(paginas: list[int], pausa_antes: float = 0.0) -> list[int]:
            if pausa_antes:
                time.sleep(pausa_antes)
            falhas: list[int] = []
            with ThreadPoolExecutor(max_workers=max(1, self.workers)) as pool:
                futuros = [pool.submit(buscar, n) for n in paginas]
                try:
                    for feitas, (n, fut) in enumerate(zip(paginas, futuros), start=1):
                        try:
                            dados = fut.result()
                        except ApiErro as e:
                            if str(e).startswith("HTTP 400"):
                                raise
                            falhas.append(n)
                            self.log(f"  pagina {n}/{total_paginas} falhou: {e}")
                            continue
                        saida.extend(dados.get("resultado") or [])
                        if log_cada and (feitas % log_cada == 0 or n == paginas[-1]):
                            self.log(f"  {rotulo or endpoint}: {feitas}/{len(paginas)} "
                                     f"paginas, {len(saida)} registros, "
                                     f"{time.time() - inicio:.0f}s")
                except BaseException:
                    for f in futuros:
                        f.cancel()
                    raise
            return falhas

        falhas = passada(list(range(2, ultima + 1)))
        if falhas:
            self.log(f"  {rotulo or endpoint}: segunda passada em {len(falhas)} "
                     f"pagina(s)")
            falhas = passada(falhas, pausa_antes=self.pausa_segunda_passada)
        if len(falhas) > tolerancia:
            raise ApiErro(f"{len(falhas)} paginas falharam de {total_paginas}; "
                          f"abortando")
        return saida, falhas

    # ------------------------------------------------------------ consultas
    def itens_arp(self, vigencia_inicial_min: str, vigencia_inicial_max: str,
                  **filtros) -> list[dict]:
        """2_consultarARPItem. Filtros uteis: codigoItem, codigoPdm,
        codigoUnidadeGerenciadora, niFornecedor, codigoModalidadeCompra,
        numeroCompra, tipoItem.

        ATENCAO: o intervalo obrigatorio e de vigencia INICIAL. A API nao filtra
        por vigencia final -- atas ja vencidas voltam aqui e sao cortadas pelo
        chamador.
        """
        params = {k: v for k, v in filtros.items() if v not in (None, "", [])}
        params["dataVigenciaInicialMin"] = vigencia_inicial_min
        params["dataVigenciaInicialMax"] = vigencia_inicial_max
        return self.paginar(EP_ITENS, params, rotulo="itens ARP")

    def itens_arp_bloco(self, vigencia_inicial_min: str, vigencia_inicial_max: str,
                        **filtros) -> tuple[list[dict], list[int]]:
        """Como `itens_arp`, para um bloco curto da janela, SEM cache por pagina.

        Devolve (registros, paginas_perdidas). Quem chama guarda o bloco inteiro
        ja filtrado (ver `adesao.blocos`); gravar cada pagina crua em disco so
        enchia o cache com centenas de MB que nunca eram relidos.
        """
        params = {k: v for k, v in filtros.items() if v not in (None, "", [])}
        params["dataVigenciaInicialMin"] = vigencia_inicial_min
        params["dataVigenciaInicialMax"] = vigencia_inicial_max
        return self._paginar(EP_ITENS, params, usar_cache=False,
                             rotulo=f"itens ARP {vigencia_inicial_min[:7]}",
                             log_cada=0)

    def itens_da_ata(self, numero_controle_pncp_ata: str) -> list[dict]:
        """2.1 -- todos os itens de uma ata, com maximoAdesao e quantidadeEmpenhada."""
        return self.paginar(
            EP_ITENS_DA_ATA, {"numeroControlePncpAta": numero_controle_pncp_ata})

    def unidades_item(self, numero_ata: str, unidade_gerenciadora: str,
                      numero_item: str) -> list[dict]:
        """3 -- traz saldoAdesoes, qtdLimiteAdesao e aceitaAdesao. LENTO."""
        return self.paginar(EP_UNIDADES_ITEM, {
            "numeroAta": numero_ata,
            "unidadeGerenciadora": str(unidade_gerenciadora),
            "numeroItem": numero_item,
        }, tam_pagina=TAM_PAGINA_MIN)

    def empenhos_item(self, numero_ata: str, unidade_gerenciadora: str) -> list[dict]:
        """4 -- quantidadeRegistrada/Empenhada/saldoEmpenho por item e unidade. LENTO."""
        return self.paginar(EP_EMPENHOS_ITEM, {
            "numeroAta": numero_ata,
            "unidadeGerenciadora": str(unidade_gerenciadora),
        }, tam_pagina=TAM_PAGINA_MIN)

    def adesoes_item(self, numero_ata: str, unidade_gerenciadora: str,
                     numero_item: str) -> list[dict]:
        """5 -- adesoes ja aprovadas (quantidadeAprovadaAdesao por unidade). LENTO."""
        return self.paginar(EP_ADESOES_ITEM, {
            "numeroAta": numero_ata,
            "unidadeGerenciadora": str(unidade_gerenciadora),
            "numeroItem": numero_item,
        }, tam_pagina=TAM_PAGINA_MIN)

    def catmat_por_classe(self, codigo_classe: int, max_paginas: int = 0) -> list[dict]:
        return self.paginar(EP_CATMAT, {"codigoClasse": codigo_classe},
                            max_paginas=max_paginas,
                            rotulo=f"CATMAT classe {codigo_classe}")

    def catmat_todos(self, max_paginas: int = 0) -> list[dict]:
        return self.paginar(EP_CATMAT, {}, max_paginas=max_paginas,
                            rotulo="CATMAT completo")
