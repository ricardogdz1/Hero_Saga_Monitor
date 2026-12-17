"""
Fetch e parse da loja de um vendedor (viewshop).
URL: /?module=vending&action=viewshop&id={VENDOR_ID}
"""

from __future__ import annotations

import copy
import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import urljoin

from gdz_monitor.core.constants import BASE_URL

logger = logging.getLogger(__name__)

# Lojas lidas há pouco (pela grade ou pela tela) — abrir uma delas não volta ao site.
RECENT_SHOP_TTL = 90.0
_recent_shops: Dict[int, tuple] = {}
_recent_lock = threading.Lock()
# Lojas sendo abertas na tela: a busca de grade (2º plano) espera para não disputar o site.
_foreground = {"n": 0}
_foreground_cond = threading.Condition()


def _remember_shop(vid: int, data: dict) -> None:
    if data.get("ok"):
        with _recent_lock:
            _recent_shops[vid] = (time.monotonic(), copy.deepcopy(data))


def _wait_foreground_idle(timeout: float = 30.0) -> None:
    with _foreground_cond:
        _foreground_cond.wait_for(lambda: _foreground["n"] == 0, timeout=timeout)


def extract_vendor_id(href: str) -> Optional[int]:
    if not href:
        return None
    m = re.search(r"[?&]id=(\d+)", str(href), re.I)
    if not m:
        return None
    try:
        return int(m.group(1))
    except (TypeError, ValueError):
        return None


def _cell_text(td) -> str:
    if td is None:
        return ""
    return td.get_text(" ", strip=True)


GRADES = ("D", "C", "B", "A", "R", "S", "SS")


def normalize_grade(value) -> str:
    """Grade de encantamento (D, C, B, A, R, S, SS) ou "" quando o item não tem."""
    s = str(value or "").strip().upper()
    if s.startswith("GRADE"):
        s = s[5:].strip()
    return s if s in GRADES else ""


def parse_grade_cell(td) -> str:
    """Lê a célula «Grade» do viewshop (``div.item-grade.grade-x`` / «Nenhum»)."""
    if td is None:
        return ""
    box = td.find(class_="item-grade")
    if box is None:
        return normalize_grade(_cell_text(td))
    strong = box.find("strong")
    g = normalize_grade(strong.get_text(strip=True) if strong else "")
    if g:
        return g
    for cls in box.get("class") or []:
        if cls.lower().startswith("grade-"):
            g = normalize_grade(cls[6:])
            if g:
                return g
    img = box.find("img", alt=True)
    return normalize_grade(img.get("alt") if img else "")


def parse_slot_item_id(td) -> Optional[int]:
    """ID da carta/encantamento na célula «Slot N» (o site mostra só o ícone, sem texto)."""
    if td is None:
        return None
    box = td.find(attrs={"data-item-id": True})
    raw = str(box.get("data-item-id") or "").strip() if box else ""
    if raw.isdigit() and int(raw) > 0:
        return int(raw)
    a = td.find("a", href=re.compile(r"module=item", re.I))
    return extract_vendor_id(a["href"]) if a else None


def build_slot_items(slot_ids: List[Optional[int]], slots_text: str) -> List[dict]:
    """
    Slots ocupados: ``[{"slot": 1..4, "item_id": int, "kind": "card"|"enchant"}]``.

    O item tem ``[N]`` aberturas para carta; o que ocupa slot além delas é encantamento.
    """
    m = re.search(r"\d+", str(slots_text or ""))
    card_slots = int(m.group(0)) if m else 0
    return [
        {"slot": n, "item_id": iid, "kind": "card" if n <= card_slots else "enchant"}
        for n, iid in enumerate(slot_ids, start=1)
        if iid
    ]


def _col_index(headers: List[str], *needles: str) -> Optional[int]:
    for i, raw in enumerate(headers):
        h = (raw or "").lower()
        for n in needles:
            if n in h:
                return i
    return None


