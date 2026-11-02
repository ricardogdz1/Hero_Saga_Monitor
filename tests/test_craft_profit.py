import os
import sys

import pytest

from gdz_monitor.services import craft_profit as cp

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools"))
import import_wiki_crafts as wiki  # noqa: E402

RECIPE = {
    "skill": "Farmacologia Avançada",
    "product_id": 100,
    "product_name": "Poção X",
    "ingredients": [{"id": 1, "qty": 10, "name": "Erva"}, {"id": 2, "qty": 2, "name": "Garrafa"}],
    "yield": 5,
    "chance": 0.5,
}


def _hp(mn, med=None, n=1, q=1):
    """Produto anunciado em Hero Points (o que conta como venda nesta aba)."""
    return {"c": {"hero_points": {"min": mn, "med": med or mn, "n": n, "q": q}}}


PRICES = {
    "1": {"min": 10, "med": 12, "n": 3, "q": 40},
    "2": {"min": 25, "med": 25, "n": 1, "q": 5},
    "100": _hp(1, 1.2, n=4, q=9),  # 1 HP = 100 Z (EMPTY_CFG) → 100
}
EMPTY_CFG = {"manual_prices": {}, "recipes": {}, "rates": {"hero_points": 100}}


class TestComputeRows:
    def test_custo_rendimento_chance_e_lucro(self):
        (row,) = cp.compute_rows([RECIPE], PRICES, EMPTY_CFG)
        # lote = 10*10 + 2*25 = 150; rende 5 * 0.5 = 2.5 un. → custo 60/un
        assert row["batch_cost"] == 150
        assert row["cost_unit"] == 60
        assert row["sell_price"] == 100 and row["product_listings"] == 4
        assert row["profit_unit"] == 40
        assert row["profit_batch"] == 100
        assert row["margin"] == pytest.approx(40 / 60)
        assert row["complete"]

    def test_preco_manual_e_ajuste_da_receita(self):
        cfg = {**EMPTY_CFG, "manual_prices": {"2": 5}, "recipes": {cp.recipe_key(RECIPE): {"yield": 10, "chance": 1.0}}}
        (row,) = cp.compute_rows([RECIPE], PRICES, cfg)
        assert row["batch_cost"] == 110  # 100 + 2*5
        assert row["cost_unit"] == 11
        assert [i["source"] for i in row["ingredients"]] == ["mercado", "manual"]

    def test_material_sem_preco_nao_inventa_lucro(self):
        prices = {k: v for k, v in PRICES.items() if k != "2"}
        (row,) = cp.compute_rows([RECIPE], prices, EMPTY_CFG)
        assert row["missing"] == ["Garrafa"]
        assert row["profit_unit"] is None and not row["complete"]

    def test_ordena_por_lucro_do_lote_com_incompletos_no_fim(self):
        other = {**RECIPE, "product_id": 200, "product_name": "Cara"}
        bad = {**RECIPE, "product_id": 300, "product_name": "Sem venda"}
        prices = {**PRICES, "200": _hp(10)}
        rows = cp.compute_rows([RECIPE, bad, other], prices, EMPTY_CFG)
        assert [r["product_id"] for r in rows] == [200, 100, 300]


