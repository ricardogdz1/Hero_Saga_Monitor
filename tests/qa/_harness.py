"""Harness de QA: exercita a classe ``Api`` real num processo isolado.

Executado em subprocesso pelos testes de ``tests/qa`` (nunca importar no
processo do pytest): o caminho do banco (``core/database.py``) e os ``~/herosaga_*.json``
antigos (migração) são resolvidos no import, por isso o ambiente temporário precisa
estar definido antes de importar o pacote.

Garantias do ambiente:
- ``USERPROFILE``/``HOME``/``LOCALAPPDATA`` apontam para um diretório temporário (passado pelo teste);
- ``GDZ_MONITOR_DB`` aponta para um banco dentro desse diretório — o banco real nunca é tocado;
- rede bloqueada (``socket.connect`` levanta ``OSError``) — nada sai da máquina;
- worker de alertas não é iniciado (sem e-mails nem threads).

Uso: python tests/qa/_harness.py <cenário>   → imprime JSON após ``@@QA@@``.
"""
from __future__ import annotations

import inspect
import json
import logging
import os
import socket
import sys
import threading
import time
import traceback
from io import BytesIO

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)

if not os.environ.get("GDZ_QA_HOME"):
    sys.exit("GDZ_QA_HOME não definido — o harness só roda com HOME isolado.")
_qa_home = os.path.abspath(os.environ["GDZ_QA_HOME"])
_qa_db = os.path.abspath(os.environ.get("GDZ_MONITOR_DB") or "")
if not os.environ.get("GDZ_MONITOR_DB") or os.path.dirname(_qa_db) != _qa_home:
    sys.exit("GDZ_MONITOR_DB deve apontar para um banco dentro de GDZ_QA_HOME — o harness não usa o banco real.")


def _no_network(*_a, **_k):
    raise OSError("rede bloqueada no QA")


socket.socket.connect = _no_network  # type: ignore[assignment]
logging.disable(logging.CRITICAL)

import gdz_monitor.app.api as api_mod  # noqa: E402
from gdz_monitor.core import database as _database  # noqa: E402

if os.path.abspath(_database.DB_FILE) != _qa_db:
    sys.exit(f"banco fora do QA: {_database.DB_FILE}")

_orig_worker = api_mod.get_alert_worker


def _idle_worker(*a, **k):
    w = _orig_worker(*a, **k)
    w.start = lambda *a, **k: None
    return w


api_mod.get_alert_worker = _idle_worker

_orig_craft_runner = api_mod.get_craft_runner


def _idle_craft_runner(*a, **k):
    runner = _orig_craft_runner(*a, **k)
    runner.start_daily = lambda *a, **k: None  # sem agendamento diário no QA
    return runner


api_mod.get_craft_runner = _idle_craft_runner


def _safe_json(value):
    """Garante que a resposta atravessa a ponte JS (JSON estrito, sem NaN)."""
    json.dumps(value, allow_nan=False)
    return value


class Recorder:
    def __init__(self) -> None:
        self.steps: list[dict] = []

    def call(self, label: str, fn, *, expect_ok: bool | None = True):
        entry: dict = {"label": label}
        try:
            res = fn()
            _safe_json(res)
            entry["ok"] = res.get("ok") if isinstance(res, dict) else None
            entry["error"] = res.get("error") if isinstance(res, dict) else None
            if expect_ok is True and entry["ok"] is False:
                entry["fail"] = f"esperado ok, veio erro: {entry['error']}"
            if expect_ok is False and entry["ok"] is not False:
                entry["fail"] = "esperado ok=False (validação), veio sucesso"
            self.steps.append(entry)
            return res
        except Exception as exc:  # noqa: BLE001
            entry["fail"] = f"exceção {type(exc).__name__}: {exc}"
            entry["trace"] = traceback.format_exc()[-1200:]
            self.steps.append(entry)
            return None

    def check(self, label: str, cond: bool, detail: str = "") -> None:
        self.steps.append({"label": label, **({} if cond else {"fail": detail or "condição falsa"})})


# ── Cenários ──────────────────────────────────────────────────────────────


def scenario_signatures() -> dict:
    """Assinaturas públicas da Api (para validar chamadas do app.js)."""
    out = {}
    for name, fn in inspect.getmembers(api_mod.Api, inspect.isfunction):
        if name.startswith("_"):
            continue
        target = inspect.unwrap(fn)
        # decorators sem functools.wraps (ex.: _catch_herosaga_auth): original no closure
        if target.__code__.co_name == "wrapper" and target.__closure__:
            target = next(
                (c.cell_contents for c in target.__closure__ if inspect.isfunction(c.cell_contents)),
                target,
            )
        params = list(inspect.signature(target).parameters.values())[1:]
        positional = [p for p in params if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)]
        out[name] = {
            "required": sum(1 for p in positional if p.default is p.empty),
            "max": len(positional),
            "varargs": any(p.kind == p.VAR_POSITIONAL for p in params),
        }
    return {"signatures": out}


