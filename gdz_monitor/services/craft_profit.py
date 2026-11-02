"""
Lucro por craft: custo dos materiais (menor preço anunciado) × preço de venda do
produto, para tudo o que a wiki ensina a obter a partir de outros itens
(``data/craft_recipes.json``): habilidades de criação, trocas nos NPCs do Mercado
de Trocas (moedas, materiais e Zeny → equipamentos etc.) e Reform.

Venda: só anúncios do produto como sai do craft (+0, sem grade, sem carta) em
Hero Points ou RMT — itens refinados/gradeados valem outra coisa, e o que só é
vendido em zeny não interessa nesta aba. Custos (materiais, Zeny do NPC) podem vir
em qualquer moeda e são convertidos pela cotação.

O relatório guarda só os PREÇOS coletados (1x por dia, ou sob demanda); o lucro é
calculado na leitura, para que ajustes do usuário (preço manual de material,
rendimento/chance da receita) valham na hora, sem nova coleta.
"""
from __future__ import annotations

import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from typing import Callable, Dict, Iterable, List, Optional, Tuple

from gdz_monitor.adapters import persistence
from gdz_monitor.adapters.herosaga_session import HerosagaAuthRequired
from gdz_monitor.core import resources
from gdz_monitor.services.market.listing_history import listing_currency, snapshot_from_stores

logger = logging.getLogger(__name__)

RECIPES_FILE = "craft_recipes.json"
REPORT_MAX_AGE_HOURS = 24
COLLECT_WORKERS = 3  # consultas simultâneas ao site na coleta (~2.500 itens)
GRADE_CHECK_SHOPS = 3  # lojas mais baratas do produto conferidas no viewshop (grade)
SELL_CURRENCIES = ("hero_points", "rmt")

FetchStoresFn = Callable[[int, str], Tuple[List[dict], dict]]
# Preenche ``store["grade"]`` nas lojas informadas (viewshop).
GradeFn = Callable[[int, List[dict]], object]


def load_recipes() -> List[dict]:
    raw = resources.read_json(RECIPES_FILE, {}) or {}
    recipes = raw.get("recipes") if isinstance(raw, dict) else None
    return [r for r in (recipes or []) if isinstance(r, dict) and r.get("product_id")]


def load_grade_steps() -> List[dict]:
    raw = resources.read_json(RECIPES_FILE, {}) or {}
    steps = raw.get("grade_steps") if isinstance(raw, dict) else None
    return [s for s in (steps or []) if isinstance(s, dict) and s.get("gem_id")]


def grade_item_names(steps: Iterable[dict]) -> Dict[int, str]:
    names: Dict[int, str] = {}
    for st in steps:
        names.setdefault(int(st["gem_id"]), str(st.get("gem_name") or ""))
        if st.get("bonus_id"):
            names.setdefault(int(st["bonus_id"]), str(st.get("bonus_name") or ""))
    return names


def compute_grade_rows(steps: List[dict], prices: Dict[str, dict], config: dict) -> List[dict]:
    """Custo de cada passo do @gradear: por tentativa e esperado por sucesso
    (tentativas = 1/chance). Bônus: ``bonus_qty`` itens dão +1% (wiki), máx. +10%."""
    pricer = _Pricer(prices, config)
    price = pricer.price

    rows: List[dict] = []
    for st in steps:
        gem_price, gem_src = price(st["gem_id"])
        bonus_price, bonus_src = price(st.get("bonus_id"))
        gems = int(st.get("gems") or 0)
        zeny = float(st.get("zeny") or 0)
        chance = _pos_float(st.get("chance"))
        attempt = gem_price * gems + zeny if gem_price else None
        bonus_n = 10 * int(st.get("bonus_qty") or 1)  # +10% (máximo) = 10 × itens por +1%
        attempt_bonus = attempt + bonus_price * bonus_n if attempt is not None and bonus_price else None
        chance_bonus = min(1.0, chance + 0.10) if chance else None
        rows.append({
            **st,
            "gem_price": gem_price,
            "gem_source": gem_src,
            "gem_listings": pricer.listings(st["gem_id"])[0],
            "bonus_price": bonus_price,
            "bonus_source": bonus_src,
            "attempt_cost": attempt,
            "expected_cost": attempt / chance if attempt is not None and chance else None,
            # equipamentos que quebram: em média (1-p)/p perdidos por sucesso
            "expected_breaks": (1 - chance) / chance if st.get("breaks") and chance else 0.0,
            "bonus_n": bonus_n,
            "chance_bonus": chance_bonus,
            "expected_cost_bonus": attempt_bonus / chance_bonus if attempt_bonus is not None and chance_bonus else None,
        })
    return rows


