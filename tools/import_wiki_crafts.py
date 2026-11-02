"""
Importa da wiki Hero Saga tudo o que se cria/troca a partir de outros itens:

- Guia de Criações — habilidades de classe (poções, runas, toxinas…);
- Mercado de Trocas — NPCs que trocam moedas, materiais e Zeny por equipamentos,
  encantamentos e consumíveis;
- Reform — iniciador + equipamento base + materiais → equipamento reformado;
- demais páginas (episódios, instâncias, equipamentos, Singularidade, Pesadelo dos
  Heróis…): tabelas de troca/forja [base] + custo → produto;
- Grade (@gradear): custo de cada passo (gemas Éter / Aetherium / Arcanium + Zeny).

Gera ``data/craft_recipes.json`` usado pela aba "Lucro por Craft".

Uso:
    python tools/import_wiki_crafts.py
    python tools/import_wiki_crafts.py --dry-run
    python tools/import_wiki_crafts.py --html-dir pasta_com_html_salvo
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from html import unescape
from html.parser import HTMLParser
from typing import Dict, List, Optional, Tuple

import requests

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_OUT = os.path.join(_ROOT, "data", "craft_recipes.json")
WIKI_BASE = "https://wiki.rpgherosaga.com"

_ICON_ID_RE = re.compile(r"processicon[^\"'\s]*?id=(\d+)", re.I)

# Premissas por habilidade (o rendimento e a chance dependem dos atributos do
# personagem — a wiki não traz um número fixo). São valores conservadores que o
# usuário pode sobrescrever por receita na UI.
#   yield  = itens produzidos por tentativa (média conservadora)
#   chance = probabilidade de sucesso por tentativa
#   extra  = consumíveis da habilidade fora da tabela [(item_id, qtd, nome)]
SKILL_DEFAULTS: Dict[str, dict] = {
    "Preparar Poção": {"yield": 1, "chance": 0.7, "extra": [[7134, 1, "Vasilha de Mistura"]]},
    "Farmacologia Avançada": {"yield": 6, "chance": 1.0, "extra": []},
    "Culinária Avançada": {"yield": 1, "chance": 0.9, "extra": []},
    "Bionic Pharmacy": {"yield": 11, "chance": 1.0, "extra": []},
    "Perícia em Runas": {"yield": 1, "chance": 0.5, "extra": []},
    "Criar Toxina": {"yield": 1, "chance": 0.5, "extra": []},
    "Análise Elemental": {"yield": 1, "chance": 0.9, "extra": []},
    "Criar Conversor Elemental": {"yield": 1, "chance": 1.0, "extra": []},
}


_PRODUCT_HEADERS = {"Produto", "Item", "Prato", "Runa", "Toxina", "Pedra Elemental", "Conversor"}


class _Node:
    __slots__ = ("tag", "attrs", "children", "text")

    def __init__(self, tag: str, attrs: dict):
        self.tag = tag
        self.attrs = attrs
        self.children: List["_Node"] = []
        self.text: List[str] = []


class _TreeParser(HTMLParser):
    """Árvore mínima: só o necessário para títulos (h2/h3) e tabelas."""

    _VOID = {"img", "br", "hr", "input", "meta", "link", "source", "col", "wbr"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = _Node("root", {})
        self.stack = [self.root]

    # A wiki (HTML minificado) omite </tr>, </td>, </th>: fecha implicitamente.
    _IMPLICIT = {"tr": ("tr",), "td": ("td", "th"), "th": ("td", "th")}

    def handle_starttag(self, tag, attrs):
        closes = self._IMPLICIT.get(tag)
        if closes:
            for i in range(len(self.stack) - 1, 0, -1):
                t = self.stack[i].tag
                if t in closes:
                    del self.stack[i:]
                    break
                if t == "table" or (tag != "tr" and t == "tr"):
                    break
        node = _Node(tag, dict(attrs))
        self.stack[-1].children.append(node)
        if tag not in self._VOID:
            self.stack.append(node)

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, 0, -1):
            if self.stack[i].tag == tag:
                del self.stack[i:]
                return

    def handle_data(self, data):
        self.stack[-1].children.append(data)


def _text(node) -> str:
    if isinstance(node, str):
        return node
    if node.tag == "img":
        return ""
    return "".join(_text(c) for c in node.children)


def _clean(s: str) -> str:
    return re.sub(r"\s+", " ", unescape(s or "").replace("​", "")).strip()


def _parse_int(s: str) -> int:
    return int(s.replace(".", "").replace(",", ""))


# "20x", "1.000", "5" logo antes do item (sem "~" colado: "+9~20" é faixa de refino)
_QTY_BEFORE_RE = re.compile(r"(?:^|\s)(\d[\d.]*)\s*x?\s*$", re.I)
_ZENY_RE = re.compile(r"(\d[\d.]*)\s*(?:zenys?|z)\b", re.I)  # "175.000 Zeny", "1.000.000.000 zenys", "500.000z"


def _item_link_id(node) -> Optional[int]:
    """ID do item se o nó for o link do componente de item da wiki (<a><img processicon>…)."""
    if isinstance(node, str) or node.tag != "a":
        return None
    stack = list(node.children)
    while stack:
        c = stack.pop()
        if isinstance(c, str):
            continue
        if c.tag == "img":
            m = _ICON_ID_RE.search(c.attrs.get("src") or "")
            if m:
                return int(m.group(1))
        stack.extend(c.children)
    return None


def _cell_items(node) -> Tuple[List[dict], int]:
    """Itens de uma célula (``[qtd[x]] <item>``) e custo em Zeny escrito na célula."""
    out: List[dict] = []
    zeny = 0
    pending: Optional[int] = None

    def on_text(t: str):
        nonlocal pending, zeny
        t = _clean(t)
        if not t:
            return
        for m in _ZENY_RE.finditer(t):
            zeny += _parse_int(m.group(1))
        t = _ZENY_RE.sub(" ", t)
        m = _QTY_BEFORE_RE.search(t)
        pending = _parse_int(m.group(1)) if m else None

    def walk(n):
        nonlocal pending
        if isinstance(n, str):
            on_text(n)
            return
        iid = _item_link_id(n)
        if iid is None and n.tag == "img":  # ícone solto (sem link)
            m = _ICON_ID_RE.search(n.attrs.get("src") or "")
            iid = int(m.group(1)) if m else None
            if iid is not None:
                out.append({"id": iid, "qty": pending, "name": _clean(n.attrs.get("alt") or "")})
                pending = None
            return
        if iid is not None:
            name = _clean(_text(n)) or _clean(next(
                (c.attrs.get("alt") or "" for c in n.children if not isinstance(c, str) and c.tag == "img"), ""))
            out.append({"id": iid, "qty": pending, "name": name})
            pending = None
            return
        for c in n.children:
            walk(c)

    walk(node)
    return out, zeny


def _generic_name(name: str, iid: int) -> str:
    """A wiki às vezes só tem "Item #123" (nome carregado por JS): vira vazio."""
    return "" if not name or re.fullmatch(r"(?:item\s*#?\s*)?\d+", name, re.I) else name


def _expand_table(table: _Node) -> List[List[Optional[_Node]]]:
    """Linhas da tabela com ``rowspan``/``colspan`` expandidos."""
    rows: List[_Node] = []

    def find_rows(n):
        for c in n.children:
            if isinstance(c, str):
                continue
            if c.tag == "tr":
                rows.append(c)
            elif c.tag != "table":
                find_rows(c)

    find_rows(table)
    grid: List[List[Optional[_Node]]] = []
    carry: Dict[int, List] = {}  # col → [node, linhas restantes]
    for tr in rows:
        cells = [c for c in tr.children if not isinstance(c, str) and c.tag in ("td", "th")]
        line: List[Optional[_Node]] = []
        col = 0
        it = iter(cells)
        while True:
            if col in carry:
                node, left = carry[col]
                line.append(node)
                if left <= 1:
                    del carry[col]
                else:
                    carry[col][1] = left - 1
                col += 1
                continue
            c = next(it, None)
            if c is None:
                break
            span = int(c.attrs.get("rowspan") or 1)
            for _ in range(int(c.attrs.get("colspan") or 1)):
                line.append(c)
                if span > 1:
                    carry[col] = [c, span - 1]
                col += 1
        while col in carry:  # rowspans à direita sem células novas na linha
            node, left = carry[col]
            line.append(node)
            if left <= 1:
                del carry[col]
            else:
                carry[col][1] = left - 1
            col += 1
        grid.append(line)
    return grid


def _table_recipes(table, *, source: str, group: str, product_headers, noqty_is_one: bool,
                   yield_=1.0, chance=1.0, extra=()) -> List[dict]:
    """Receitas de uma tabela: coluna do produto + demais células = custo.

    ``noqty_is_one``: item sem quantidade conta como 1 consumido (Reform: iniciador e
    item base); senão é ignorado (manuais/livros da criação, que não são gastos)."""
    grid = _expand_table(table)
    if len(grid) < 2:
        return []
    header = [_clean(_text(c)) if c is not None else "" for c in grid[0]]
    pcol = next((i for i, h in enumerate(header) if h in product_headers), None)
    if pcol is None:
        return []
    out: List[dict] = []
    for line in grid[1:]:
        if len(line) <= pcol or line[pcol] is None:
            continue
        prods, _ = _cell_items(line[pcol])
        if len(prods) != 1:
            continue
        prod = prods[0]
        ingredients: List[dict] = []
        zeny = 0
        seen_cells = set()
        for i, cell in enumerate(line):
            if i == pcol or cell is None or id(cell) in seen_cells or cell is line[pcol]:
                continue
            seen_cells.add(id(cell))
            items, z = _cell_items(cell)
            zeny += z
            for it in items:
                qty = it["qty"] or (1 if noqty_is_one else None)
                if qty:
                    ingredients.append({"id": it["id"], "qty": qty, "name": _generic_name(it["name"], it["id"])})
        if not ingredients and not zeny:
            continue
        for eid, eqty, ename in extra:
            ingredients.append({"id": eid, "qty": eqty, "name": ename})
        out.append({
            "source": source,
            "skill": group,
            "product_id": prod["id"],
            "product_name": _generic_name(prod["name"], prod["id"]),
            "product_qty": prod["qty"] or 1,
            "ingredients": ingredients,
            "zeny": zeny,
            "yield": yield_ * (prod["qty"] or 1),
            "chance": chance,
        })
    return out


def _walk_tables(root, on_heading, on_table):
    def visit(n):
        if isinstance(n, str):
            return
        if n.tag in ("h1", "h2", "h3", "h4"):
            on_heading(n.tag, _clean(_text(n)))
            return
        if n.tag == "table":
            on_table(n)
            return
        if n.tag == "details":
            on_heading("details", _details_title(n))
        for c in n.children:
            visit(c)

    visit(root)


def _find_class(node, cls: str):
    if isinstance(node, str):
        return None
    if cls in (node.attrs.get("class") or "").split():
        return node
    for c in node.children:
        f = _find_class(c, cls)
        if f is not None:
            return f
    return None


def _details_title(details) -> str:
    n = _find_class(details, "merc-npc-nome")
    return _clean(_text(n)) if n is not None else ""


def parse_skill_recipes(html: str) -> List[dict]:
    """Guia de Criações: habilidades de classe (poções, runas, toxinas…)."""
    p = _TreeParser()
    p.feed(html)
    out: List[dict] = []
    state = {"section": ""}

    def on_heading(tag, title):
        if title in SKILL_DEFAULTS:
            state["section"] = title
        elif tag == "h2":
            state["section"] = ""

    def on_table(t):
        sec = state["section"]
        if not sec:
            return
        d = SKILL_DEFAULTS[sec]
        out.extend(_table_recipes(t, source="Criação", group=sec, product_headers=_PRODUCT_HEADERS,
                                  noqty_is_one=False, yield_=d["yield"], chance=d["chance"], extra=d["extra"]))

    _walk_tables(p.root, on_heading, on_table)
    return out


def parse_trade_recipes(html: str) -> List[dict]:
    """Mercado de Trocas: NPCs que trocam moedas/materiais/Zeny por itens."""
    p = _TreeParser()
    p.feed(html)
    out: List[dict] = []
    state = {"npc": ""}

    def on_heading(tag, title):
        if tag == "details":
            state["npc"] = title

    def on_table(t):
        if state["npc"]:
            out.extend(_table_recipes(t, source="Troca NPC", group=state["npc"], product_headers={"Item"},
                                      noqty_is_one=False))

    _walk_tables(p.root, on_heading, on_table)
    return out


def parse_reform_recipes(html: str) -> List[dict]:
    """Reform: iniciador + item base + materiais → item reformado."""
    p = _TreeParser()
    p.feed(html)
    out: List[dict] = []
    state = {"title": "Reform"}

    def on_heading(tag, title):
        if tag in ("h2", "h3"):
            state["title"] = f"Reform · {title}" if title and title != "Equipamentos" else "Reform"

    def on_table(t):
        out.extend(_table_recipes(t, source="Reform", group=state["title"],
                                  product_headers={"Item Resultado"}, noqty_is_one=True))

    _walk_tables(p.root, on_heading, on_table)
    return out


# --- Páginas de conteúdo (episódios, instâncias, equipamentos, Singularidade…) ---------
# Cabeçalhos reconhecidos (comparação por início do texto, sem acento/caixa importar):
_C_PRODUCT = ("item resultado", "item reformado", "arma reformada", "coroa runica reformada",
              "arma time gap reformada", "arma flush", "arma muqaddas", "yorscalf", "para", "item")
_C_BASE = ("de", "arma base", "equipamento base", "item base", "arma dim base", "elmo base")
_C_COST = ("custo", "zeny", "materiais", "itens necessarios", "requisitos", "valor")


def _norm_header(h: str) -> str:
    import unicodedata
    s = unicodedata.normalize("NFKD", h or "").encode("ascii", "ignore").decode().lower()
    return re.sub(r"\s+", " ", s).strip()


def _header_kind(h: str) -> str:
    n = _norm_header(h)
    if not n:
        return ""
    for k in _C_BASE:
        if n == k or n.startswith(k + " "):
            return "base"
    for k in _C_PRODUCT:
        if n == k or n.startswith(k + " ") or n.startswith(k + "("):
            return "product"
    for k in _C_COST:
        if n == k or n.startswith(k):
            return "cost"
    return ""


def _content_table_recipes(table, *, source: str, group: str) -> List[dict]:
    """Tabela genérica de troca/forja: [base] + custo (qtd×item, Zeny) → produto.

    Item sem quantidade na coluna base conta 1 (consumido); várias opções na base
    ("A ou B") viram variantes. Corrige a tabela do Ep. 21 em que o produto está
    na última coluna e a coluna "Item" traz o equipamento base (+12 Grade A)."""
    grid = _expand_table(table)
    hrow = None
    kinds: List[str] = []
    for ri, row in enumerate(grid[:3]):
        ks = [_header_kind(_clean(_text(c))) if c is not None else "" for c in row]
        if "product" in ks and "cost" in ks or ("product" in ks and "base" in ks):
            hrow, kinds = ri, ks
            break
    if hrow is None:
        return []
    pcol = kinds.index("product")
    out: List[dict] = []
    for line in grid[hrow + 1:]:
        if len(line) <= pcol or line[pcol] is None:
            continue
        prods, _ = _cell_items(line[pcol])
        if len(prods) != 1:
            continue
        prod = prods[0]
        bases: List[dict] = []
        ingredients: List[dict] = []
        zeny = 0
        swapped = None
        seen = {id(line[pcol])}
        for i, cell in enumerate(line):
            if cell is None or id(cell) in seen or i >= len(kinds):
                continue
            seen.add(id(cell))
            kind = kinds[i]
            items, z = _cell_items(cell)
            if kind == "base":
                bases.extend(it for it in items if not it["qty"])
                ingredients.extend(it for it in items if it["qty"])
            elif kind == "cost":
                zeny += z
                for it in items:
                    if it["qty"]:
                        ingredients.append(it)
                    elif re.search(r"\+0\s*$", _clean(_text(cell)).split(it["name"] or "\0")[0] or ""):
                        swapped = it  # "+0 <item>" na coluna de custo = produto real
        if swapped is not None and re.search(r"\+\d+|grade", _clean(_text(line[pcol])), re.I):
            bases, prod = [prod], swapped
        if not ingredients and not zeny and not bases:
            continue
        for alt in (bases or [None]):
            ings = ([{"id": alt["id"], "qty": 1, "name": alt["name"]}] if alt else []) + [
                {"id": it["id"], "qty": it["qty"], "name": it["name"]} for it in ingredients]
            out.append({
                "source": source,
                "skill": group,
                "product_id": prod["id"],
                "product_name": _generic_name(prod["name"], prod["id"]),
                "product_qty": prod["qty"] or 1,
                "ingredients": [{**x, "name": _generic_name(x["name"], x["id"])} for x in ings],
                "zeny": zeny,
                "yield": float(prod["qty"] or 1),
                "chance": 1.0,
            })
    return out


def parse_content_recipes(html: str, title: str = "") -> List[dict]:
    """Trocas/forjas espalhadas nas páginas de episódios, instâncias e equipamentos."""
    p = _TreeParser()
    p.feed(html)
    out: List[dict] = []
    state = {"page": title, "section": ""}

    def on_heading(tag, text):
        if tag == "h1":
            state["page"] = text
            state["section"] = ""
        elif tag in ("h2", "h3"):
            state["section"] = text

    def on_table(t):
        group = state["page"] + (f" · {state['section']}" if state["section"] else "")
        out.extend(_content_table_recipes(t, source="Episódios e instâncias", group=group))

    _walk_tables(p.root, on_heading, on_table)
    return out


def parse_recipes(html: str) -> List[dict]:
    """Compatibilidade: só o Guia de Criações."""
    return parse_skill_recipes(html)


def dedupe(recipes: List[dict]) -> List[dict]:
    """Mesmo produto com o mesmo custo entra uma vez, mesmo vindo de páginas diferentes
    (ex.: Gaebolg aparece no Mercado de Trocas e na página do Ep. 21) — fica a 1ª fonte."""
    seen = set()
    out = []
    for r in recipes:
        sig = (r["product_id"], r["zeny"], tuple(sorted((i["id"], i["qty"]) for i in r["ingredients"])))
        if sig in seen:
            continue
        seen.add(sig)
        out.append(r)
    # chave única por receita: o mesmo produto pode ter custos diferentes
    count: Dict[tuple, int] = {}
    for r in out:
        k = (r["source"], r["skill"], r["product_id"])
        count[k] = count.get(k, 0) + 1
        r["variant"] = count[k]
    return out


# Grade (@gradear) — wiki/grade. Não é receita (o item continua o mesmo, só sobe de
# grade): vira uma tabela de custo por tentativa e custo esperado por sucesso.
#   (grupo, de, para, gema_id, gema_nome, qtd_gema, zeny, chance, item_bonus, qtd_bonus, quebra)
_ETEL_DUST = (1000337, "Pó de Éter Abençoado")
_CONSAGRADA = (70005, "Pedra Consagrada")
GRADE_STEPS = [
    *[("Armas Nv. 5 e Armaduras Nv. 2 (+11)", a, b, gid, gname, 1, 175_000, ch, *_ETEL_DUST, bonus, True)
      for a, b, gid, gname, ch, bonus in (
          ("Sem grade", "D", 1000325, "Aquamarina Etéreo", 0.70, 1),
          ("D", "C", 1000326, "Topázio Etéreo", 0.60, 3),
          ("C", "B", 1000327, "Ametista Etéreo", 0.50, 5),
          ("B", "A", 1000328, "Âmbar Etéreo", 0.40, 7))],
    *[("Armaduras Nv. 3 (+11~15, sem quebra)", a, b, gid, gname, n, z, ch, *_ETEL_DUST, bonus, False)
      for a, b, gid, gname, n, z, ch, bonus in (
          ("Sem grade", "D", 1000325, "Aquamarina Etéreo", 20, 300_000_000, 0.70, 4),
          ("D", "C", 1000326, "Topázio Etéreo", 30, 320_000_000, 0.60, 6),
          ("C", "B", 1000327, "Ametista Etéreo", 40, 340_000_000, 0.50, 5),
          ("B", "A", 1000328, "Âmbar Etéreo", 50, 360_000_000, 0.40, 8))],
    *[("Shadows (sem quebra)", a, b, gid, gname, n, z, ch, *_CONSAGRADA, bonus, False)
      for a, b, gid, gname, n, z, ch, bonus in (
          ("Sem grade (+12)", "D", 70003, "Aetherium", 10, 250_000_000, 0.15, 2),
          ("D (+12)", "C", 70003, "Aetherium", 20, 250_000_000, 0.10, 4),
          ("C (+12)", "B", 70004, "Arcanium", 10, 300_000_000, 0.05, 5),
          ("B", "A", 70004, "Arcanium", 20, 500_000_000, None, 6))],
]


def grade_steps() -> List[dict]:
    keys = ("group", "from", "to", "gem_id", "gem_name", "gems", "zeny", "chance",
            "bonus_id", "bonus_name", "bonus_qty", "breaks")
    return [dict(zip(keys, s)) for s in GRADE_STEPS]


def _fetch(url: str) -> str:
    resp = requests.get(url, timeout=30, headers={"User-Agent": "Mozilla/5.0"})
    resp.raise_for_status()
    return resp.text


def _content_slugs(html_dir: Optional[str]) -> List[str]:
    """Todas as páginas da wiki (sitemap), menos as já tratadas e os changelogs."""
    if html_dir:
        slugs = [f[:-5].replace("__", "/") for f in sorted(os.listdir(html_dir)) if f.endswith(".html")]
    else:
        xml = _fetch(f"{WIKI_BASE}/sitemap.xml")
        slugs = [u.replace(WIKI_BASE + "/", "").strip("/") for u in re.findall(r"<loc>([^<]+)</loc>", xml)]
    fixed = {s for s, _ in SOURCES}
    return [s for s in slugs if s and s not in fixed and "/" in s
            and not s.startswith(("changelogs/", "destaques/changelog"))]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--html-dir", help="pasta com HTML salvo (<slug com __>.html, ex.: guias__reform.html)")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)

    def page(slug: str) -> str:
        if args.html_dir:
            with open(os.path.join(args.html_dir, slug.replace("/", "__") + ".html"), encoding="utf-8") as f:
                return f.read()
        return _fetch(f"{WIKI_BASE}/{slug}")

    recipes: List[dict] = []
    for slug, parser in SOURCES:
        found = parser(page(slug))
        print(f"  {slug}: {len(found)} receitas")
        recipes.extend(found)
    content = 0
    for slug in _content_slugs(args.html_dir):
        found = parse_content_recipes(page(slug), slug)
        if found:
            print(f"  {slug}: {len(found)} receitas")
            content += len(found)
            recipes.extend(found)
    recipes = dedupe(recipes)
    by_source: Dict[str, int] = {}
    for r in recipes:
        by_source[r["source"]] = by_source.get(r["source"], 0) + 1
    for k, v in by_source.items():
        print(f"  {k}: {v}")
    print(f"Total: {len(recipes)} receitas (+ {len(GRADE_STEPS)} passos de grade)")
    if args.dry_run:
        return 0
    with open(_OUT, "w", encoding="utf-8") as f:
        json.dump({"source": WIKI_BASE, "recipes": recipes, "grade_steps": grade_steps()},
                  f, ensure_ascii=False, separators=(",", ":"))
    print(f"Gravado em {_OUT}")
    return 0


SOURCES = (
    ("guias/guia-de-criacoes", parse_skill_recipes),
    ("guias/mercado-de-trocas", parse_trade_recipes),
    ("guias/reform", parse_reform_recipes),
)


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