def scenario_smoke() -> dict:
    """Fluxos principais de cada página, com dados válidos e inválidos."""
    api = api_mod.Api()
    r = Recorder()

    # Leitura de todas as páginas (o que a UI chama ao abrir cada rota)
    for label in (
        "get_settings", "get_home", "get_monitored_list", "get_searches", "get_alerts",
        "loot_get", "build_meta", "build_list", "mvp_check_spawns", "my_shops_list",
        "drop_calc_get_catalog", "drop_calc_get_buff_catalog", "drop_calc_get_state",
        "drop_calc_get_item_meta",
    ):
        r.call(label, getattr(api, label))
    r.call("get_alert_notifications", lambda: api.get_alert_notifications(False, 50))
    r.call("mvp_cards todos", lambda: api.mvp_cards("todos", ""))
    r.call("mvp_cards ativos", lambda: api.mvp_cards("ativos", ""))
    r.call("mvp_cards busca", lambda: api.mvp_cards("todos", "baphomet"))

    # Home: categorias e itens
    r.call("add_category", lambda: api.add_category("QA Categoria"))
    home = r.call("get_home após add_category", api.get_home)
    r.check("categoria criada aparece na Home", "QA Categoria" in json.dumps(home, ensure_ascii=False))
    r.call("add_category vazia rejeitada", lambda: api.add_category("   "), expect_ok=False)
    r.call("add_item", lambda: api.add_item({"id": 501, "name": "Poção Vermelha", "category": "QA Categoria",
                                            "item_icon_url": "x", "prices": {"zeny": 50}}))
    r.check("item adicionado está monitorado",
            any(int(m.get("id", 0)) == 501 for m in api_mod.load_data().get("monitored") or []))
    r.call("add_item duplicado rejeitado", lambda: api.add_item({"id": 501, "name": "x", "item_icon_url": "x"}),
           expect_ok=False)
    r.call("place_item", lambda: api.place_item(501, "Gerais", 0), expect_ok=None)
    r.call("remove_item", lambda: api.remove_item(501), expect_ok=None)
    r.check("item removido", not any(int(m.get("id", 0)) == 501 for m in api_mod.load_data().get("monitored") or []))
    r.call("remove_category", lambda: api.remove_category("QA Categoria"), expect_ok=None)

    # Seleção múltipla: vários itens removidos numa chamada só
    r.call("add_category p/ lote", lambda: api.add_category("QA Lote"))
    for iid in (601, 602, 603):
        r.call(f"add_item {iid}", lambda i=iid: api.add_item({"id": i, "name": f"Item {i}", "category": "Gerais",
                                                               "item_icon_url": "x"}))
    r.call("remove_items", lambda: api.remove_items([601, "602"]), expect_ok=None)
    ids = {int(m.get("id", 0)) for m in api_mod.load_data().get("monitored") or []}
    r.check("remove_items apaga só os selecionados", 601 not in ids and 602 not in ids and 603 in ids, str(ids))
    r.call("remove_items vazio", lambda: api.remove_items([]), expect_ok=None)

    # Excluir a categoria apaga os itens dela (não manda mais para Gerais)
    r.call("add_item na categoria", lambda: api.add_item({"id": 604, "name": "Item 604", "category": "QA Lote",
                                                          "item_icon_url": "x"}))
    r.call("remove_category com itens", lambda: api.remove_category("QA Lote"), expect_ok=None)
    ids = {int(m.get("id", 0)) for m in api_mod.load_data().get("monitored") or []}
    r.check("itens da categoria removida somem", 604 not in ids and 603 in ids, str(ids))
    r.call("remove_items limpeza", lambda: api.remove_items([603]), expect_ok=None)

    # Alertas (sem rede: cria com preços vazios)
    r.call("add_alert", lambda: api.add_alert({"item_id": 501, "name": "Poção Vermelha", "price": 100,
                                              "sale_type": "zeny"}))
    r.call("add_alert refino inválido", lambda: api.add_alert({"item_id": 501, "price": 1, "refinement": "21"}),
           expect_ok=False)
    r.call("add_alert valor zero", lambda: api.add_alert({"item_id": 501, "price": 0}), expect_ok=False)
    alerts = r.call("get_alerts após add", api.get_alerts) or {}
    r.check("alerta criado", alerts.get("total") == 1, f"total={alerts.get('total')}")
    for it in alerts.get("items") or []:
        r.call(f"remove_alert {it.get('key')}", lambda k=it.get("key"): api.remove_alert(k))
    r.call("mark_alert_notifications_read", lambda: api.mark_alert_notifications_read(None), expect_ok=None)

    # Auto Loot
    g = r.call("loot_add_group", api.loot_add_group) or {}
    num = (g.get("groups") or [{}])[-1].get("number", 1)
    r.call("loot_rename", lambda: api.loot_rename(num, "QA Grupo"))
    r.call("loot_add", lambda: api.loot_add(num, {"id": 4001, "name": "Carta Poring"}))
    r.call("loot_remove", lambda: api.loot_remove(num, 4001))
    r.call("loot_delete_group", lambda: api.loot_delete_group(num))

    # Build
    saved = r.call("build_save", lambda: api.build_save({"name": "QA build", "cells": {}, "stats": {}})) or {}
    bid = saved.get("id")
    r.check("build_save devolve id", bool(bid))
    if bid:
        r.call("build_load", lambda: api.build_load(bid))
        r.call("build_set_primary", lambda: api.build_set_primary(bid))
        r.call("build_delete", lambda: api.build_delete(bid))
    r.call("build_load inexistente", lambda: api.build_load("nao-existe"), expect_ok=False)
    r.call("build_resolve texto rejeitado", lambda: api.build_resolve("Carta Poring", 0), expect_ok=False)
    r.call("build_prices vazio", lambda: api.build_prices({}, 0))

    # Calc. Drop — todos os mapas abrem e todas as linhas calculam
    cat = api.drop_calc_get_catalog() or {}
    for c in cat.get("conteudos") or []:
        mid = c.get("id")
        res = r.call(f"drop_calc_get_map {mid}", lambda m=mid: api.drop_calc_get_map(m)) or {}
        rows = [it for s in (res.get("mapa") or {}).get("secoes") or [] for it in s.get("itens") or []]
        r.check(f"mapa {mid} tem itens", len(rows) > 0)
        for it in rows:
            pct = it.get("chance_pct")
            if pct is None:
                continue
            calc = api.drop_calc_compute(pct, {}, {}, {}, mid, it.get("contexto") or "", it.get("nome") or "", "")
            if not calc.get("ok") or not (0 <= float(calc.get("final_pct", -1)) <= 100):
                r.check(f"drop {mid}/{it.get('nome')}", False, json.dumps(calc, ensure_ascii=False)[:300])
                break
    r.call("drop_calc_compute base inválida", lambda: api.drop_calc_compute("abc", {}, {}, {}), expect_ok=False)
    st = api.drop_calc_get_state()
    r.call("drop_calc_save_state", lambda: api.drop_calc_save_state(st))

    # Minhas Lojas — validações sem rede
    r.call("my_shops_add vazio", lambda: api.my_shops_add(""), expect_ok=False)
    r.call("my_shops_detail inexistente", lambda: api.my_shops_detail("999"), expect_ok=False)
    r.call("my_shops_set_cost inexistente", lambda: api.my_shops_set_cost("999", "k", 10), expect_ok=False)

    r.call("ping", api.ping, expect_ok=None)
    return {"steps": r.steps}