def recipe_key(recipe: dict) -> str:
    """Chave estável da receita; ``variant`` > 1 = mesmo produto com outro custo."""
    key = f"{recipe.get('skill', '')}:{int(recipe['product_id'])}"
    variant = int(recipe.get("variant") or 1)
    return key if variant <= 1 else f"{key}#{variant}"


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


def is_base_listing(store: dict) -> bool:
    """Anúncio do item como sai do craft: +0, sem carta e sem grade."""
    try:
        ref = int(float(store.get("refinement") or 0))
        cards = int(float(store.get("cards") or 0))
    except (TypeError, ValueError):
        return False
    return ref == 0 and cards == 0 and not str(store.get("grade") or "").strip()


def market_price_from_stores(stores: List[dict]) -> dict:
    """Menor preço em zeny + concorrência (nº de anúncios e unidades); ``c`` traz o
    resumo de cada moeda (o mercado de itens de ponta roda em Hero Points).
    Só anúncios +0/sem carta/sem grade; ``x`` = quantos foram ignorados por moeda."""
    stores = [s for s in stores or [] if _pos_float(s.get("price"))]
    base = [s for s in stores if is_base_listing(s)]
    snap = snapshot_from_stores(base)["c"]
    excluded: Dict[str, int] = {}
    for s in stores:
        if not is_base_listing(s):
            cur = listing_currency(s.get("sale_type"))
            excluded[cur] = excluded.get(cur, 0) + 1
    z = snap.get("zeny") or {}
    return {
        "min": z.get("min"), "med": z.get("med"), "n": z.get("n", 0), "q": z.get("q", 0),
        "c": {cur: {"min": v["min"], "med": v["med"], "n": v["n"], "q": v["q"]} for cur, v in snap.items()},
        "x": excluded,
    }


RATE_CURRENCIES = ("hero_points", "rmt")


def estimate_rates(prices: Dict[str, dict], min_items: int = 3) -> Dict[str, Optional[float]]:
    """Cotação em zeny de 1 HP / 1 RMT: mediana de (menor zeny ÷ menor na moeda)
    dos itens anunciados nas duas moedas. Mediana para não ser puxada por anúncios absurdos."""
    from statistics import median

    out: Dict[str, Optional[float]] = {}
    for cur in RATE_CURRENCIES:
        ratios = []
        for p in prices.values():
            c = (p or {}).get("c") or {}
            z = _pos_float((c.get("zeny") or {}).get("min"))
            o = _pos_float((c.get(cur) or {}).get("min"))
            if z and o:
                ratios.append(z / o)
        out[cur] = float(median(ratios)) if len(ratios) >= min_items else None
    return out


def effective_rates(prices: Dict[str, dict], config: dict) -> Dict[str, dict]:
    """Cotação usada: a do usuário (config ``rates``) ou a estimada do mercado."""
    est = estimate_rates(prices)
    user = config.get("rates") or {}
    out = {}
    for cur in RATE_CURRENCIES:
        u = _pos_float(user.get(cur))
        out[cur] = {"value": u or est.get(cur), "source": "manual" if u else ("mercado" if est.get(cur) else ""),
                    "estimated": est.get(cur)}
    return out