def parse_viewshop_html(html: str, *, base_url: str = BASE_URL) -> dict:
    from bs4 import BeautifulSoup

    if not (html or "").strip():
        return {"ok": False, "error": "Resposta vazia do servidor."}

    soup = BeautifulSoup(html, "html.parser")

    vd = soup.find(class_="vendor-details")
    table = soup.find("table", class_="items-table") or soup.find("table")
    if not vd and not table:
        if soup.find("h2", string=re.compile(r"Acesso Restrito", re.I)):
            return {"ok": False, "error": "Acesso restrito à loja."}
        return {"ok": False, "error": "Não foi possível carregar a loja. Tente novamente."}

    vendor_name = ""
    shop_title = ""
    currency = ""
    autotrade = ""
    avatar_url = ""
    go_cmd = ""
    navi_cmd = ""

    if vd:
        vn = vd.find(class_="vendor-name")
        if vn:
            vendor_name = vn.get_text(strip=True)
        h3 = vd.find("h3")
        if h3:
            shop_title = h3.get_text(" ", strip=True)
            if shop_title.lower().startswith("loja:"):
                shop_title = shop_title[5:].strip()
        cb = vd.find(class_="currency-type-badge")
        if cb:
            currency = cb.get_text(strip=True)
        ab = vd.find(class_="autotrade-badge")
        if ab:
            autotrade = ab.get_text(strip=True)
        card = vd.find(class_="character-card")
        if card:
            img = card.find("img", src=True)
            if img and img.get("src"):
                avatar_url = urljoin(base_url, img["src"])
        for code in vd.find_all("code"):
            t = code.get_text(strip=True)
            if t.startswith("@go"):
                go_cmd = t
        navi_a = vd.find("a", class_="copy-navi-link")
        if navi_a:
            navi_cmd = (navi_a.get("data-navi") or navi_a.get_text(strip=True) or "").strip()

    items: List[Dict[str, Any]] = []

    if table:
        hdr_tr = table.find("tr")
        headers = [th.get_text(strip=True) for th in hdr_tr.find_all("th")] if hdr_tr else []
        idx = {
            "id": _col_index(headers, "id"),
            "name": _col_index(headers, "nome"),
            "refine": _col_index(headers, "refin"),
            "grade": _col_index(headers, "grade"),
            "slots": _col_index(headers, "slots"),
            "slot1": _col_index(headers, "slot 1"),
            "slot2": _col_index(headers, "slot 2"),
            "slot3": _col_index(headers, "slot 3"),
            "slot4": _col_index(headers, "slot 4"),
            "random": _col_index(headers, "random", "encantamento", "lapine"),
            "price": _col_index(headers, "pre"),
            "qty": _col_index(headers, "quant"),
        }

        def col(cols, key: str, fallback: int) -> str:
            j = idx.get(key)
            if j is not None and j < len(cols):
                return _cell_text(cols[j])
            if fallback < len(cols):
                return _cell_text(cols[fallback])
            return ""

        def col_el(cols, key: str, fallback: int):
            j = idx.get(key)
            if j is not None and j < len(cols):
                return cols[j]
            if fallback < len(cols):
                return cols[fallback]
            return None

        for row in table.find_all("tr")[1:]:
            cols = row.find_all("td")
            if len(cols) < 3:
                continue

            id_td = col_el(cols, "id", 0)
            name_td = col_el(cols, "name", 1)
            item_id = None
            item_name = col(cols, "name", 1)
            if id_td:
                a = id_td.find("a", href=True)
                if a:
                    m = re.search(r"id=(\d+)", a.get("href", ""), re.I)
                    if m:
                        item_id = int(m.group(1))
                if item_id is None:
                    try:
                        item_id = int(re.sub(r"\D", "", id_td.get_text(strip=True)) or 0) or None
                    except (TypeError, ValueError):
                        item_id = None
            if name_td:
                na = name_td.find("a")
                if na:
                    item_name = na.get_text(" ", strip=True) or item_name

            refine_raw = col(cols, "refine", 2)
            refine = 0
            rm = re.search(r"\+?\s*(\d+)", refine_raw or "")
            if rm:
                refine = int(rm.group(1))

            icon_url = ""
            if name_td:
                ic = name_td.find("img", src=True)
                if ic and ic.get("src"):
                    icon_url = urljoin(base_url, ic["src"])
            if not icon_url and item_id:
                icon_url = f"{base_url}/?module=image&action=processicon&id={item_id}"

            price_raw = col(cols, "price", 9 if len(cols) > 9 else len(cols) - 2)
            qty_raw = col(cols, "qty", 10 if len(cols) > 10 else len(cols) - 1)

            items.append({
                "item_id": item_id,
                "item_name": item_name or (f"Item {item_id}" if item_id else "—"),
                "icon_url": icon_url,
                "refinement": refine,
                "grade": parse_grade_cell(cols[idx["grade"]]) if idx.get("grade") is not None and idx["grade"] < len(cols) else "",
                "slots": col(cols, "slots", 3),
                "slot1": col(cols, "slot1", 4),
                "slot2": col(cols, "slot2", 5),
                "slot3": col(cols, "slot3", 6),
                "slot4": col(cols, "slot4", 7),
                "slot_items": build_slot_items(
                    [parse_slot_item_id(col_el(cols, f"slot{n}", 3 + n)) for n in range(1, 5)],
                    col(cols, "slots", 3),
                ),
                "random_options": col(cols, "random", 8),
                "price_text": price_raw,
                "quantity": max(1, int(re.sub(r"\D", "", qty_raw) or "1") or 1),
            })

    return {
        "ok": True,
        "vendor_name": vendor_name,
        "shop_title": shop_title or vendor_name or "Loja",
        "currency": currency,
        "autotrade": autotrade,
        "avatar_url": avatar_url,
        "go_cmd": go_cmd,
        "navi_cmd": navi_cmd,
        "items": items,
        "item_count": len(items),
    }


