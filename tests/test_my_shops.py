"""Testes das regras puras de "Minhas Lojas" (baseline × snapshot, vendas e lucro)."""

from gdz_monitor.services.market.my_shops import (
    diff_shop,
    is_new_session,
    item_key,
    locate_shop,
    parse_vendor_ref,
    same_char,
    shop_summary,
    snapshot_from_shop,
)
from gdz_monitor.services.market.vendor_shop import parse_vending_index_html


def loja(itens) -> dict:
    return {"ok": True, "items": itens}


def linha(item_id=501, nome="Poção Vermelha", qtd=10, preco="1.500", refino=0, **extra) -> dict:
    base = {
        "item_id": item_id,
        "item_name": nome,
        "icon_url": "",
        "refinement": refino,
        "slot1": "",
        "slot2": "",
        "slot3": "",
        "slot4": "",
        "random_options": "",
        "price_text": preco,
        "quantity": qtd,
    }
    base.update(extra)
    return base


class TestParseVendorRef:
    def test_id_puro(self):
        assert parse_vendor_ref("123") == 123
        assert parse_vendor_ref(" 45 ") == 45

    def test_link_viewshop(self):
        url = "https://herosaga.com.br/?module=vending&action=viewshop&id=789"
        assert parse_vendor_ref(url) == 789

    def test_invalido(self):
        assert parse_vendor_ref("") is None
        assert parse_vendor_ref(None) is None
        assert parse_vendor_ref("0") is None
        assert parse_vendor_ref("minha loja") is None
        assert parse_vendor_ref("?module=vending&action=viewshop") is None


class TestItemKey:
    def test_refino_diferente_gera_chave_diferente(self):
        a = linha(refino=0)
        b = linha(refino=7)
        assert item_key(a) != item_key(b)

    def test_preco_diferente_gera_chave_diferente(self):
        a = linha(preco="1.500")
        b = linha(preco="2.000")
        assert item_key(a) != item_key(b)

    def test_carta_diferente_gera_chave_diferente(self):
        a = linha(slot1="Carta Poring")
        b = linha(slot1="Carta Lunatic")
        assert item_key(a) != item_key(b)

    def test_slot_vazio_normalizado(self):
        a = linha(slot1="Nenhum")
        b = linha(slot1="")
        assert item_key(a) == item_key(b)


class TestSnapshotFromShop:
    def test_converte_preco_texto_em_numero(self):
        snap = snapshot_from_shop(loja([linha(preco="350.000", qtd=3)]))
        (entry,) = snap["items"].values()
        assert entry["unit_price"] == 350000.0
        assert entry["quantity"] == 3

    def test_linhas_iguais_somam_quantidade(self):
        snap = snapshot_from_shop(loja([linha(qtd=4), linha(qtd=6)]))
        assert len(snap["items"]) == 1
        (entry,) = snap["items"].values()
        assert entry["quantity"] == 10

    def test_loja_vazia(self):
        snap = snapshot_from_shop(loja([]))
        assert snap["items"] == {}