class _Pricer:
    """Preço em zeny de um item: manual > menor anúncio (zeny ou HP/RMT convertidos)."""

    _LABEL = {"hero_points": "HP", "rmt": "RMT"}

    def __init__(self, prices: Dict[str, dict], config: dict):
        self.prices = prices
        self.manual = {str(k): _pos_float(v) for k, v in (config.get("manual_prices") or {}).items()}
        self.rates = {k: v["value"] for k, v in effective_rates(prices, config).items()}

    def _candidates(self, iid, field: str, currencies=("zeny",) + RATE_CURRENCIES):
        p = self.prices.get(str(iid)) or {}
        c = p.get("c") or {}
        z = _pos_float((c.get("zeny") or {}).get(field)) or _pos_float(p.get(field))  # relatório antigo: só zeny
        if z and "zeny" in currencies:
            yield z, "mercado"
        for cur in RATE_CURRENCIES:
            if cur not in currencies:
                continue
            v = _pos_float((c.get(cur) or {}).get(field))
            if v and self.rates.get(cur):
                yield v * self.rates[cur], f"mercado ({self._LABEL[cur]})"

    def price(self, iid) -> Tuple[Optional[float], str]:
        m = self.manual.get(str(iid))
        if m:
            return m, "manual"
        best = min(self._candidates(iid, "min"), default=None, key=lambda x: x[0])
        return best if best else (None, "")

    def median(self, iid, currencies=("zeny",) + RATE_CURRENCIES) -> Optional[float]:
        best = min(self._candidates(iid, "med", currencies), default=None, key=lambda x: x[0])
        return best[0] if best else None

    def sell_price(self, iid) -> Tuple[Optional[float], str]:
        """Venda do produto: manual ou menor anúncio em HP/RMT (zeny não conta)."""
        m = self.manual.get(str(iid))
        if m:
            return m, "manual"
        best = min(self._candidates(iid, "min", SELL_CURRENCIES), default=None, key=lambda x: x[0])
        return best if best else (None, "")

    def sell_listings(self, iid) -> Tuple[int, int]:
        c = (self.prices.get(str(iid)) or {}).get("c") or {}
        return (sum(int((c.get(k) or {}).get("n") or 0) for k in SELL_CURRENCIES),
                sum(int((c.get(k) or {}).get("q") or 0) for k in SELL_CURRENCIES))

    def sell_note(self, iid) -> str:
        """Por que o produto não tem preço de venda (para a tela)."""
        p = self.prices.get(str(iid)) or {}
        c, x = p.get("c") or {}, p.get("x") or {}
        if any(x.get(k) for k in SELL_CURRENCIES):
            return "só anúncios refinados, com grade ou carta"
        if c.get("zeny"):
            return "vendido só em zeny"
        return "sem anúncio"

    def listings(self, iid) -> Tuple[int, int]:
        p = self.prices.get(str(iid)) or {}
        c = p.get("c")
        if not c:
            return int(p.get("n") or 0), int(p.get("q") or 0)
        return sum(int(v.get("n") or 0) for v in c.values()), sum(int(v.get("q") or 0) for v in c.values())