def scenario_concurrency() -> dict:
    """Edições feitas durante atualizações longas (rede lenta) não podem se perder."""
    api = api_mod.Api()
    r = Recorder()

    def slow_stores(iid, name="", force_refresh=False):
        time.sleep(0.05)
        return [{"price": 100, "sale_type": "zeny"}], {}

    api_mod.get_stores_from_item_page = slow_stores
    api_mod._collect_history_if_monitored = lambda iid: None

    data = api_mod.load_data()
    data["monitored"] = [{"id": 900 + i, "name": f"Item QA {i}", "category": "Gerais"} for i in range(10)]
    api_mod.save_data(data)

    t = threading.Thread(target=api.refresh_prices)
    t.start()
    time.sleep(0.15)
    api.add_category("QA Durante Refresh")
    t.join()
    after = api_mod.load_data()
    r.check("categoria criada durante refresh_prices sobrevive",
            "QA Durante Refresh" in (after.get("monitor_categories") or []))
    r.check("refresh_prices gravou os preços",
            all((m.get("min_prices") or {}) for m in after.get("monitored") or []))

    import gdz_monitor.services.market.vendor_shop as vs

    def slow_shop(vid, force_refresh=False):
        time.sleep(0.3)
        return {"ok": True, "vendor_name": "QA", "items": [{"item_id": 501, "name": "Poção", "amount": 3, "price": 10}]}

    vs.fetch_vendor_shop = slow_shop
    data = api_mod.load_data()
    data["my_shops"] = [{"vendor_id": 777, "costs": {}, "baseline": {"items": []}, "last_snapshot": {"items": []}}]
    api_mod.save_data(data)
    t = threading.Thread(target=api.my_shops_refresh)
    t.start()
    time.sleep(0.1)
    api.add_category("QA Durante Lojas")
    t.join()
    r.check("categoria criada durante my_shops_refresh sobrevive",
            "QA Durante Lojas" in (api_mod.load_data().get("monitor_categories") or []))
    return {"steps": r.steps}


