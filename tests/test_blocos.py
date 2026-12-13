# -*- coding: utf-8 -*-
"""Testes da varredura por blocos, com a API simulada (sem rede).

    python -m unittest discover -s tests
"""

from __future__ import annotations

import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from adesao.api import ApiErro, Cliente
from adesao.blocos import Copias, blocos_da_janela, coletar_por_blocos
import gerar_site

HOJE = date(2026, 12, 13)


def _item(ini: date, n: int, *, fim_dias: int = 1000, excluido: bool = False) -> dict:
    return {
        "numeroControlePncpAta": f"00000000000000-1-{n}/2025-1",
        "numeroItem": n, "niFornecedor": "1", "codigoPdm": 1, "nomePdm": "PDM",
        "dataVigenciaInicial": ini.isoformat(),
        "dataVigenciaFinal": (ini + timedelta(days=fim_dias)).isoformat(),
        "itemExcluido": excluido, "valorUnitario": 10.0,
        "campoQueOSiteNaoUsa": "x" * 50,
    }


class ApiFalsa:
    """Um item vigente por dia de vigencia inicial; registra os blocos pedidos."""

    def __init__(self, perder: dict[str, list[int]] | None = None):
        self.pedidos: list[str] = []
        self.perder = perder or {}

    def itens_arp_bloco(self, ini: str, fim: str, **filtros):
        self.pedidos.append(ini[:7])
        d0, d1 = date.fromisoformat(ini), date.fromisoformat(fim)
        itens, d, n = [], d0, 0
        while d <= d1:
            n += 1
            itens.append(_item(d, d.toordinal()))
            # um item vencido e um excluido por dia: nao devem ir para a copia
            itens.append(_item(d, -d.toordinal(), fim_dias=-1))
            itens.append(_item(d, 10**7 + d.toordinal(), excluido=True))
            d += timedelta(days=1)
        return itens, self.perder.get(ini[:7], [])


def _agora(dia: date):
    return lambda: datetime(dia.year, dia.month, dia.day, 10, tzinfo=timezone.utc)


class TestJanela(unittest.TestCase):
    def test_blocos_cobrem_a_janela_por_mes_civil(self):
        bl = blocos_da_janela(date(2024, 12, 11), HOJE)
        self.assertEqual(len(bl), 25)
        self.assertEqual((bl[0].mes, bl[0].inicio), ("2024-12", date(2024, 12, 1)))
        self.assertEqual(bl[1].fim, date(2025, 1, 31))
        self.assertEqual(bl[2].fim, date(2025, 2, 28))
        self.assertEqual((bl[-1].mes, bl[-1].fim), ("2026-12", HOJE))

    def test_parametros_dos_meses_fechados_nao_mudam_entre_dias(self):
        a = blocos_da_janela(date(2024, 12, 11), HOJE)
        b = blocos_da_janela(date(2024, 12, 12), HOJE + timedelta(days=1))
        self.assertEqual(a[:-1], b[:-1])