def compute_rows(recipes: List[dict], prices: Dict[str, dict], config: dict) -> List[dict]:
    """Uma linha por receita com custo, venda e lucro (em zeny equivalentes; a tela
    mostra em HP/RMT). Venda só em HP/RMT, do item +0 sem grade/carta."""
    pricer = _Pricer(prices, config)
    unit_price = pricer.price
    overrides = config.get("recipes") or {}

    def name_of(iid: int, wiki_name) -> str:
        # Trocas da wiki vêm sem nome ("Item #123"): usa o título da página do item.
        return str(wiki_name or (prices.get(str(iid)) or {}).get("name") or f"Item {iid}")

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
            n_list, n_units = pricer.listings(iid)
            ingredients.append({
                "id": iid,
                "name": name_of(iid, ing.get("name")),
                "qty": qty,
                "unit_price": price,
                "source": src,
                "listings": n_list,
                "on_sale": n_units,
                "subtotal": price * qty if price else None,
            })
            if price:
                batch_cost += price * qty
            else:
                missing.append(name_of(iid, ing.get("name")))
        zeny = _pos_float(r.get("zeny")) or 0.0
        batch_cost += zeny

        pid = int(r["product_id"])
        sell, sell_src = pricer.sell_price(pid)
        p_list, p_units = pricer.sell_listings(pid)
        expected_units = yld * chance
        complete = not missing and sell is not None
        cost_unit = batch_cost / expected_units if expected_units and not missing else None
        profit_unit = (sell - cost_unit) if complete and cost_unit is not None else None
        rows.append({
            "key": key,
            "source": str(r.get("source") or "Criação"),
            "skill": str(r.get("skill") or ""),
            "product_id": pid,
            "product_name": name_of(pid, r.get("product_name")),
            "zeny": zeny,
            "yield": yld,
            "chance": chance,
            "expected_units": expected_units,
            "ingredients": ingredients,
            "missing": missing,
            "batch_cost": batch_cost if not missing else None,
            "cost_unit": cost_unit,
            "sell_price": sell,
            "sell_source": sell_src,
            "sell_median": pricer.median(pid, SELL_CURRENCIES),
            "sell_note": "" if sell is not None else pricer.sell_note(pid),
            "product_excluded": sum(int(v or 0) for k, v in ((prices.get(str(pid)) or {}).get("x") or {}).items()
                                    if k in SELL_CURRENCIES),
            "product_listings": p_list,
            "product_on_sale": p_units,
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
    extra_names: Optional[Dict[int, str]] = None,
    grade_fn: Optional[GradeFn] = None,
) -> Dict[str, dict]:
    """Consulta as lojas de todos os produtos e materiais (cada consulta também
    alimenta o histórico de anúncios). Produtos com anúncio +0 em HP/RMT têm as
    lojas mais baratas conferidas no viewshop (``grade_fn``): a página do item não
    mostra a grade, e um equipamento gradeado não serve de preço do craft."""
    names = item_names(recipes)
    products = {int(r["product_id"]) for r in recipes}
    for iid, nm in (extra_names or {}).items():
        names.setdefault(int(iid), nm)
    ids = sorted(names)
    prices: Dict[str, dict] = {}
    lock = threading.Lock()
    auth_error: List[BaseException] = []

    def one(iid: int) -> None:
        if auth_error or (should_stop and should_stop()):
            return
        try:
            stores, meta = fetch_stores(iid, names.get(iid, ""))
            stores = list(stores or [])
            graded = False
            if grade_fn and iid in products:
                sell = sorted((s for s in stores if is_base_listing(s) and _pos_float(s.get("price"))
                               and listing_currency(s.get("sale_type")) in SELL_CURRENCIES),
                              key=lambda s: float(s["price"]))
                if sell:
                    try:
                        grade_fn(iid, sell)
                        graded = True
                    except HerosagaAuthRequired:
                        raise
                    except Exception as exc:  # noqa: BLE001 — sem grade, usa o anúncio como está
                        logger.debug("Craft: falha ao conferir grade do item %s: %s", iid, exc)
            entry = {**market_price_from_stores(stores), "ok": True, "g": graded}
            title = str((meta or {}).get("item_card_title") or "").strip()
            if title:
                entry["name"] = title
        except HerosagaAuthRequired as exc:
            auth_error.append(exc)
            return
        except Exception as exc:  # noqa: BLE001 — um item com erro não para o lote
            logger.debug("Craft: falha ao consultar item %s: %s", iid, exc)
            entry = {"min": None, "med": None, "n": 0, "q": 0, "c": {}, "ok": False}
        with lock:
            prices[str(iid)] = entry
            done = len(prices)
        if progress:
            progress(done, len(ids))

    with ThreadPoolExecutor(max_workers=COLLECT_WORKERS, thread_name_prefix="craft-collect") as pool:
        list(pool.map(one, ids))
    if auth_error:
        raise auth_error[0]
    return prices


def report_is_stale(report: dict, now: Optional[datetime] = None, max_age_hours: int = REPORT_MAX_AGE_HOURS) -> bool:
    try:
        ts = datetime.fromisoformat(str(report.get("generated_at") or ""))
    except ValueError:
        return True
    return (now or datetime.now()) - ts >= timedelta(hours=max_age_hours)


class CraftRunner:
    """Executa a coleta em segundo plano (1 por vez) e agenda a diária."""

    def __init__(self, fetch_stores: FetchStoresFn, grade_fn: Optional[GradeFn] = None) -> None:
        self._fetch = fetch_stores
        self._grade = grade_fn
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
            prices = collect_prices(recipes, self._fetch, progress=self._progress,
                                    extra_names=grade_item_names(load_grade_steps()), grade_fn=self._grade)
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


def get_craft_runner(fetch_stores: FetchStoresFn, grade_fn: Optional[GradeFn] = None) -> CraftRunner:
    global _runner
    with _runner_lock:
        if _runner is None:
            _runner = CraftRunner(fetch_stores, grade_fn)
        return _runner