def scenario_my_shops_relink() -> dict:
    """Reinício do servidor troca o ID da loja: o app reencontra pelo personagem."""
    import gdz_monitor.services.market.vendor_shop as vs

    api = api_mod.Api()
    r = Recorder()

    def item(iid, nome, qtd):
        return {"item_id": iid, "item_name": nome, "price_text": "1.000", "quantity": qtd}

    vitrines = {
        100: {"ok": True, "vendor_name": "Meu Char", "items": [item(501, "Poção", 10), item(502, "Elu", 4)]},
        200: {"ok": True, "vendor_name": "Outro Char", "items": [item(503, "Ori", 2)]},
    }
    busca = {}
    vs.fetch_vendor_shop = lambda vid, force_refresh=False: vitrines.get(
        int(vid), {"ok": False, "error": "Não foi possível carregar a loja."})
    vs.search_vendor_ids_by_char = lambda nome, force_refresh=True: list(busca.get(nome, []))

    r.call("my_shops_add (Localizar item)", lambda: api.my_shops_add("100"))
    r.call("my_shops_add_char vazio", lambda: api.my_shops_add_char("  "), expect_ok=False)
    r.call("my_shops_add_char já monitorado", lambda: api.my_shops_add_char("meu char"), expect_ok=False)

    # Vendeu 4 poções; servidor reinicia e a loja volta com ID novo (ID 100 some)
    vitrines.pop(100)
    vitrines[901] = {"ok": True, "vendor_name": "Meu Char", "items": [item(501, "Poção", 6), item(502, "Elu", 4)]}
    busca["Meu Char"] = [901]
    res = r.call("my_shops_refresh após reinício", api.my_shops_refresh) or {}
    shop = (res.get("shops") or [{}])[0]
    r.check("loja seguiu para o ID novo", shop.get("vendor_id") == 901, f"vendor_id={shop.get('vendor_id')}")
    r.check("status volta a Aberta", shop.get("status") == "open", shop.get("status_error", ""))
    r.check("contagem de vendas preservada", (shop.get("totals") or {}).get("sold_qty") == 4,
            json.dumps(shop.get("totals"), ensure_ascii=False))
    rl = res.get("relinked") or []
    r.check("refresh informa a troca de ID",
            len(rl) == 1 and rl[0].get("old_vendor_id") == 100 and rl[0].get("new_session") is False,
            json.dumps(rl, ensure_ascii=False))
    r.call("my_shops_detail pelo ID novo", lambda: api.my_shops_detail(901))

    # O ID 901 é reaproveitado por outro jogador e o personagem reabre com outro estoque
    vitrines[901] = {"ok": True, "vendor_name": "Intruso", "items": [item(700, "Lixo", 99)]}
    vitrines[950] = {"ok": True, "vendor_name": "Meu Char", "items": [item(601, "Carta A", 1), item(602, "Carta B", 1)]}
    busca["Meu Char"] = [950]
    res = r.call("my_shops_refresh com ID reaproveitado", api.my_shops_refresh) or {}
    shop = (res.get("shops") or [{}])[0]
    r.check("não aceita a loja de outro jogador", shop.get("vendor_id") == 950 and shop.get("char_name") == "Meu Char",
            f"{shop.get('vendor_id')} {shop.get('char_name')}")
    r.check("estoque novo recomeça a contagem", (shop.get("totals") or {}).get("sold_qty") == 0
            and ((res.get("relinked") or [{}])[0]).get("new_session") is True)

    # Personagem fecha a loja: fica Fechada, sem perder o último estado
    busca["Meu Char"] = []
    vitrines.pop(950)
    res = r.call("my_shops_refresh sem loja aberta", api.my_shops_refresh) or {}
    shop = (res.get("shops") or [{}])[0]
    r.check("sem loja aberta = Fechada", shop.get("status") == "offline" and "Meu Char" in shop.get("status_error", ""),
            shop.get("status_error", ""))

    # Cadastro direto pelo nome do personagem
    busca["Outro"] = [200]
    r.call("my_shops_add_char nome parcial não casa", lambda: api.my_shops_add_char("Outro"), expect_ok=False)
    busca["Outro Char"] = [200]
    res = r.call("my_shops_add_char", lambda: api.my_shops_add_char("Outro Char")) or {}
    r.check("loja do personagem adicionada", res.get("added") == 200)
    return {"steps": r.steps}


