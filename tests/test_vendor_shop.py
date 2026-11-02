"""Grade de encantamento (D…SS) no viewshop e nas lojas do item."""

from gdz_monitor.services.market.my_shops import diff_shop, snapshot_from_shop
from gdz_monitor.services.market.vendor_shop import (
    annotate_stores_with_grade,
    normalize_grade,
    parse_viewshop_html,
)

# Recorte do HTML real do viewshop (coluna «Grade» entre Refinamento e Slots).
VIEWSHOP_HTML = """
<div class="vendor-details"><div class="vendor-name">Baratim</div></div>
<table class="items-table"><thead><tr>
<th>ID</th><th>Nome</th><th>Refinamento</th><th>Grade</th><th>Slots</th>
<th>Slot 1</th><th>Slot 2</th><th>Slot 3</th><th>Slot 4</th>
<th>Encantamento Lapine</th><th>Preço</th><th>Quantidade</th>
</tr></thead><tbody>
<tr><td class="item-id"><a href="/?module=item&action=view&id=70002">70002</a></td>
<td><div class="item-name-cell"><a href="/?module=item&action=view&id=70002">Super Mega-Elunium</a></div></td>
<td><span class="not-applicable">Nenhum</span></td>
<td><span class="not-applicable">Nenhum</span></td>
<td>Nenhum</td><td>Nenhum</td><td>Nenhum</td><td>Nenhum</td><td>Nenhum</td>
<td>Nenhum</td><td>8,999 c</td><td class="item-amount">2</td></tr>
<tr><td class="item-id"><a href="/?module=item&action=view&id=470176">470176</a></td>
<td><div class="item-name-cell"><a href="/?module=item&action=view&id=470176">Death Rune Boots</a></div></td>
<td><div class="item-refine"><strong>+11</strong></div></td>
<td><div class="item-grade grade-b"><img src="/data/grade/Gradeb.png" alt="Grade B" /><strong>B</strong></div></td>
<td>[1]</td><td>Nenhum</td><td>Nenhum</td><td>Nenhum</td><td>Nenhum</td>
<td>Lapine X</td><td>100,000 c</td><td class="item-amount">1</td></tr>
</tbody></table>
"""


def test_viewshop_le_grade_e_vazio_sem_grade():
    d = parse_viewshop_html(VIEWSHOP_HTML)
    assert [i["grade"] for i in d["items"]] == ["", "B"]
    # a coluna Grade não desloca as demais
    boots = d["items"][1]
    assert boots["refinement"] == 11 and boots["slots"] == "[1]"
    assert boots["random_options"] == "Lapine X" and boots["price_text"] == "100,000 c"


def test_normalize_grade_aceita_so_grades_validas():
    assert [normalize_grade(g) for g in ("ss", "Grade A", " r ", "Nenhum", "", None, "E")] == [
        "SS", "A", "R", "", "", "", ""]


def test_annotate_casa_loja_por_refino_e_preco():
    shops = {
        1: {"ok": True, "items": [
            {"item_id": 470176, "refinement": 11, "price_text": "100,000 c", "grade": "B"},
            {"item_id": 470176, "refinement": 11, "price_text": "100,000 c", "grade": "SS"},
            {"item_id": 999, "refinement": 0, "price_text": "5 c", "grade": "A"},
        ]},
        2: {"ok": False},
    }
    stores = [
        {"vendor_id": 1, "refinement": 11, "price": 100000.0},
        {"vendor_id": 1, "refinement": 11, "price": 100000.0},
        {"vendor_id": 1, "refinement": 7, "price": 100000.0},
        {"vendor_id": 2, "refinement": 0, "price": 10.0},
        {"refinement": 0, "price": 10.0},
    ]
    annotate_stores_with_grade(470176, stores, fetch_shop_fn=lambda vid: shops[vid])
    assert [s.get("grade") for s in stores] == ["B", "SS", "", "", ""]


def test_annotate_grade_cancelado_nao_abre_lojas():
    abertas = []
    stores = [{"vendor_id": 1, "refinement": 0, "price": 1.0}, {"vendor_id": 2, "refinement": 0, "price": 1.0}]
    annotate_stores_with_grade(
        470176, stores, fetch_shop_fn=lambda vid: abertas.append(vid) or {"ok": False},
        cancelled=lambda: True,
    )
    assert abertas == []
    assert [s.get("grade") for s in stores] == ["", ""]


def test_my_shops_snapshot_e_diff_carregam_grade():
    shop = {"items": [{"item_id": 470176, "item_name": "Death Rune Boots", "refinement": 11,
                       "price_text": "100,000 c", "quantity": 1, "grade": "B"}]}
    snap = snapshot_from_shop(shop)
    rows = diff_shop(snap, snapshot_from_shop({"items": []}))["rows"]
    assert rows[0]["grade"] == "B" and rows[0]["sold_qty"] == 1


def test_loja_lida_pela_grade_abre_sem_ir_ao_site(monkeypatch):
    import gdz_monitor.services.market.vendor_shop as vs

    monkeypatch.setattr(vs, "_recent_shops", {})
    shop = {"ok": True, "items": [{"item_id": 470176, "refinement": 0, "price_text": "1 c", "grade": "B"}]}
    annotate_stores_with_grade(470176, [{"vendor_id": 7, "refinement": 0, "price": 1.0}],
                               fetch_shop_fn=lambda vid: shop)
    monkeypatch.setattr(vs, "fetch_vendor_shop", lambda *a, **k: (_ for _ in ()).throw(AssertionError("foi ao site")))
    assert vs.fetch_vendor_shop_for_view(7)["items"][0]["grade"] == "B"
    # Leitura velha (além do TTL) volta ao site.
    monkeypatch.setattr(vs, "fetch_vendor_shop", lambda *a, **k: {"ok": True, "items": []})
    assert vs.fetch_vendor_shop_for_view(7, max_age=-1)["items"] == []


def test_grade_espera_a_loja_aberta_na_tela_e_le_mais_baratas_primeiro(monkeypatch):
    import threading

    import gdz_monitor.services.market.vendor_shop as vs

    monkeypatch.setattr(vs, "_recent_shops", {})
    ordem, liberar = [], threading.Event()

    def tela(vid, **_):
        ordem.append(("tela", vid))
        liberar.wait(5)
        return {"ok": True, "items": []}

    monkeypatch.setattr(vs, "fetch_vendor_shop", tela)
    t = threading.Thread(target=vs.fetch_vendor_shop_for_view, args=(99,))
    t.start()
    while not ordem:
        pass
    stores = [{"vendor_id": 1, "price": 50.0}, {"vendor_id": 2, "price": 10.0}]
    g = threading.Thread(target=annotate_stores_with_grade, args=(470176, stores),
                         kwargs={"fetch_shop_fn": lambda vid: ordem.append(("grade", vid)) or {}, "max_workers": 1})
    g.start()
    g.join(0.3)
    assert ordem == [("tela", 99)]  # grade parada enquanto a loja da tela carrega
    liberar.set()
    t.join(5)
    g.join(5)
    assert ordem == [("tela", 99), ("grade", 2), ("grade", 1)]