def parse_vending_index_html(html: str) -> List[int]:
    """IDs das lojas (viewshop) listadas na página Hero Comércio (?module=vending)."""
    from bs4 import BeautifulSoup

    if not (html or "").strip():
        return []
    soup = BeautifulSoup(html, "html.parser")
    ids: List[int] = []
    for a in soup.find_all("a", href=True):
        href = a.get("href", "")
        if "viewshop" not in href.lower():
            continue
        vid = extract_vendor_id(href)
        if vid and vid not in ids:
            ids.append(vid)
    return ids


def search_vendor_ids_by_char(char_name, *, force_refresh: bool = True) -> List[int]:
    """
    Lojas abertas cujo personagem contém ``char_name`` (filtro do próprio site;
    casa por trecho do nome — quem chama confere o nome exato no viewshop).
    """
    from urllib.parse import quote

    from gdz_monitor.services.market.stores_scraper import HerosagaScraper

    name = str(char_name or "").strip()
    if not name:
        return []
    url = f"{BASE_URL}/?module=vending&action=index&char_name={quote(name)}"
    html = HerosagaScraper()._fetch_url(url, timeout=25, force_refresh=force_refresh)
    return parse_vending_index_html(html or "")


def annotate_stores_with_grade(
    item_id,
    stores: List[dict],
    *,
    fetch_shop_fn: Optional[Callable[[int], dict]] = None,
    max_workers: int = 1,
    max_shops: int = 40,
    cancelled: Optional[Callable[[], bool]] = None,
) -> List[dict]:
    """
    Preenche ``store["grade"]`` e ``store["slot_items"]`` nas lojas da página do item.

    A tabela «Lojas Abertas» do site não mostra a grade nem as cartas e
    encantamentos; eles só aparecem no viewshop. Cada loja (``vendor_id``) é aberta uma vez e a linha é casada
    por item, refino e preço unitário. Sem grade (ou sem casamento) = "".
    ``cancelled()`` verdadeiro faz as lojas ainda não abertas serem puladas.
    Uma loja por vez: o site atende a sessão em fila, então paralelo não acelera
    e só atrasa a loja que o usuário clicar.
    """
    from gdz_monitor.services.market.price_parse import parse_price_cell

    try:
        iid = int(item_id)
    except (TypeError, ValueError):
        return stores
    fetch = fetch_shop_fn or fetch_vendor_shop
    vids: List[int] = []
    for st in stores or []:
        try:
            vid = int(st.get("vendor_id") or 0)
        except (TypeError, ValueError):
            vid = 0
        if vid > 0 and vid not in vids:
            vids.append(vid)
    # Mais baratas primeiro: são as que o usuário costuma abrir (e ficam em cache).
    first_price: Dict[int, float] = {}
    for st in stores or []:
        try:
            vid, price = int(st.get("vendor_id") or 0), float(st.get("price") or 0)
        except (TypeError, ValueError):
            continue
        if vid > 0 and price > 0:
            first_price[vid] = min(price, first_price.get(vid, price))
    vids.sort(key=lambda v: first_price.get(v, float("inf")))
    vids = vids[:max_shops]
    if not vids:
        return stores

    def _load(vid: int):
        _wait_foreground_idle()
        if cancelled is not None and cancelled():
            return vid, {}
        try:
            shop = fetch(vid) or {}
            _remember_shop(vid, shop)
            return vid, shop
        except Exception as exc:  # noqa: BLE001 — falha numa loja não trava as outras
            from gdz_monitor.adapters.herosaga_session import HerosagaAuthRequired

            if isinstance(exc, HerosagaAuthRequired):
                raise
            logger.debug("annotate_stores_with_grade %s: %s", vid, exc)
            return vid, {}

    with ThreadPoolExecutor(max_workers=max(1, min(max_workers, len(vids)))) as pool:
        shops = dict(pool.map(_load, vids))

    pools: Dict[int, List[dict]] = {}
    for vid, shop in shops.items():
        rows = []
        for it in (shop.get("items") or []) if shop.get("ok") else []:
            if not isinstance(it, dict) or it.get("item_id") != iid:
                continue
            rows.append({
                "refinement": int(it.get("refinement") or 0),
                "price": float(parse_price_cell(str(it.get("price_text") or "")) or 0),
                "grade": normalize_grade(it.get("grade")),
                "slot_items": list(it.get("slot_items") or []),
            })
        pools[vid] = rows

    for st in stores or []:
        st.setdefault("grade", "")
        st.setdefault("slot_items", [])
        try:
            vid = int(st.get("vendor_id") or 0)
        except (TypeError, ValueError):
            continue
        rows = pools.get(vid) or []
        ref = int(st.get("refinement") or 0)
        try:
            price = float(st.get("price") or 0)
        except (TypeError, ValueError):
            price = 0.0
        hit = next(
            (r for r in rows if r["refinement"] == ref and abs(r["price"] - price) < 0.005),
            None,
        )
        if hit is not None:
            rows.remove(hit)
            st["grade"] = hit["grade"]
            st["slot_items"] = hit["slot_items"]
    return stores