class TestColeta(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def rodar(self, api, dia, **kw):
        return coletar_por_blocos(
            api, inicio=dia - timedelta(days=732), hoje=dia, filtros={},
            dir_copias=self.dir, agora=_agora(dia), log=lambda *_: None, **kw)

    def test_primeiro_dia_baixa_tudo_e_guarda_so_o_vigente(self):
        api = ApiFalsa()
        itens = self.rodar(api, HOJE)
        self.assertEqual(len(api.pedidos), 25)
        self.assertTrue(all(it["numeroItem"] > 0 and not it.get("itemExcluido")
                            for it in itens))
        self.assertNotIn("campoQueOSiteNaoUsa", itens[0])

    def test_dias_seguintes_baixam_recentes_e_rodizio(self):
        api = ApiFalsa()
        self.rodar(api, HOJE)
        vistos: set[str] = set()
        for k in range(1, 7):
            api.pedidos.clear()
            dia = HOJE + timedelta(days=k)
            itens = self.rodar(api, dia, antigos_por_execucao=4)
            recentes = {"2026-10", "2026-11", "2026-12"}
            self.assertTrue(recentes <= set(api.pedidos), api.pedidos)
            self.assertEqual(len(api.pedidos), 7, api.pedidos)
            vistos |= set(api.pedidos) - recentes
            # nada se perde: um item por dia de toda a janela continua la
            self.assertGreater(len(itens), 700)
        # em 6 dias o rodizio passou por todos os 22 meses antigos
        self.assertEqual(len(vistos), 22)

    def test_prazo_estourado_so_baixa_bloco_sem_copia(self):
        api = ApiFalsa()
        self.rodar(api, HOJE)
        Copias(self.dir, {}).caminho(blocos_da_janela(HOJE, HOJE)[0]).unlink()
        api.pedidos.clear()
        itens = self.rodar(api, HOJE + timedelta(days=1), prazo=0.0)
        self.assertEqual(api.pedidos, ["2026-12"])
        self.assertGreater(len(itens), 700)

    def test_pagina_perdida_nao_sobrescreve_copia_completa(self):
        self.rodar(ApiFalsa(), HOJE)
        api = ApiFalsa(perder={"2026-11": [3]})
        self.rodar(api, HOJE + timedelta(days=1))
        self.assertIn("2026-11", api.pedidos)
        nov = next(b for b in blocos_da_janela(HOJE, HOJE) if b.mes == "2026-12")
        nov = nov.__class__("2026-11", date(2026, 11, 1), date(2026, 11, 30))
        dados = Copias(self.dir, {}).ler(nov)
        self.assertTrue(dados["completo"])
        self.assertTrue(dados["buscado_em"].startswith(HOJE.isoformat()))

    def test_bloco_sem_copia_com_pagina_perdida_e_guardado_incompleto_e_refeito(self):
        api = ApiFalsa(perder={"2025-03": [7]})
        self.rodar(api, HOJE)
        bl = next(b for b in blocos_da_janela(date(2025, 1, 1), HOJE) if b.mes == "2025-03")
        self.assertFalse(Copias(self.dir, {}).ler(bl)["completo"])
        api = ApiFalsa()
        self.rodar(api, HOJE + timedelta(days=1), antigos_por_execucao=0)
        self.assertIn("2025-03", api.pedidos)
        self.assertTrue(Copias(self.dir, {}).ler(bl)["completo"])

    def test_gerar_site_corta_pela_data_exata_da_janela(self):
        itens = gerar_site.coletar(ApiFalsa(), meses=24, dias_min=30, pdms=None,
                                   uasgs=None, hoje=HOJE, dir_blocos=self.dir,
                                   log=lambda *_: None)
        inicio = HOJE - timedelta(days=int(24 * 30.5))
        self.assertTrue(all(date.fromisoformat(it["dataVigenciaInicial"]) >= inicio
                            for it in itens))
        self.assertTrue(itens)


class ClienteFalso(Cliente):
    """Cliente real com o HTTP trocado: falha as paginas pedidas N vezes."""

    def __init__(self, dir_cache, falhas: dict[int, int], total: int = 30):
        super().__init__(dir_cache=dir_cache, log=lambda *_: None, workers=4)
        self.pausa_segunda_passada = 0
        self.falhas, self.total = dict(falhas), total

    def _get(self, endpoint, params, tentativas=4, usar_cache=True):
        n = params["pagina"]
        if self.falhas.get(n, 0) > 0:
            self.falhas[n] -= 1
            raise ApiErro("falha simulada: The read operation timed out")
        return {"resultado": [{"pagina": n}], "totalPaginas": self.total,
                "totalRegistros": self.total}


class TestPaginacao(unittest.TestCase):
    def test_segunda_passada_recupera_pagina_que_falhou(self):
        with tempfile.TemporaryDirectory() as d:
            cli = ClienteFalso(d, {5: 1, 17: 1})
            itens, perdidas = cli.itens_arp_bloco("2026-01-01", "2026-01-31")
            self.assertEqual(perdidas, [])
            self.assertEqual(sorted(i["pagina"] for i in itens), list(range(1, 31)))

    def test_pagina_que_falha_sempre_e_informada(self):
        with tempfile.TemporaryDirectory() as d:
            cli = ClienteFalso(d, {9: 99})
            itens, perdidas = cli.itens_arp_bloco("2026-01-01", "2026-01-31")
            self.assertEqual(perdidas, [9])
            self.assertEqual(len(itens), 29)

    def test_bloco_nao_grava_paginas_cruas_no_cache(self):
        with tempfile.TemporaryDirectory() as d:
            cli = Cliente(dir_cache=d, log=lambda *_: None)
            chamado = []
            cli._get = lambda ep, params, tentativas=4, usar_cache=True: (
                chamado.append(usar_cache) or {"resultado": [1], "totalPaginas": 1})
            cli.itens_arp_bloco("2026-01-01", "2026-01-31")
            self.assertEqual(chamado, [False])

    def test_podar_cache_apaga_so_paginas_vencidas(self):
        import os, time
        with tempfile.TemporaryDirectory() as d:
            cli = Cliente(dir_cache=d, ttl_horas=1, log=lambda *_: None)
            velho, novo = Path(d, "a.json"), Path(d, "b.json")
            (Path(d) / "blocos").mkdir()
            bloco = Path(d, "blocos", "2025-01-x.json.gz")
            for f in (velho, novo, bloco):
                f.write_text("{}")
            antigo = time.time() - 7200
            os.utime(velho, (antigo, antigo))
            os.utime(bloco, (antigo, antigo))
            self.assertEqual(cli.podar_cache(), 1)
            self.assertFalse(velho.exists())
            self.assertTrue(novo.exists() and bloco.exists())


if __name__ == "__main__":
    unittest.main()