def scenario_item_grade() -> dict:
    """Grade do comércio (D…SS) chega ao detalhe do item, à loja e a Minhas Lojas; sem grade = vazio."""
    import gdz_monitor.services.market.vendor_shop as vs

    api = api_mod.Api()
    r = Recorder()

    def item(iid, ref, preco, grade, qtd=1):
        return {"item_id": iid, "item_name": "Death Rune Boots", "refinement": ref,
                "price_text": preco, "quantity": qtd, "grade": grade}

    vitrines = {
        11: {"ok": True, "vendor_name": "Loja A", "items": [item(470176, 11, "100,000 c", "B")]},
        12: {"ok": True, "vendor_name": "Loja B", "items": [item(470176, 9, "80,000 c", "")]},
    }
    vs.fetch_vendor_shop = lambda vid, force_refresh=False: vitrines.get(int(vid), {"ok": False})
    lojas = [
        {"char_name": "Loja A", "price": 100000.0, "refinement": 11, "quantity": 1, "sale_type": "hero_points", "vendor_id": 11},
        {"char_name": "Loja B", "price": 80000.0, "refinement": 9, "quantity": 1, "sale_type": "hero_points", "vendor_id": 12},
    ]
    meta = {"item_description": "[Bonus by Grade]\n[Grade D]: MATK +5%"}
    api_mod.get_stores_from_item_page = lambda iid, name="", force_refresh=False: ([dict(s) for s in lojas], dict(meta))

    d = r.call("get_item_detail com grade", lambda: api.get_item_detail(470176)) or {}
    by_shop = {s.get("shop"): s for s in d.get("stores") or []}
    r.check("loja com grade B", (by_shop.get("Loja A") or {}).get("grade") == "B", json.dumps(d.get("stores"), ensure_ascii=False))
    r.check("loja sem grade fica vazia", (by_shop.get("Loja B") or {}).get("grade") == "")

    # Regressão: a grade só aparecia ao abrir a loja quando a descrição não citava "Grade"
    # (ex.: Dim Glacier Gatling Gun, Yorscalp Executioner's Circlet).
    meta = {"item_description": "Refine Level +7: ATK +5%."}
    d = r.call("get_item_detail descrição sem 'Grade'", lambda: api.get_item_detail(470176)) or {}
    by_shop = {s.get("shop"): s for s in d.get("stores") or []}
    r.check("grade aparece no 1º clique mesmo sem 'Grade' na descrição",
            (by_shop.get("Loja A") or {}).get("grade") == "B", json.dumps(d.get("stores"), ensure_ascii=False))

    # Painel rápido: preços chegam sem abrir as lojas; a grade vem depois em outra chamada.
    abertas, paginas = [], []
    vs.fetch_vendor_shop = lambda vid, force_refresh=False: (abertas.append(int(vid)), vitrines.get(int(vid), {"ok": False}))[1]

    def _pagina(iid, name="", force_refresh=False):
        paginas.append(iid)
        return [dict(s) for s in lojas], dict(meta)

    api_mod.get_stores_from_item_page = _pagina
    d = r.call("get_item_detail sem grade (rápido)", lambda: api.get_item_detail(470176, False)) or {}
    r.check("detalhe rápido não abre nenhuma loja", abertas == [], str(abertas))
    r.check("detalhe rápido já traz preços", len(d.get("stores") or []) == 2 and bool(d.get("min_prices")))
    g = r.call("get_item_store_grades", lambda: api.get_item_store_grades(470176)) or {}
    by_shop = {s.get("shop"): s for s in g.get("stores") or []}
    r.check("grade chega depois", (by_shop.get("Loja A") or {}).get("grade") == "B"
            and (by_shop.get("Loja B") or {}).get("grade") == "", json.dumps(g.get("stores"), ensure_ascii=False))
    r.check("grade não refaz a página do item", paginas == [470176], str(paginas))

    # Abrir um item monitorado atualiza o preço do card na Home (antes ficava o antigo).
    r.call("add_item monitorado c/ preço antigo", lambda: api.add_item(
        {"id": 470176, "name": "Death Rune Boots", "category": "Gerais", "item_icon_url": "x",
         "prices": {"hero_points": 999999}}))
    dados = api_mod.load_data()
    for m in dados.get("monitored") or []:
        if int(m.get("id", 0)) == 470176:
            m["min_prices"] = {"hero_points": 999999.0}
    api_mod.save_data(dados)
    r.call("get_item_detail item monitorado", lambda: api.get_item_detail(470176, False))
    home = api.get_home()
    card = next((it for c in home.get("categories") or [] for it in c.get("items") or []
                 if int(it.get("id") or 0) == 470176), {})
    r.check("card da Home recebe o menor preço do detalhe",
            card.get("prices") == {"hero_points": 80000.0}, json.dumps(card.get("prices")))
    r.call("remove_item monitorado", lambda: api.remove_item(470176), expect_ok=None)
    # Trocou de item: a grade do anterior para de abrir lojas e não disputa o site.
    abertas.clear()
    r.call("get_item_detail outro item", lambda: api.get_item_detail(470177, False))
    r.call("get_item_store_grades do item anterior", lambda: api.get_item_store_grades(470176))
    r.check("grade do item anterior é cancelada", abertas == [], str(abertas))

    shop = r.call("get_vendor_shop com grade", lambda: api.get_vendor_shop(11)) or {}
    r.check("vitrine traz a grade", [i.get("grade") for i in shop.get("items") or []] == ["B"])

    r.call("my_shops_add", lambda: api.my_shops_add("11"))
    det = r.call("my_shops_detail", lambda: api.my_shops_detail(11)) or {}
    r.check("Minhas Lojas mostra a grade", [x.get("grade") for x in det.get("rows") or []] == ["B"])
    # Menor preço no jogo: ignora a própria loja (Loja A, +11) e a Loja B (+9, refino menor).
    mk = r.call("my_shops_market_prices", lambda: api.my_shops_market_prices(11)) or {}
    vals = list((mk.get("prices") or {}).values())
    r.check("menor no jogo ignora a própria loja e refino menor",
            len(vals) == 1 and vals[0].get("min_price") is None and vals[0].get("is_lowest") is True,
            json.dumps(mk, ensure_ascii=False))
    lojas.append({"char_name": "Loja C", "price": 90000.0, "refinement": 12, "quantity": 1,
                  "sale_type": det.get("shop", {}).get("currency") or "zeny", "vendor_id": 13})
    mk = r.call("my_shops_market_prices com concorrente", lambda: api.my_shops_market_prices(11)) or {}
    vals = list((mk.get("prices") or {}).values())
    r.check("menor no jogo traz o concorrente mais barato",
            len(vals) == 1 and vals[0].get("min_price") == 90000.0 and vals[0].get("is_lowest") is False,
            json.dumps(mk, ensure_ascii=False))
    r.call("my_shops_market_prices inexistente", lambda: api.my_shops_market_prices(999), expect_ok=False)
    return {"steps": r.steps}