def fetch_vendor_shop_for_view(vendor_id, *, max_age: float = RECENT_SHOP_TTL) -> dict:
    """Loja para abrir na tela: reaproveita leitura recente e tem prioridade sobre a grade."""
    try:
        vid = int(vendor_id)
    except (TypeError, ValueError):
        vid = 0
    with _recent_lock:
        hit = _recent_shops.get(vid)
    if hit and time.monotonic() - hit[0] <= max_age:
        return copy.deepcopy(hit[1])
    with _foreground_cond:
        _foreground["n"] += 1
    try:
        data = fetch_vendor_shop(vendor_id)
    finally:
        with _foreground_cond:
            _foreground["n"] -= 1
            _foreground_cond.notify_all()
    if vid > 0:
        _remember_shop(vid, data)
    return data


def fetch_vendor_shop(vendor_id, *, force_refresh: bool = False) -> dict:
    from gdz_monitor.services.market.stores_scraper import HerosagaScraper

    try:
        vid = int(vendor_id)
    except (TypeError, ValueError):
        return {"ok": False, "error": "ID de loja inválido."}
    if vid <= 0:
        return {"ok": False, "error": "ID de loja inválido."}

    url = f"{BASE_URL}/?module=vending&action=viewshop&id={vid}"
    scraper = HerosagaScraper()
    try:
        html = scraper._fetch_url(url, timeout=25, force_refresh=force_refresh)
    except Exception as exc:  # noqa: BLE001
        logger.warning("fetch_vendor_shop %s: %s", vid, exc)
        return {"ok": False, "error": "Não foi possível carregar a loja. Tente novamente."}

    if not html:
        return {"ok": False, "error": "Não foi possível carregar a loja. Tente novamente."}

    parsed = parse_viewshop_html(html, base_url=BASE_URL)
    if not parsed.get("ok"):
        return parsed

    parsed["vendor_id"] = vid
    if not parsed.get("items"):
        parsed["empty"] = True
    return parsed
