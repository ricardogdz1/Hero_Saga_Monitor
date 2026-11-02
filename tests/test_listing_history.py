from datetime import datetime, timedelta

from gdz_monitor.services.market import listing_history as lh


def _store(price, *, sale_type="zeny", ref=0, cards=0, qty=1):
    return {"price": price, "sale_type": sale_type, "refinement": ref, "cards": cards, "quantity": qty}


class TestSnapshot:
    def test_resumo_por_moeda_com_mediana_e_quantidade(self):
        snap = lh.snapshot_from_stores([
            _store(100, qty=3), _store(300), _store(200, qty=2),
            _store(5, sale_type="rmt"),
            _store(40, sale_type="rops"),
        ])
        z = snap["c"]["zeny"]
        assert (z["min"], z["med"], z["max"], z["n"], z["q"]) == (100, 200, 300, 3, 6)
        assert snap["c"]["rmt"]["min"] == 5
        assert snap["c"]["hero_points"]["min"] == 40

    def test_ignora_refinados_e_com_carta_quando_ha_item_limpo(self):
        snap = lh.snapshot_from_stores([_store(1000), _store(9_000_000, ref=10), _store(50, cards=1)])
        assert snap["c"]["zeny"]["n"] == 1 and snap["c"]["zeny"]["max"] == 1000

    def test_so_refinados_usa_todos(self):
        snap = lh.snapshot_from_stores([_store(500, ref=7), _store(700, ref=9)])
        assert snap["c"]["zeny"]["n"] == 2

    def test_preco_invalido_ignorado(self):
        assert lh.snapshot_from_stores([_store(0), _store("x")])["c"] == {}


class TestAppend:
    def _snap(self, t, price):
        return {"t": t.isoformat(timespec="seconds"), "c": {"zeny": {"min": price}}}

    def test_foto_proxima_substitui_a_anterior(self):
        t0 = datetime(2026, 11, 1, 10, 0)
        out = lh.append_snapshot([self._snap(t0, 10)], self._snap(t0 + timedelta(minutes=5), 12))
        assert len(out) == 1 and out[0]["c"]["zeny"]["min"] == 12

    def test_foto_distante_acumula(self):
        t0 = datetime(2026, 11, 1, 10, 0)
        out = lh.append_snapshot([self._snap(t0, 10)], self._snap(t0 + timedelta(hours=1), 12))
        assert [s["c"]["zeny"]["min"] for s in out] == [10, 12]

    def test_retencao_remove_antigas(self):
        t0 = datetime(2026, 11, 1, 10, 0)
        old = self._snap(t0 - timedelta(days=lh.RETENTION_DAYS + 1), 1)
        out = lh.append_snapshot([old], self._snap(t0, 2))
        assert [s["c"]["zeny"]["min"] for s in out] == [2]


class TestPersistencia:
    def test_grava_e_monta_payload_da_ui(self):
        lh.record_listing_snapshot(501, [_store(50, qty=10), _store(70)])
        payload = lh.load_listing_payload(501)
        z = payload["currencies"]["zeny"]
        assert z["count"] == 1
        e = z["entries"][0]
        assert (e["price"], e["med"], e["n"], e["qty"]) == (50, 60, 2, 11)
        assert payload["currencies"]["rmt"]["count"] == 0

    def test_sem_lojas_nao_grava(self):
        lh.record_listing_snapshot(502, [])
        assert lh.load_listing_payload(502)["currencies"]["zeny"]["count"] == 0

    def test_consulta_de_lojas_do_runtime_grava_historico(self, monkeypatch):
        from gdz_monitor.services.market import runtime

        monkeypatch.setattr(runtime, "_fetch_stores_from_item_page",
                            lambda iid, name="", force_refresh=False: ([_store(123)], {}))
        stores, _meta = runtime.get_stores_from_item_page(777, "", force_refresh=True)
        assert stores[0]["price"] == 123
        assert lh.load_listing_payload(777)["currencies"]["zeny"]["entries"][0]["price"] == 123