def scenario_listings_and_craft() -> dict:
    """Histórico de preços anunciados no detalhe + aba Lucro por Craft com coleta e ajustes."""
    from gdz_monitor.services import craft_profit
    from gdz_monitor.services.market import listing_history

    api = api_mod.Api()
    r = Recorder()

    # Histórico de anúncios: o site não tem vendas (rede bloqueada), mas os anúncios guardados aparecem.
    listing_history.record_listing_snapshot(501, [
        {"price": 50, "sale_type": "zeny", "quantity": 10},
        {"price": 70, "sale_type": "zeny", "quantity": 1},
    ])
    h = r.call("get_price_history com anúncios guardados", lambda: api.get_price_history(501)) or {}
    r.check("fonte padrão = anúncios", h.get("default_source") == "listings", str(h.get("default_source")))
    z = ((h.get("listings") or {}).get("currencies") or {}).get("zeny") or {}
    r.check("anúncio guardado com menor preço e mediana",
            [(e.get("price"), e.get("med"), e.get("n")) for e in z.get("entries") or []] == [(50, 60, 2)],
            json.dumps(z, ensure_ascii=False))
    h = r.call("get_price_history sem anúncios", lambda: api.get_price_history(999999)) or {}
    r.check("sem anúncios = fonte vendas", h.get("default_source") == "sales", str(h.get("default_source")))
    lh = r.call("get_listing_history", lambda: api.get_listing_history(501)) or {}
    r.check("get_listing_history traz a moeda padrão", (lh.get("listings") or {}).get("default") == "zeny")
    r.call("get_listing_history id inválido", lambda: api.get_listing_history("abc"), expect_ok=False)

    # Lucro por Craft
    rep = r.call("get_craft_report sem coleta", api.get_craft_report) or {}
    r.check("todas as receitas listadas", len(rep.get("rows") or []) == len(craft_profit.load_recipes()) >= 80)
    r.check("sem coleta = sem lucro calculado", not any(x.get("complete") for x in rep.get("rows") or []))

    recipe = next(x for x in craft_profit.load_recipes() if x["product_id"] == 12114)  # Conversor de Fogo
    precos = {12114: 5000, 990: 1000, 7433: 500}
    # Troca em NPC (equipamento): moeda/material + Zeny → item; nome só na página do item.
    troca = next(x for x in craft_profit.load_recipes()
                 if x["source"] == "Troca NPC" and x["zeny"] > 0 and x["ingredients"] and not x["product_name"])
    precos[troca["product_id"]] = 999_999_999
    for ing in troca["ingredients"]:
        precos[ing["id"]] = 10
    consultados = []

    def lojas(iid, name="", force_refresh=False):
        consultados.append(iid)
        p = precos.get(int(iid))
        if int(iid) == 12114:
            # Produto: vendido em HP (cotação 1 HP = 1000 Z). O +7 e o gradeado (loja 77,
            # mais baratos) não podem virar o preço do item que sai do craft.
            return [
                {"price": 1, "sale_type": "hero_points", "quantity": 1, "refinement": 7},
                {"price": 2, "sale_type": "hero_points", "quantity": 1, "vendor_id": 77},
                {"price": 5, "sale_type": "hero_points", "quantity": 2, "vendor_id": 78},
                {"price": 3000, "sale_type": "zeny", "quantity": 1},
            ], {"item_card_title": "Conversor de Fogo"}
        return ([{"price": p, "sale_type": "zeny", "quantity": 3}] if p else []), {"item_card_title": f"Nome {iid}"}

    def grade_lojas(iid, stores):
        conferidas.append(iid)
        for s in stores:
            s["grade"] = "A" if s.get("vendor_id") == 77 else ""

    conferidas = []
    api_mod.get_stores_from_item_page = lojas
    api._craft._grade = grade_lojas
    r.call("cotação de HP para o teste", lambda: api.set_craft_rate("hero_points", 1000))
    api._craft.run_sync()
    r.check("grade conferida só nos produtos com anúncio em HP/RMT", conferidas == [12114], str(conferidas))
    r.check("coleta consulta produtos e materiais", {12114, 990, 7433} <= set(consultados), str(len(consultados)))
    rep = r.call("get_craft_report após coleta", api.get_craft_report) or {}
    r.check("relatório datado e atual", bool(rep.get("generated_at")) and rep.get("stale") is False)
    key = craft_profit.recipe_key(recipe)
    row = next((x for x in rep.get("rows") or [] if x.get("key") == key), {})
    # 1 Sangue Escarlate (1000) + 1 Pergaminho (500) = 1500 → vende 5000: lucro 3500
    r.check("lucro do Conversor de Fogo", row.get("profit_unit") == 3500 and row.get("complete") is True,
            json.dumps(row, ensure_ascii=False)[:400])
    r.check("venda = item +0 sem grade, em HP", row.get("sell_price") == 5000 and row.get("sell_source") == "mercado (HP)"
            and row.get("product_listings") == 1 and row.get("product_excluded") == 2,
            json.dumps({k: row.get(k) for k in ("sell_price", "sell_source", "product_listings", "product_excluded")}))
    r.check("receitas completas vêm antes", (rep.get("rows") or [{}])[0].get("complete") is True)
    r.check("coleta nova não é marcada como antiga", rep.get("old_report") is False)
    trow = next((x for x in rep.get("rows") or [] if x.get("key") == craft_profit.recipe_key(troca)), {})
    custo = sum(10 * i["qty"] for i in troca["ingredients"]) + troca["zeny"]
    r.check("troca em NPC: Zeny entra no custo", trow.get("batch_cost") == custo and trow.get("source") == "Troca NPC",
            json.dumps({k: trow.get(k) for k in ("batch_cost", "zeny", "source")}))
    r.check("troca em NPC: nome vem da página do item", trow.get("product_name") == f"Nome {troca['product_id']}",
            str(trow.get("product_name")))
    r.check("produto vendido só em zeny não tem lucro", trow.get("sell_price") is None
            and trow.get("sell_note") == "vendido só em zeny", str(trow.get("sell_note")))
    r.check("receitas de criação, troca, Reform e episódios/instâncias",
            {"Criação", "Troca NPC", "Reform", "Episódios e instâncias"} <= {x.get("source") for x in rep.get("rows") or []})
    grade = rep.get("grade") or []
    r.check("custos de grade (gemas Éter) no relatório", len(grade) >= 12 and all("expected_cost" in g for g in grade))
    r.check("gemas Éter são coletadas", 1000325 in consultados and 1000337 in consultados)

    rep = r.call("set_craft_manual_price", lambda: api.set_craft_manual_price(7433, 100)) or {}
    row = next((x for x in rep.get("rows") or [] if x.get("key") == key), {})
    r.check("preço manual entra no custo", row.get("cost_unit") == 1100, str(row.get("cost_unit")))
    rep = r.call("set_craft_manual_price remove", lambda: api.set_craft_manual_price(7433, None)) or {}
    row = next((x for x in rep.get("rows") or [] if x.get("key") == key), {})
    r.check("sem preço manual volta ao mercado", row.get("cost_unit") == 1500, str(row.get("cost_unit")))
    r.call("set_craft_manual_price id inválido", lambda: api.set_craft_manual_price("x", 1), expect_ok=False)

    rep = r.call("set_craft_recipe_params", lambda: api.set_craft_recipe_params(key, 2, 50)) or {}
    row = next((x for x in rep.get("rows") or [] if x.get("key") == key), {})
    r.check("rendimento e chance ajustados", row.get("expected_units") == 1.0 and row.get("chance") == 0.5,
            json.dumps({k: row.get(k) for k in ("yield", "chance", "expected_units")}))
    r.call("set_craft_recipe_params padrão", lambda: api.set_craft_recipe_params(key, None, None))
    r.call("set_craft_recipe_params chance inválida", lambda: api.set_craft_recipe_params(key, 1, 150), expect_ok=False)
    r.call("set_craft_recipe_params receita inexistente", lambda: api.set_craft_recipe_params("x:1", 1, 50),
           expect_ok=False)
    rep = r.call("set_craft_rate HP", lambda: api.set_craft_rate("hero_points", 50000)) or {}
    r.check("cotação manual de HP aplicada", ((rep.get("rates") or {}).get("hero_points") or {}).get("value") == 50000)
    r.call("set_craft_rate HP volta ao estimado", lambda: api.set_craft_rate("hero_points", None))
    r.call("set_craft_rate moeda inválida", lambda: api.set_craft_rate("ouro", 1), expect_ok=False)
    r.call("get_craft_status", api.get_craft_status)
    return {"steps": r.steps}


