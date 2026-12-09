"""Atualização paralela dos itens monitorados (services/market/parallel.py + histórico)."""
import json
import threading
import time

import pytest

from gdz_monitor.core.settings import load_settings, save_settings
from gdz_monitor.services.market import parallel, site_api
from gdz_monitor.services.market.parallel import map_concurrently, refresh_workers


class _Peak:
    """Conta quantas chamadas estão rodando ao mesmo tempo."""

    def __init__(self):
        self.lock = threading.Lock()
        self.now = 0
        self.peak = 0

    def __enter__(self):
        with self.lock:
            self.now += 1
            self.peak = max(self.peak, self.now)

    def __exit__(self, *exc):
        with self.lock:
            self.now -= 1


def test_map_concurrently_roda_em_paralelo_e_mantem_ordem():
    peak = _Peak()

    def work(x):
        with peak:
            time.sleep(0.05)
        return x * 10

    t0 = time.perf_counter()
    out = map_concurrently(work, range(8), max_workers=4)
    elapsed = time.perf_counter() - t0
    assert out == [0, 10, 20, 30, 40, 50, 60, 70]
    assert peak.peak == 4
    assert elapsed < 0.05 * 8 * 0.75  # bem menos que o tempo sequencial (0,4 s)


def test_map_concurrently_com_1_worker_e_sequencial():
    peak = _Peak()

    def work(x):
        with peak:
            time.sleep(0.01)
        return x

    assert map_concurrently(work, range(5), max_workers=1) == [0, 1, 2, 3, 4]
    assert peak.peak == 1


def test_map_concurrently_falha_de_um_item_vira_none():
    def work(x):
        if x == 2:
            raise ValueError("rede caiu")
        return x

    assert map_concurrently(work, range(4), max_workers=3) == [0, 1, None, 3]


class _Auth(Exception):
    pass


@pytest.mark.parametrize("workers", [1, 4])
def test_map_concurrently_propaga_excecao_de_login(workers):
    def work(x):
        if x == 1:
            raise _Auth("sessão expirada")
        return x

    with pytest.raises(_Auth):
        map_concurrently(work, range(4), max_workers=workers, propagate=(_Auth,))


def test_refresh_workers_padrao_limites_e_modo_sequencial():
    assert refresh_workers({}) == parallel.DEFAULT_REFRESH_WORKERS == 4
    assert refresh_workers({"refresh_workers": 0}) == 1
    assert refresh_workers({"refresh_workers": 99}) == parallel.MAX_REFRESH_WORKERS
    assert refresh_workers({"refresh_workers": "x"}) == 4
    assert load_settings()["refresh_workers"] == 4
    s = load_settings()
    s["refresh_workers"] = 1
    save_settings(s)
    assert refresh_workers() == 1


class _Resp:
    def __init__(self, payload):
        self.status_code = 200
        self.text = json.dumps(payload)
        self.content = self.text.encode()


class _FakeScraper:
    def __init__(self):
        self.peak = _Peak()

    def get(self, url, timeout=None):
        with self.peak:
            time.sleep(0.05)
        st = url.rsplit("sale_type=", 1)[1]
        day = {"rops": "01", "zeny": "03", "rmt": "02"}[st]
        return _Resp({"success": True, "sales": [{"sale_date": f"2026-12-{day}", "price": 1, "sale_type": st}]})


def test_historico_busca_as_3_moedas_em_paralelo():
    fake = _FakeScraper()
    sales = site_api._fetch_item_sales_from_api(
        501, base_url="https://x", scraper=fake, clean_json_response_fn=lambda t, c: t
    )
    assert fake.peak.peak == 3
    assert [s["sale_type"] for s in sales] == ["zeny", "rmt", "rops"]  # mais recente primeiro


def test_historico_paralelo_nao_perde_itens_ao_gravar():
    """Vários itens gravando o mesmo documento ao mesmo tempo: nenhum some."""
    store = {"doc": {}}

    def load():
        time.sleep(0.01)  # abre a janela de corrida
        return json.loads(json.dumps(store["doc"]))

    def save(doc):
        store["doc"] = doc

    def persist(iid):
        site_api._persist_merged_item_sales(
            iid,
            [{"sale_date": "2026-12-08 10:00:00", "price": 100, "sale_type": "zeny", "amount": 1}],
            load_prices_history_fn=load,
            save_prices_history_fn=save,
        )

    map_concurrently(persist, range(1, 9), max_workers=8)
    assert sorted(store["doc"]) == [str(i) for i in range(1, 9)]