class TestDiffShop:
    def test_venda_parcial(self):
        base = snapshot_from_shop(loja([linha(qtd=10, preco="1.000")]))
        atual = snapshot_from_shop(loja([linha(qtd=7, preco="1.000")]))
        d = diff_shop(base, atual)
        (row,) = d["rows"]
        assert row["sold_qty"] == 3
        assert row["current_qty"] == 7
        assert row["revenue"] == 3000.0
        assert d["totals"]["pct_sold"] == 0.3

    def test_item_removido_vendeu_tudo(self):
        base = snapshot_from_shop(loja([linha(qtd=5, preco="2.000")]))
        atual = snapshot_from_shop(loja([]))
        d = diff_shop(base, atual)
        (row,) = d["rows"]
        assert row["sold_qty"] == 5
        assert row["current_qty"] == 0
        assert row["revenue"] == 10000.0
        assert d["totals"]["pct_sold"] == 1.0

    def test_reposicao_nao_conta_venda_negativa(self):
        base = snapshot_from_shop(loja([linha(qtd=5)]))
        atual = snapshot_from_shop(loja([linha(qtd=12)]))
        d = diff_shop(base, atual)
        (row,) = d["rows"]
        assert row["sold_qty"] == 0
        assert row["restocked"] is True
        assert d["totals"]["restocked_any"] is True

    def test_item_novo_marcado(self):
        base = snapshot_from_shop(loja([linha(qtd=5)]))
        atual = snapshot_from_shop(loja([linha(qtd=5), linha(item_id=502, nome="Elu", qtd=3)]))
        d = diff_shop(base, atual)
        novo = next(r for r in d["rows"] if r["item_id"] == 502)
        assert novo["new_item"] is True
        assert novo["sold_qty"] == 0
        assert d["totals"]["restocked_any"] is True

    def test_lucro_com_custo(self):
        base = snapshot_from_shop(loja([linha(qtd=10, preco="1.000")]))
        atual = snapshot_from_shop(loja([linha(qtd=4, preco="1.000")]))
        key = next(iter(base["items"]))
        d = diff_shop(base, atual, costs={key: 600})
        (row,) = d["rows"]
        assert row["sold_qty"] == 6
        assert row["cost_spent"] == 3600.0
        assert row["profit"] == 6000.0 - 3600.0
        assert d["totals"]["profit"] == 2400.0
        assert d["totals"]["has_costs"] is True

    def test_sem_custo_lucro_indefinido_na_linha(self):
        base = snapshot_from_shop(loja([linha(qtd=10)]))
        atual = snapshot_from_shop(loja([linha(qtd=8)]))
        d = diff_shop(base, atual)
        (row,) = d["rows"]
        assert row["unit_cost"] is None
        assert row["profit"] is None
        assert d["totals"]["has_costs"] is False
        # sem custos, "lucro" total = arrecadado
        assert d["totals"]["profit"] == d["totals"]["revenue"]

    def test_refinos_diferentes_sao_linhas_distintas(self):
        base = snapshot_from_shop(loja([
            linha(item_id=1101, nome="Espada", qtd=1, refino=7, preco="900.000"),
            linha(item_id=1101, nome="Espada", qtd=1, refino=9, preco="5.000.000"),
        ]))
        atual = snapshot_from_shop(loja([
            linha(item_id=1101, nome="Espada", qtd=1, refino=9, preco="5.000.000"),
        ]))
        d = diff_shop(base, atual)
        assert len(d["rows"]) == 2
        vendida = next(r for r in d["rows"] if r["refinement"] == 7)
        restante = next(r for r in d["rows"] if r["refinement"] == 9)
        assert vendida["sold_qty"] == 1
        assert vendida["revenue"] == 900000.0
        assert restante["sold_qty"] == 0

    def test_valor_total_em_estoque(self):
        base = snapshot_from_shop(loja([
            linha(qtd=10, preco="1.000"),
            linha(item_id=502, nome="Elu", qtd=3, preco="50.000"),
        ]))
        atual = snapshot_from_shop(loja([
            linha(qtd=4, preco="1.000"),
            linha(item_id=502, nome="Elu", qtd=3, preco="50.000"),
        ]))
        d = diff_shop(base, atual)
        # o que ainda está à venda: 4×1.000 + 3×50.000 (vendidos não entram)
        assert d["totals"]["stock_value"] == 154000.0

    def test_baseline_vazio(self):
        d = diff_shop({}, {})
        assert d["rows"] == []
        assert d["totals"]["pct_sold"] == 0.0
        assert d["totals"]["stock_value"] == 0