class TestVendaSoItemBaseEmHpRmt:
    def test_ignora_refinado_gradeado_e_com_carta(self):
        stores = [
            {"price": 1, "sale_type": "hero_points", "refinement": 9},
            {"price": 2, "sale_type": "hero_points", "grade": "A"},
            {"price": 3, "sale_type": "hero_points", "cards": 1},
            {"price": 8, "sale_type": "hero_points", "quantity": 2},
            {"price": 9, "sale_type": "rmt", "refinement": 11},
        ]
        p = cp.market_price_from_stores(stores)
        assert p["c"]["hero_points"]["min"] == 8 and p["c"]["hero_points"]["n"] == 1
        assert "rmt" not in p["c"]  # só havia o +11: sem preço, não usa o refinado
        assert p["x"] == {"hero_points": 3, "rmt": 1}

    def test_produto_so_em_zeny_nao_tem_venda(self):
        prices = {**PRICES, "100": {"min": 100, "c": {"zeny": {"min": 100, "med": 100, "n": 1, "q": 1}}}}
        (row,) = cp.compute_rows([RECIPE], prices, EMPTY_CFG)
        assert row["sell_price"] is None and row["profit_unit"] is None
        assert row["sell_note"] == "vendido só em zeny"

    def test_so_refinados_explica_falta_de_preco(self):
        prices = {**PRICES, "100": cp.market_price_from_stores([{"price": 5, "sale_type": "hero_points", "refinement": 10}])}
        (row,) = cp.compute_rows([RECIPE], prices, EMPTY_CFG)
        assert row["sell_price"] is None and row["sell_note"] == "só anúncios refinados, com grade ou carta"
        assert row["product_excluded"] == 1

    def test_materiais_em_zeny_continuam_valendo_no_custo(self):
        (row,) = cp.compute_rows([RECIPE], PRICES, EMPTY_CFG)
        assert [i["source"] for i in row["ingredients"]] == ["mercado", "mercado"]
        assert row["sell_source"] == "mercado (HP)"

    def test_coleta_confere_grade_so_dos_produtos_em_hp(self):
        conferidos = []

        def fetch(iid, name):
            if iid == 100:
                return [{"price": 3, "sale_type": "hero_points", "vendor_id": 1},
                        {"price": 6, "sale_type": "hero_points", "vendor_id": 2}], {}
            return [{"price": 10, "sale_type": "hero_points"}], {}  # material em HP: não confere

        def grade(iid, stores):
            conferidos.append((iid, [s["price"] for s in stores]))
            stores[0]["grade"] = "B"  # o mais barato é gradeado

        prices = cp.collect_prices([RECIPE], fetch, grade_fn=grade)
        assert conferidos == [(100, [3, 6])]
        assert prices["100"]["c"]["hero_points"]["min"] == 6 and prices["100"]["g"] is True
        assert prices["100"]["x"] == {"hero_points": 1}


class TestColeta:
    def test_consulta_cada_item_uma_vez_e_tolera_falha(self):
        calls = []

        def fetch(iid, name):
            calls.append(iid)
            if iid == 2:
                raise RuntimeError("rede")
            return [{"price": 7 * iid, "sale_type": "zeny", "quantity": 1}], {}

        prices = cp.collect_prices([RECIPE, RECIPE], fetch)
        assert sorted(calls) == [1, 2, 100]
        assert prices["1"]["min"] == 7 and prices["2"]["ok"] is False

    def test_runner_grava_relatorio(self, monkeypatch):
        monkeypatch.setattr(cp, "load_recipes", lambda: [RECIPE])
        runner = cp.CraftRunner(lambda iid, name: ([{"price": 10, "sale_type": "zeny"}], {}))
        report = runner.run_sync()
        assert {"1", "2", "100"} <= set(report["prices"])  # + gemas de grade
        assert not cp.report_is_stale(report)
        assert cp.report_is_stale({})


ICON = "https://rpgherosaga.com/?module=image&action=processicon&id="


def _item(iid, name):
    """Componente de item como a wiki renderiza: link + ícone + nome."""
    return (f"<a href='https://rpgherosaga.com/?module=item&action=view&id={iid}'>"
            f"<img src='{ICON}{iid}' alt='{name}'><span>{name}</span></a>")


