"""
Lucro por craft: custo dos materiais (menor preço anunciado) × preço de venda do
produto, para as receitas do Guia de Criações da wiki (``data/craft_recipes.json``).

O relatório guarda só os PREÇOS coletados (1x por dia, ou sob demanda); o lucro é
calculado na leitura, para que ajustes do usuário (preço manual de material,
rendimento/chance da receita) valham na hora, sem nova coleta.
"""
from __future__ import annotations

import logging
import threading
from datetime import datetime, timedelta
from typing import Callable, Dict, Iterable, List, Optional, Tuple

from gdz_monitor.adapters import persistence
from gdz_monitor.adapters.herosaga_session import HerosagaAuthRequired
from gdz_monitor.core import resources
from gdz_monitor.services.market.listing_history import snapshot_from_stores

logger = logging.getLogger(__name__)

RECIPES_FILE = "craft_recipes.json"
REPORT_MAX_AGE_HOURS = 24

FetchStoresFn = Callable[[int, str], Tuple[List[dict], dict]]


def load_recipes() -> List[dict]:
    raw = resources.read_json(RECIPES_FILE, {}) or {}
    recipes = raw.get("recipes") if isinstance(raw, dict) else None
    return [r for r in (recipes or []) if isinstance(r, dict) and r.get("product_id")]


def recipe_key(recipe: dict) -> str:
    return f"{recipe.get('skill', '')}:{int(recipe['product_id'])}"


def item_names(recipes: Iterable[dict]) -> Dict[int, str]:
    names: Dict[int, str] = {}
    for r in recipes:
        names.setdefault(int(r["product_id"]), str(r.get("product_name") or ""))
        for ing in r.get("ingredients") or []:
            names.setdefault(int(ing["id"]), str(ing.get("name") or ""))
    return names


def _pos_float(v) -> Optional[float]:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f > 0 else None


def market_price_from_stores(stores: List[dict]) -> dict:
    """Menor preço em zeny + concorrência (nº de anúncios e unidades)."""
    z = snapshot_from_stores(stores)["c"].get("zeny")
    if not z:
        return {"min": None, "med": None, "n": 0, "q": 0}
    return {"min": z["min"], "med": z["med"], "n": z["n"], "q": z["q"]}


def compute_rows(recipes: List[dict], prices: Dict[str, dict], config: dict) -> List[dict]:
    """Uma linha por receita com custo, venda e lucro (zeny)."""
    manual = {str(k): _pos_float(v) for k, v in (config.get("manual_prices") or {}).items()}
    overrides = config.get("recipes") or {}

    def unit_price(iid: int) -> Tuple[Optional[float], str]:
        m = manual.get(str(iid))
        if m:
            return m, "manual"
        p = (prices.get(str(iid)) or {}).get("min")
        return (_pos_float(p), "mercado") if _pos_float(p) else (None, "")

    rows: List[dict] = []
    for r in recipes:
        key = recipe_key(r)
        ov = overrides.get(key) or {}
        yld = _pos_float(ov.get("yield")) or _pos_float(r.get("yield")) or 1.0
        chance = _pos_float(ov.get("chance")) or _pos_float(r.get("chance")) or 1.0
        chance = min(chance, 1.0)

        ingredients = []
        batch_cost = 0.0
        missing: List[str] = []
        for ing in r.get("ingredients") or []:
            iid = int(ing["id"])
            qty = int(ing.get("qty") or 1)
            price, src = unit_price(iid)
            mk = prices.get(str(iid)) or {}
            ingredients.append({
                "id": iid,
                "name": str(ing.get("name") or f"Item {iid}"),
                "qty": qty,
                "unit_price": price,
                "source": src,
                "listings": int(mk.get("n") or 0),
                "on_sale": int(mk.get("q") or 0),
                "subtotal": price * qty if price else None,
            })
            if price:
                batch_cost += price * qty
            else:
                missing.append(str(ing.get("name") or iid))

        pid = int(r["product_id"])
        sell, sell_src = unit_price(pid)
        pm = prices.get(str(pid)) or {}
        expected_units = yld * chance
        complete = not missing and sell is not None
        cost_unit = batch_cost / expected_units if expected_units and not missing else None
        profit_unit = (sell - cost_unit) if complete and cost_unit is not None else None
        rows.append({
            "key": key,
            "skill": str(r.get("skill") or ""),
            "product_id": pid,
            "product_name": str(r.get("product_name") or f"Item {pid}"),
            "yield": yld,
            "chance": chance,
            "expected_units": expected_units,
            "ingredients": ingredients,
            "missing": missing,
            "batch_cost": batch_cost if not missing else None,
            "cost_unit": cost_unit,
            "sell_price": sell,
            "sell_source": sell_src,
            "sell_median": _pos_float(pm.get("med")),
            "product_listings": int(pm.get("n") or 0),
            "product_on_sale": int(pm.get("q") or 0),
            "profit_unit": profit_unit,
            "profit_batch": profit_unit * expected_units if profit_unit is not None else None,
            "margin": (profit_unit / cost_unit) if profit_unit is not None and cost_unit else None,
            "complete": complete,
        })
    rows.sort(key=lambda x: (x["profit_batch"] is None, -(x["profit_batch"] or 0)))
    return rows