class TestShopSummary:
    def test_resumo_usa_ultimo_snapshot(self):
        base = snapshot_from_shop(loja([linha(qtd=10, preco="1.000")]))
        atual = snapshot_from_shop(loja([linha(qtd=2, preco="1.000")]))
        entry = {
            "vendor_id": 42,
            "char_name": "MeuChar",
            "shop_title": "Vendo barato",
            "currency": "zeny",
            "status": "open",
            "baseline": base,
            "last_snapshot": atual,
            "costs": {},
        }
        s = shop_summary(entry)
        assert s["vendor_id"] == 42
        assert s["totals"]["sold_qty"] == 8
        assert s["totals"]["revenue"] == 8000.0
        # o card mostra os itens direto — o resumo tem de trazer as linhas
        assert len(s["items"]) == 1
        assert s["items"][0]["item_name"] == "Poção Vermelha"
        assert s["items"][0]["sold_qty"] == 8
        assert s["items"][0]["current_qty"] == 2

    def test_sem_snapshot_usa_baseline(self):
        base = snapshot_from_shop(loja([linha(qtd=10)]))
        entry = {"vendor_id": 1, "baseline": base, "costs": {}}
        s = shop_summary(entry)
        assert s["totals"]["sold_qty"] == 0
        assert s["totals"]["current_qty"] == 10


class TestSameChar:
    def test_ignora_caixa_e_espacos(self):
        assert same_char("Meu  Char", "meu char")

    def test_nome_parecido_nao_casa(self):
        # o filtro do site casa por trecho: "Emo Vendas 2" não é "Emo Vendas 1"
        assert not same_char("Emo Vendas 1", "Emo Vendas 2")

    def test_desconhecido_nunca_casa(self):
        assert not same_char("—", "—")
        assert not same_char("", "")


class TestIsNewSession:
    def test_mesmo_estoque_apos_reinicio_continua(self):
        base = snapshot_from_shop(loja([linha(qtd=10), linha(item_id=502, nome="Elu", qtd=3)]))
        atual = snapshot_from_shop(loja([linha(qtd=6), linha(item_id=502, nome="Elu", qtd=3)]))
        assert is_new_session(base, atual) is False

    def test_vendeu_tudo_continua(self):
        base = snapshot_from_shop(loja([linha(qtd=10)]))
        assert is_new_session(base, snapshot_from_shop(loja([]))) is False

    def test_estoque_diferente_recomeca(self):
        base = snapshot_from_shop(loja([linha(qtd=10)]))
        atual = snapshot_from_shop(loja([
            linha(item_id=601, nome="A", qtd=1),
            linha(item_id=602, nome="B", qtd=1),
            linha(qtd=10),
        ]))
        assert is_new_session(base, atual) is True


def _vitrine(nome, itens=None, ok=True):
    return {"ok": ok, "vendor_name": nome, "items": itens if itens is not None else [linha()]}