class TestReceitasDaWiki:
    def test_receitas_empacotadas_validas(self):
        recipes = cp.load_recipes()
        sources = {r.get("source") for r in recipes}
        assert {"Criação", "Troca NPC", "Reform", "Episódios e instâncias"} <= sources
        assert len(recipes) >= 2500  # criações + ~1.800 trocas + Reform + episódios/instâncias
        ids = {r["product_id"] for r in recipes}
        # Singularidade (Time Dimension), Ep. 21 (Yorscalp Crown / Yorscalf), Flush, Muqaddas, Pesadelo
        assert {600054, 400723, 450412, 510105, 550119, 312316} <= ids
        keys = [cp.recipe_key(r) for r in recipes]
        assert len(keys) == len(set(keys))
        for r in recipes:
            assert r["ingredients"] or r["zeny"] > 0
            assert all(i["qty"] > 0 for i in r["ingredients"])

    def test_parser_expande_rowspan_e_tags_sem_fechamento(self):
        html = (
            "<h3>Bionic Pharmacy</h3><table><tr><th>Item<th colspan=2>Ingredientes"
            f"<tr><td>{_item(10, 'Produto A')}<td rowspan=2>1 {_item(1, 'Beaker')}"
            f"<td>2 {_item(2, 'Erva')}"
            f"<tr><td>{_item(11, 'Poção Vitata 500')}<td>3 {_item(3, 'Mel')}</table>"
        )
        recipes = wiki.parse_skill_recipes(html)
        assert [(r["product_id"], r["product_name"]) for r in recipes] == [(10, "Produto A"), (11, "Poção Vitata 500")]
        assert [(i["id"], i["qty"]) for i in recipes[1]["ingredients"]] == [(1, 1), (3, 3)]

    def test_mercado_de_trocas_le_moedas_materiais_e_zeny(self):
        html = (
            "<details><summary><span class=merc-npc-nome>Marquess</span></summary>"
            "<table><tr><th>Item<th>Custo"
            f"<tr><td>{_item(100486, 'Item #100486')}<td>250x {_item(1000367, 'Item #1000367')}<br/>1.500.000 Zeny"
            f"<tr><td>{_item(450121, 'Item #450121')}<td>1.500.000 Zeny"
            "</table></details>"
        )
        a, b = wiki.parse_trade_recipes(html)
        assert (a["source"], a["skill"], a["product_id"], a["product_name"]) == ("Troca NPC", "Marquess", 100486, "")
        assert [(i["id"], i["qty"]) for i in a["ingredients"]] == [(1000367, 250)]
        assert a["zeny"] == 1_500_000
        assert b["ingredients"] == [] and b["zeny"] == 1_500_000

    def test_reform_conta_iniciador_e_item_base(self):
        html = (
            "<table><tr><th>Iniciador<th>Item Base<th>Materiais<th>Item Resultado"
            f"<tr><td>{_item(100591, 'Cube')}<td>+9~20<p>{_item(1438, 'Lança de Cinzas')}"
            f"<td>100 {_item(1000430, 'Upgrade Stone')}<p>100 {_item(6672, 'Fragmento')}"
            f"<td>{_item(530012, 'Thanos Spear-AD')}</table>"
        )
        (r,) = wiki.parse_reform_recipes(html)
        assert r["product_id"] == 530012
        assert [(i["id"], i["qty"]) for i in r["ingredients"]] == [(100591, 1), (1438, 1), (1000430, 100), (6672, 100)]


