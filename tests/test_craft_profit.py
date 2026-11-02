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
PRICES = {
    "1": {"min": 10, "med": 12, "n": 3, "q": 40},
    "2": {"min": 25, "med": 25, "n": 1, "q": 5},
    "100": {"min": 100, "med": 120, "n": 4, "q": 9},
}
EMPTY_CFG = {"manual_prices": {}, "recipes": {}}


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
        cfg = {"manual_prices": {"2": 5}, "recipes": {cp.recipe_key(RECIPE): {"yield": 10, "chance": 1.0}}}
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
        prices = {**PRICES, "200": {"min": 1000, "n": 1, "q": 1}}
        rows = cp.compute_rows([RECIPE, bad, other], prices, EMPTY_CFG)
        assert [r["product_id"] for r in rows] == [200, 100, 300]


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
        assert set(report["prices"]) == {"1", "2", "100"}
        assert not cp.report_is_stale(report)
        assert cp.report_is_stale({})


class TestReceitasDaWiki:
    def test_receitas_empacotadas_validas(self):
        recipes = cp.load_recipes()
        assert len(recipes) >= 80
        keys = [cp.recipe_key(r) for r in recipes]
        assert len(keys) == len(set(keys))
        for r in recipes:
            assert r["ingredients"] and all(i["qty"] > 0 for i in r["ingredients"])

    def test_parser_expande_rowspan_e_tags_sem_fechamento(self):
        icon = "https://rpgherosaga.com/?module=image&action=processicon&id="
        html = (
            "<h3>Bionic Pharmacy</h3><table><tr><th>Item<th colspan=2>Ingredientes"
            f"<tr><td><img src='{icon}10'>Produto A<td rowspan=2>1 <img src='{icon}1'>Beaker"
            f"<td>2 <img src='{icon}2'>Erva"
            f"<tr><td><img src='{icon}11'>Poção Vitata 500<td>3 <img src='{icon}3'>Mel</table>"
        )
        recipes = wiki.parse_recipes(html)
        assert [(r["product_id"], r["product_name"]) for r in recipes] == [(10, "Produto A"), (11, "Poção Vitata 500")]
        assert [(i["id"], i["qty"]) for i in recipes[1]["ingredients"]] == [(1, 1), (3, 3)]