class TestLocateShop:
    def _fakes(self, lojas: dict, busca: list):
        chamadas = {"fetch": [], "search": []}

        def fetch(vid):
            chamadas["fetch"].append(vid)
            return lojas.get(vid, {"ok": False, "error": "Não foi possível carregar a loja."})

        def search(nome):
            chamadas["search"].append(nome)
            return list(busca)

        return fetch, search, chamadas

    def test_id_salvo_valido_nao_pesquisa(self):
        fetch, search, ch = self._fakes({100: _vitrine("Meu Char")}, [])
        r = locate_shop({"vendor_id": 100, "char_name": "Meu Char"}, fetch_shop=fetch, search_vendor_ids=search)
        assert r["ok"] and r["vendor_id"] == 100 and r["relinked"] is False
        assert ch["search"] == []

    def test_servidor_reiniciou_reencontra_pelo_nome(self):
        # ID 100 sumiu; a busca por nome traz um homônimo parcial (205) e a loja certa (300)
        fetch, search, ch = self._fakes(
            {205: _vitrine("Meu Char 2"), 300: _vitrine("Meu Char")}, [205, 300]
        )
        r = locate_shop({"vendor_id": 100, "char_name": "Meu Char"}, fetch_shop=fetch, search_vendor_ids=search)
        assert r["ok"] and r["vendor_id"] == 300 and r["relinked"] is True
        assert ch["search"] == ["Meu Char"]

    def test_id_reaproveitado_por_outro_personagem(self):
        # o ID antigo abre, mas agora é a loja de outro jogador — não pode ser aceita
        fetch, search, _ = self._fakes(
            {100: _vitrine("Outro Jogador"), 300: _vitrine("Meu Char")}, [300]
        )
        r = locate_shop({"vendor_id": 100, "char_name": "Meu Char"}, fetch_shop=fetch, search_vendor_ids=search)
        assert r["vendor_id"] == 300 and r["relinked"] is True

    def test_personagem_sem_loja_aberta(self):
        fetch, search, _ = self._fakes({}, [])
        r = locate_shop({"vendor_id": 100, "char_name": "Meu Char"}, fetch_shop=fetch, search_vendor_ids=search)
        assert r["ok"] is False
        assert "Meu Char" in r["error"]

    def test_ignora_id_ja_monitorado(self):
        fetch, search, _ = self._fakes({300: _vitrine("Meu Char")}, [300])
        r = locate_shop({"vendor_id": 100, "char_name": "Meu Char"}, fetch_shop=fetch,
                        search_vendor_ids=search, taken_ids=[300])
        assert r["ok"] is False

    def test_sem_nome_salvo_nao_pesquisa(self):
        fetch, search, ch = self._fakes({}, [300])
        r = locate_shop({"vendor_id": 100, "char_name": "—"}, fetch_shop=fetch, search_vendor_ids=search)
        assert r["ok"] is False and ch["search"] == []

    def test_cadastro_so_pelo_nome(self):
        fetch, search, ch = self._fakes({300: _vitrine("Meu Char")}, [300])
        r = locate_shop({"char_name": "Meu Char"}, fetch_shop=fetch, search_vendor_ids=search)
        assert r["ok"] and r["vendor_id"] == 300
        assert ch["fetch"] == [300]


class TestParseVendingIndex:
    def test_extrai_ids_das_lojas(self):
        html = """
        <table><tr><th>Título</th><th>Mapa</th><th>X</th><th>Y</th><th>Venda por</th></tr>
          <tr><td><a href="/?module=vending&amp;action=viewshop&amp;id=90909">[HP] Cafeteria</a></td>
              <td>market_02</td><td>134</td><td>218</td><td>Hero Points</td></tr>
          <tr><td><a href="/?module=vending&action=viewshop&id=91552">[Zeny] Potions</a></td>
              <td>market_02</td><td>134</td><td>224</td><td>ZENY</td></tr>
        </table>
        <a href="/?module=item&action=view&id=501">não é loja</a>"""
        assert parse_vending_index_html(html) == [90909, 91552]

    def test_vazio(self):
        assert parse_vending_index_html("") == []


def test_market_low_for_rows_ignora_propria_loja_moeda_e_refino():
    from gdz_monitor.services.market.my_shops import market_low_for_rows

    rows = [
        {"key": "a", "item_id": 501, "refinement": 0, "unit_price": 1000},
        {"key": "b", "item_id": 2001, "refinement": 7, "unit_price": 5000},
        {"key": "c", "item_id": 999, "refinement": 0, "unit_price": 10},
    ]
    stores = {
        501: [
            {"char_name": "Meu Char", "price": 500, "sale_type": "zeny", "vendor_id": 1},
            {"char_name": "Outro", "price": 800, "sale_type": "zeny", "vendor_id": 2},
            {"char_name": "Barato RMT", "price": 1, "sale_type": "rmt", "vendor_id": 3},
        ],
        2001: [
            {"char_name": "Ref Baixo", "price": 100, "sale_type": "zeny", "refinement": 4},
            {"char_name": "Ref Alto", "price": 6000, "sale_type": "zeny", "refinement": 9},
        ],
    }
    out = market_low_for_rows(rows, stores, "zeny", own_char="meu char", own_vendor_id=1)

    assert out["a"]["min_price"] == 800 and out["a"]["is_lowest"] is False
    assert out["b"]["min_price"] == 6000 and out["b"]["is_lowest"] is True
    assert out["c"]["min_price"] is None and out["c"]["is_lowest"] is True