class TestTrocas:
    def test_zeny_entra_no_custo_e_nome_vem_da_coleta(self):
        troca = {"source": "Troca NPC", "skill": "Marquess", "product_id": 7, "product_name": "",
                 "ingredients": [{"id": 8, "qty": 2, "name": ""}], "zeny": 1000, "yield": 1, "chance": 1}
        prices = {"7": {**_hp(50), "name": "Espada X"}, "8": {"min": 100, "name": "Moeda Y"}}
        (row,) = cp.compute_rows([troca], prices, EMPTY_CFG)
        assert row["source"] == "Troca NPC"
        assert row["product_name"] == "Espada X" and row["ingredients"][0]["name"] == "Moeda Y"
        assert row["batch_cost"] == 1200 and row["profit_unit"] == 3800

    def test_variantes_tem_chaves_distintas(self):
        assert cp.recipe_key({"skill": "S", "product_id": 1}) == "S:1"
        assert cp.recipe_key({"skill": "S", "product_id": 1, "variant": 2}) == "S:1#2"

    def test_coleta_guarda_nome_da_pagina(self):
        prices = cp.collect_prices([RECIPE], lambda iid, name: ([], {"item_card_title": f"Nome {iid}"}))
        assert prices["100"]["name"] == "Nome 100" and prices["100"]["min"] is None

    def test_conteudo_base_com_alternativas_e_custo_rowspan(self):
        # Singularidade: "Arma DIM A ou B" + 1 Projeto (célula de custo com rowspan)
        html = (
            "<h1>Singularidade</h1><h3>Armas Time Dimension</h3>"
            "<table><tr><th>Classe<th>Arma DIM Base (+12 [A])<th>Arma Reformada Obtida<th>Custo"
            f"<tr><td>Abyss Chaser<td>{_item(510075, 'DIM A')}<br/>ou<br/>{_item(510191, 'DIM B')}"
            f"<td>{_item(510139, 'Time Dim')}<td rowspan=2>1x {_item(30046, 'Projeto')}"
            f"<tr><td>Arch Mage<td>{_item(640034, 'DIM C')}<td>{_item(640049, 'Time Dim 2')}</table>"
        )
        rs = wiki.parse_content_recipes(html)
        got = [(r["product_id"], [(i["id"], i["qty"]) for i in r["ingredients"]]) for r in rs]
        assert got == [
            (510139, [(510075, 1), (30046, 1)]),
            (510139, [(510191, 1), (30046, 1)]),
            (640049, [(640034, 1), (30046, 1)]),
        ]
        assert rs[0]["skill"] == "Singularidade · Armas Time Dimension"

    def test_conteudo_corrige_produto_na_coluna_de_custo(self):
        # Ep. 21: coluna "Item" traz o elmo base (+12 Grade) e o produto vem como "+0 <item>"
        html = (
            "<h1>Ep 21</h1><table><tr><th colspan=3>Equipamentos Yorscalp Crown"
            "<tr><th>Item<th>Custo<th>Zeny"
            f"<tr><td>+12 Grade {_item(400110, 'Crown of Beelzebub')}<td>600x {_item(1001618, 'Ticket')}"
            f"<td>+0 {_item(400723, 'Yorscalp Crown')}</table>"
        )
        (r,) = wiki.parse_content_recipes(html)
        assert r["product_id"] == 400723
        assert [(i["id"], i["qty"]) for i in r["ingredients"]] == [(400110, 1), (1001618, 600)]

    def test_conteudo_de_para_com_zeny(self):
        html = (
            "<table><tr><th>De<th><th>Para<th>Materiais<th>Zeny"
            f"<tr><td>{_item(312315, 'Flame Rune 1Lv')}<td>→<td>{_item(312316, 'Flame Rune 2Lv')}"
            f"<td>280x {_item(51121, 'Orbe')}<td>120.000.000 zenys</table>"
        )
        (r,) = wiki.parse_content_recipes(html)
        assert r["product_id"] == 312316 and r["zeny"] == 120_000_000
        assert [(i["id"], i["qty"]) for i in r["ingredients"]] == [(312315, 1), (51121, 280)]

    def test_dedupe_entre_paginas(self):
        a = {"source": "Troca NPC", "skill": "X", "product_id": 1, "zeny": 0, "ingredients": [{"id": 2, "qty": 3}]}
        b = {**a, "source": "Episódios e instâncias", "skill": "Y"}
        assert [r["source"] for r in wiki.dedupe([a, b])] == ["Troca NPC"]


