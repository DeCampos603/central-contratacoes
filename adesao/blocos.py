# -*- coding: utf-8 -*-
"""Varredura de `2_consultarARPItem` por blocos mensais, com copia entre dias.

Por que blocos (medido nos logs de 06 a 13/12/2026):

- A varredura nacional de 24 meses e uma consulta so, de ~3.030 paginas de 500.
  O cache por pagina nunca valia de um dia para o outro: a janela termina em
  "hoje", entao os parametros -- e a chave -- mudavam todo dia. Toda execucao
  baixava tudo de novo, e o passo levava de 2 a 4 horas.
- As paginas finais (2.450+) eram as mais lentas e as que mais estouravam o
  tempo; paginacao funda costuma custar caro para o banco do outro lado.

Aqui a janela vira um bloco por mes de vigencia inicial (~120 paginas cada). Um
bloco de um mes fechado tem parametros fixos, entao a copia dele vale entre
dias. Cada bloco e guardado ja filtrado -- so os itens que ainda estavam
vigentes no dia da busca, so os campos que o site usa, em gzip -- e o
actions/cache leva essas copias de uma execucao para a outra.

Por execucao:
- blocos sem copia sao sempre baixados (inclusive a primeira execucao);
- blocos recentes (os ultimos `dias_recentes`) sao baixados todo dia, porque e
  neles que entram as atas novas;
- dos antigos, os `antigos_por_execucao` com a copia mais velha sao baixados
  de novo, em rodizio -- cada mes antigo e renovado a cada ~6 dias;
- passado o `prazo` da varredura, so se baixa bloco que nao tem copia nenhuma;
  o resto segue com a copia do dia anterior.

Troca aceita: atas com vigencia inicial de mais de ~2 meses podem refletir a
API de ate uma semana atras (empenhos, exclusoes). O saldo de adesao dos itens
mais baratos continua verificado ao vivo, todo dia, pelo `enriquecer`.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Protocol

from adesao.busca import _data

VERSAO = 1

# Campos de `2_consultarARPItem` que o gerar_site usa. Guardar so estes reduz o
# bloco a uma fracao do registro cru.
CAMPOS = (
    "anoCompra", "codigoItem", "codigoPdm", "codigoUnidadeGerenciadora",
    "dataVigenciaFinal", "dataVigenciaInicial", "descricaoItem", "itemExcluido",
    "maximoAdesao", "niFornecedor", "nomeModalidadeCompra", "nomePdm",
    "nomeRazaoSocialFornecedor", "nomeUnidadeGerenciadora", "numeroAtaRegistroPreco",
    "numeroCompra", "numeroControlePncpAta", "numeroItem", "quantidadeEmpenhada",
    "quantidadeHomologadaItem", "quantidadeHomologadaVencedor", "valorUnitario",
)


class ClienteBlocos(Protocol):
    def itens_arp_bloco(self, vigencia_inicial_min: str, vigencia_inicial_max: str,
                        **filtros) -> tuple[list[dict], list[int]]: ...


@dataclass(frozen=True)
class Bloco:
    mes: str          # "2025-03"
    inicio: date      # primeiro dia do mes
    fim: date         # ultimo dia do mes, ou hoje no mes corrente


def blocos_da_janela(inicio: date, hoje: date) -> list[Bloco]:
    """Um bloco por mes civil, do mes de `inicio` ate o mes de `hoje`.

    O primeiro bloco comeca no dia 1 do mes (nao em `inicio`) para que os
    parametros dele nao mudem de um dia para o outro; quem chama corta pela
    data exata depois.
    """
    blocos: list[Bloco] = []
    atual = inicio.replace(day=1)
    while atual <= hoje:
        proximo = (atual.replace(day=28) + timedelta(days=4)).replace(day=1)
        fim = min(proximo - timedelta(days=1), hoje)
        blocos.append(Bloco(atual.strftime("%Y-%m"), atual, fim))
        atual = proximo
    return blocos


def _compactar(it: dict) -> dict:
    return {k: it[k] for k in CAMPOS if it.get(k) not in (None, "")}


def _filtrar(brutos: list[dict], dia: date) -> list[dict]:
    """So o que ainda esta vigente em `dia`. Quem chama corta de novo com o
    prazo minimo do dia em que usar a copia, que e sempre posterior."""
    saida = []
    for it in brutos:
        if it.get("itemExcluido"):
            continue
        fim_vig = _data(it.get("dataVigenciaFinal"))
        if not fim_vig or fim_vig < dia:
            continue
        saida.append(_compactar(it))
    return saida


class Copias:
    """Copias de blocos em disco: um .json.gz por (mes, filtros)."""

    def __init__(self, diretorio: Path | str, filtros: dict):
        self.dir = Path(diretorio)
        self.dir.mkdir(parents=True, exist_ok=True)
        assinatura = json.dumps(sorted(filtros.items()), ensure_ascii=False)
        self.sufixo = hashlib.sha1(assinatura.encode("utf-8")).hexdigest()[:8]
        self.filtros = filtros

    def caminho(self, bloco: Bloco) -> Path:
        return self.dir / f"{bloco.mes}-{self.sufixo}.json.gz"

    def ler(self, bloco: Bloco) -> dict | None:
        caminho = self.caminho(bloco)
        if not caminho.exists():
            return None
        try:
            with gzip.open(caminho, "rt", encoding="utf-8") as f:
                dados = json.load(f)
        except (OSError, ValueError):
            return None
        if dados.get("versao") != VERSAO or dados.get("fim") != bloco.fim.isoformat():
            # O mes corrente muda de fim todo dia; uma copia de outro fim nao
            # cobre o mesmo intervalo e e tratada como inexistente so para
            # decidir se o bloco e obrigatorio (ver `coletar_por_blocos`).
            dados["_fim_diferente"] = True
        return dados

    def gravar(self, bloco: Bloco, itens: list[dict], *, completo: bool,
               registros_api: int, agora: datetime) -> dict:
        dados = {
            "versao": VERSAO,
            "mes": bloco.mes,
            "inicio": bloco.inicio.isoformat(),
            "fim": bloco.fim.isoformat(),
            "filtros": self.filtros,
            "buscado_em": agora.isoformat(timespec="seconds"),
            "completo": completo,
            "registros_api": registros_api,
            "itens": itens,
        }
        caminho = self.caminho(bloco)
        tmp = caminho.with_suffix(".tmp")
        with gzip.open(tmp, "wt", encoding="utf-8", compresslevel=6) as f:
            json.dump(dados, f, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp, caminho)   # nunca deixa meia copia se o passo morrer
        return dados


def _idade_h(copia: dict | None, agora: datetime) -> float:
    if not copia:
        return float("inf")
    try:
        quando = datetime.fromisoformat(copia["buscado_em"])
    except (KeyError, ValueError):
        return float("inf")
    return (agora - quando).total_seconds() / 3600


def coletar_por_blocos(cli: ClienteBlocos, *, inicio: date, hoje: date,
                       filtros: dict, dir_copias: Path | str,
                       dias_recentes: int = 60, antigos_por_execucao: int = 4,
                       prazo: float | None = None,
                       agora: Callable[[], datetime] | None = None,
                       relogio: Callable[[], float] = time.time,
                       log=print) -> list[dict]:
    """Devolve os itens (ja compactados) de todos os blocos da janela.

    `prazo` (epoch, opcional): depois dele so baixa bloco sem copia utilizavel.
    """
    agora = agora or (lambda: datetime.now(timezone.utc))
    copias = Copias(dir_copias, filtros)
    blocos = blocos_da_janela(inicio, hoje)
    limite_recente = hoje - timedelta(days=dias_recentes)

    existentes = {b.mes: copias.ler(b) for b in blocos}
    momento = agora()

    def utilizavel(b: Bloco) -> bool:
        c = existentes[b.mes]
        return bool(c) and not c.get("_fim_diferente") and bool(c.get("completo"))

    obrigatorios = [b for b in blocos if not existentes[b.mes]]
    recentes = [b for b in blocos if existentes[b.mes] and
                (b.fim >= limite_recente or not utilizavel(b))]
    antigos = sorted((b for b in blocos if b not in obrigatorios and b not in recentes),
                     key=lambda b: (-_idade_h(existentes[b.mes], momento), b.mes))
    rodizio = antigos[:max(0, antigos_por_execucao)]

    log(f"[coleta] {len(blocos)} blocos mensais: {len(obrigatorios)} sem copia, "
        f"{len(recentes)} recentes, {len(rodizio)} antigos em rodizio, "
        f"{len(antigos) - len(rodizio)} da copia.")

    t0 = relogio()
    baixados = perdidas_total = 0
    for b in obrigatorios + recentes + rodizio:
        tem_copia = b not in obrigatorios
        if tem_copia and prazo is not None and relogio() > prazo:
            log(f"  {b.mes}: prazo da varredura atingido; segue com a copia")
            continue
        t_bloco = relogio()
        try:
            brutos, perdidas = cli.itens_arp_bloco(
                b.inicio.isoformat(), b.fim.isoformat(), **filtros)
        except Exception as e:   # noqa: BLE001 -- um bloco ruim nao derruba os outros
            if tem_copia:
                log(f"  {b.mes}: falhou ({e}); segue com a copia")
                continue
            raise
        baixados += 1
        perdidas_total += len(perdidas)
        itens = _filtrar(brutos, hoje)
        anterior = existentes[b.mes]
        if perdidas and anterior and anterior.get("completo") \
                and not anterior.get("_fim_diferente"):
            # Copia completa de ate alguns dias vale mais que uma nova com buraco.
            log(f"  {b.mes}: {len(perdidas)} pagina(s) perdida(s); mantida a copia "
                f"completa de {anterior['buscado_em']}")
            continue
        existentes[b.mes] = copias.gravar(
            b, itens, completo=not perdidas, registros_api=len(brutos), agora=agora())
        aviso = f", {len(perdidas)} pagina(s) perdida(s)" if perdidas else ""
        log(f"  {b.mes}: {len(brutos)} registros, {len(itens)} vigentes, "
            f"{relogio() - t_bloco:.0f}s{aviso}")

    saida: list[dict] = []
    velhas = 0
    for b in blocos:
        c = existentes[b.mes]
        if not c:
            continue
        if _idade_h(c, momento) > 24 * 10:
            velhas += 1
        saida.extend(c.get("itens") or [])

    log(f"[coleta] {baixados} blocos baixados em {relogio() - t0:.0f}s; "
        f"{len(saida)} itens vigentes no total"
        + (f"; {perdidas_total} pagina(s) perdida(s)" if perdidas_total else "")
        + (f"; ATENCAO: {velhas} bloco(s) com copia de mais de 10 dias" if velhas else ""))
    return saida