def scenario_storage() -> dict:
    """Dados e imagens do programa vão para o banco SQLite; JSON antigos do HOME são migrados."""
    import glob
    import sqlite3

    from PIL import Image

    from gdz_monitor.external import item_icon_cache
    from gdz_monitor.services import mvp_timer

    r = Recorder()
    # Banco novo + ficheiro antigo no HOME → simula a primeira abertura após a atualização
    _database.close()
    for suffix in ("", "-wal", "-shm"):
        if os.path.exists(_qa_db + suffix):
            os.remove(_qa_db + suffix)
    with open(os.path.join(_qa_home, "herosaga_monitor_data.json"), "w", encoding="utf-8") as f:
        json.dump({"monitored": [{"id": 909, "name": "Item Antigo", "category": "Gerais"}], "searches": []}, f)

    api = api_mod.Api()
    r.check("JSON antigo migrado para o banco",
            any(int(m.get("id", 0)) == 909 for m in api_mod.load_data().get("monitored") or []))
    r.call("add_category", lambda: api.add_category("QA Banco"))
    r.call("loot_get", api.loot_get)
    r.call("build_list", api.build_list)

    png = BytesIO()
    Image.new("RGBA", (24, 24), (200, 30, 30, 255)).save(png, format="PNG")
    r.call("gravar ícone de item", lambda: item_icon_cache._save_icon_png(501, Image.open(BytesIO(png.getvalue()))))
    r.call("gravar imagem de mob", lambda: mvp_timer.write_mob_image_cache(1038, png.getvalue()))

    conn = sqlite3.connect(_qa_db)
    try:
        docs = dict(conn.execute("SELECT key, value FROM documents").fetchall())
        imgs = set(conn.execute("SELECT namespace, key FROM images").fetchall())
    finally:
        conn.close()
    r.check("monitorados gravados no banco", "QA Banco" in docs.get(_database.DOC_MONITOR_DATA, ""),
            f"documentos: {sorted(docs)}")
    r.check("ícone de item gravado no banco", (_database.IMG_ITEM_ICON, "501") in imgs, f"imagens: {sorted(imgs)}")
    r.check("imagem de mob gravada no banco", (_database.IMG_MOB, "1038") in imgs, f"imagens: {sorted(imgs)}")
    r.check("ícone lido de volta do banco",
            item_icon_cache.read_cached_icon_data_uri(501).startswith("data:image/png;base64,"))
    r.check("mob lido de volta do banco", mvp_timer.read_mob_image_cache(1038) == png.getvalue())
    home_files = sorted(os.path.basename(p) for p in glob.glob(os.path.join(_qa_home, "herosaga_*.json")))
    r.check("nenhum ficheiro de dados novo no HOME (original antigo preservado)",
            home_files == ["herosaga_monitor_data.json"], f"ficheiros: {home_files}")
    return {"steps": r.steps}


SCENARIOS = {
    "signatures": scenario_signatures,
    "smoke": scenario_smoke,
    "concurrency": scenario_concurrency,
    "my_shops_relink": scenario_my_shops_relink,
    "item_grade": scenario_item_grade,
    "storage": scenario_storage,
    "listings_and_craft": scenario_listings_and_craft,
}

if __name__ == "__main__":
    name = sys.argv[1] if len(sys.argv) > 1 else "smoke"
    result = SCENARIOS[name]()
    print("@@QA@@" + json.dumps(result, ensure_ascii=False, default=str))