class TestGrade:
    STEP = {"group": "Armas", "from": "Sem grade", "to": "D", "gem_id": 1000325, "gem_name": "Aquamarina",
            "gems": 1, "zeny": 175000, "chance": 0.7, "bonus_id": 1000337, "bonus_name": "Pó",
            "bonus_qty": 1, "breaks": True}

    def test_custo_por_tentativa_e_esperado(self):
        prices = {"1000325": {"min": 25000, "n": 2}, "1000337": {"min": 1000}}
        (g,) = cp.compute_grade_rows([self.STEP], prices, EMPTY_CFG)
        assert g["attempt_cost"] == 200000
        assert g["expected_cost"] == pytest.approx(200000 / 0.7)
        assert g["expected_breaks"] == pytest.approx(0.3 / 0.7)
        assert g["chance_bonus"] == pytest.approx(0.8)
        assert g["bonus_n"] == 10  # 1 pó por +1% → 10 pós para +10%
        assert g["expected_cost_bonus"] == pytest.approx(210000 / 0.8)
        (g3,) = cp.compute_grade_rows([{**self.STEP, "bonus_qty": 3}], prices, EMPTY_CFG)
        assert g3["bonus_n"] == 30 and g3["expected_cost_bonus"] == pytest.approx(230000 / 0.8)

    def test_preco_manual_da_gema_e_sem_preco(self):
        (g,) = cp.compute_grade_rows([self.STEP], {}, {"manual_prices": {"1000325": 5000}})
        assert g["attempt_cost"] == 180000 and g["gem_source"] == "manual"
        (g,) = cp.compute_grade_rows([self.STEP], {}, EMPTY_CFG)
        assert g["attempt_cost"] is None and g["expected_cost"] is None

    def test_passos_de_grade_empacotados_e_coletados(self):
        steps = cp.load_grade_steps()
        assert {s["gem_id"] for s in steps} >= {1000325, 1000326, 1000327, 1000328, 70003, 70004}
        prices = cp.collect_prices([], lambda iid, name: ([{"price": 9, "sale_type": "zeny"}], {}),
                                   extra_names=cp.grade_item_names(steps))
        assert {"1000325", "1000337", "70005"} <= set(prices)


class TestHeroPoints:
    @staticmethod
    def _p(**cur):
        return {"c": {k: {"min": v, "med": v, "n": 1, "q": 1} for k, v in cur.items()}}

    def test_cotacao_estimada_pela_mediana(self):
        prices = {"1": self._p(zeny=1000, hero_points=10), "2": self._p(zeny=3000, hero_points=10),
                  "3": self._p(zeny=2000, hero_points=10), "4": self._p(zeny=9_999_999, hero_points=1)}
        rates = cp.estimate_rates(prices)
        assert rates["hero_points"] == pytest.approx((200 + 300) / 2)  # mediana de 100, 200, 300, 9.999.999
        assert rates["rmt"] is None  # menos de 3 itens nas duas moedas

    def test_material_so_em_hp_entra_convertido(self):
        prices = {"1": self._p(hero_points=350), "2": self._p(zeny=25),
                  "100": self._p(zeny=100000)}
        cfg = {"manual_prices": {}, "recipes": {}, "rates": {"hero_points": 100}}
        (row,) = cp.compute_rows([RECIPE], prices, cfg)
        ing = {i["id"]: i for i in row["ingredients"]}
        assert ing[1]["unit_price"] == 35000 and ing[1]["source"] == "mercado (HP)"
        assert row["batch_cost"] == 10 * 35000 + 2 * 25

    def test_usa_a_moeda_mais_barata_convertida(self):
        prices = {"1": self._p(zeny=5000, hero_points=10)}
        cfg = {"manual_prices": {}, "rates": {"hero_points": 100}}
        price, src = cp._Pricer(prices, cfg).price(1)
        assert (price, src) == (1000, "mercado (HP)")

    def test_sem_cotacao_hp_fica_sem_preco(self):
        price, src = cp._Pricer({"1": self._p(hero_points=10)}, {"manual_prices": {}}).price(1)
        assert price is None

    def test_relatorio_antigo_so_zeny_continua_valendo(self):
        price, _ = cp._Pricer({"1": {"min": 77, "n": 1}}, {"manual_prices": {}}).price(1)
        assert price == 77