def collect_prices(
    recipes: List[dict],
    fetch_stores: FetchStoresFn,
    *,
    progress: Optional[Callable[[int, int], None]] = None,
    should_stop: Optional[Callable[[], bool]] = None,
) -> Dict[str, dict]:
    """Consulta as lojas de todos os produtos e materiais (cada consulta também
    alimenta o histórico de anúncios)."""
    names = item_names(recipes)
    ids = sorted(names)
    prices: Dict[str, dict] = {}
    for i, iid in enumerate(ids, 1):
        if should_stop and should_stop():
            break
        try:
            stores, _meta = fetch_stores(iid, names.get(iid, ""))
            prices[str(iid)] = {**market_price_from_stores(stores or []), "ok": True}
        except HerosagaAuthRequired:
            raise
        except Exception as exc:  # noqa: BLE001 — um item com erro não para o lote
            logger.debug("Craft: falha ao consultar item %s: %s", iid, exc)
            prices[str(iid)] = {"min": None, "med": None, "n": 0, "q": 0, "ok": False}
        if progress:
            progress(i, len(ids))
    return prices


def report_is_stale(report: dict, now: Optional[datetime] = None, max_age_hours: int = REPORT_MAX_AGE_HOURS) -> bool:
    try:
        ts = datetime.fromisoformat(str(report.get("generated_at") or ""))
    except ValueError:
        return True
    return (now or datetime.now()) - ts >= timedelta(hours=max_age_hours)


class CraftRunner:
    """Executa a coleta em segundo plano (1 por vez) e agenda a diária."""

    def __init__(self, fetch_stores: FetchStoresFn) -> None:
        self._fetch = fetch_stores
        self._lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None
        self._timer: Optional[threading.Timer] = None
        self._running_daily = False
        self.status = {"running": False, "done": 0, "total": 0, "error": ""}

    def is_running(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    def run_now(self) -> bool:
        """Dispara uma coleta; False se já houver uma em andamento."""
        with self._lock:
            if self.is_running():
                return False
            self.status = {"running": True, "done": 0, "total": 0, "error": ""}
            self._thread = threading.Thread(target=self._run, name="craft-profit", daemon=True)
            self._thread.start()
            return True

    def run_sync(self) -> dict:
        """Coleta na thread atual (testes)."""
        self.status = {"running": True, "done": 0, "total": 0, "error": ""}
        self._run()
        return persistence.load_craft_report()

    def _progress(self, done: int, total: int) -> None:
        self.status["done"] = done
        self.status["total"] = total

    def _run(self) -> None:
        try:
            recipes = load_recipes()
            prices = collect_prices(recipes, self._fetch, progress=self._progress)
            persistence.save_craft_report({
                "generated_at": datetime.now().isoformat(timespec="seconds"),
                "prices": prices,
            })
        except Exception as exc:  # noqa: BLE001
            logger.exception("Lucro por craft: falha na coleta")
            self.status["error"] = str(exc)
        finally:
            self.status["running"] = False

    # --- agendamento diário -------------------------------------------------
    def start_daily(self, *, initial_delay: float = 120.0, check_every: float = 3600.0) -> None:
        with self._lock:
            if self._running_daily:
                return
            self._running_daily = True
        self._check_every = max(60.0, float(check_every))
        self._schedule(max(1.0, float(initial_delay)))

    def stop(self) -> None:
        with self._lock:
            self._running_daily = False
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None

    def _schedule(self, delay: float) -> None:
        if not self._running_daily:
            return
        self._timer = threading.Timer(delay, self._tick)
        self._timer.daemon = True
        self._timer.name = "craft-profit-daily"
        self._timer.start()

    def _tick(self) -> None:
        try:
            if report_is_stale(persistence.load_craft_report()):
                self.run_now()
        except Exception:  # noqa: BLE001
            logger.exception("Lucro por craft: falha no agendamento")
        finally:
            self._schedule(self._check_every)


_runner: Optional[CraftRunner] = None
_runner_lock = threading.Lock()


def get_craft_runner(fetch_stores: FetchStoresFn) -> CraftRunner:
    global _runner
    with _runner_lock:
        if _runner is None:
            _runner = CraftRunner(fetch_stores)
        return _runner
