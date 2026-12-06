"""
Testes da calculadora de drop.

As regras vêm de docs/instrucoes_calculadora_drop/ — estes testes transformam
aquela documentação em verificação executável. Os valores dos buffs vêm de
data/drop_buff_catalog.json (bundled), por isso os testes de exclusividade
verificam a *estrutura* do resultado em vez de percentuais fixos.
"""
from gdz_monitor.services.drop_calculator import (
    compute_effective_bonus,
    compute_final_chance,
    compute_pet_effective_bonus,
    load_maps_catalog,
    normalize_item_name,
)


class TestNormalizeItemName:
    def test_remove_acentos_pontuacao_e_espacos(self):
        assert normalize_item_name("  Álbum Mágico!  ") == "album magico"
        assert normalize_item_name("Cálice do Elixir Sagrado") == "calice do elixir sagrado"

    def test_vazio(self):
        assert normalize_item_name(None) == ""


class TestComputeFinalChance:
    def test_formula_multiplicativa(self):
        # 10% de base com +50% de bônus → 15%
        assert compute_final_chance(10, 50) == 15.0

    def test_formula_aditiva(self):
        assert compute_final_chance(10, 50, formula="additive") == 60.0

    def test_cap_por_item(self):
        assert compute_final_chance(10, 100, item_chance_cap=15) == 15.0

    def test_nunca_passa_de_100(self):
        assert compute_final_chance(80, 300) == 100.0

    def test_sem_bonus(self):
        assert compute_final_chance(5, 0) == 5.0


class TestComputePetEffectiveBonus:
    def test_sem_grade_mantem_base(self):
        assert compute_pet_effective_bonus(10, 0) == 10.0

    def test_grade_maior_nunca_reduz(self):
        base = 10.0
        anterior = compute_pet_effective_bonus(base, 0)
        for grade in (1, 2, 3, 4):
            atual = compute_pet_effective_bonus(base, grade)
            assert atual >= anterior
            anterior = atual


class TestComputeEffectiveBonus:
    def test_sem_nada_selecionado(self):
        r = compute_effective_bonus({})
        assert r["bonus_raw_pct"] == 0
        assert r["parts"] == []

    def test_mega_drops_sao_exclusivos_vale_o_maior(self):
        # Cálice, Chicle e Goma são exclusivos entre si: só o maior conta
        r = compute_effective_bonus({"calice": True, "chicle": True, "goma": True})
        kinds = [p["kind"] for p in r["parts"]]
        assert kinds.count("mega_max") == 1
        assert kinds.count("mega_excluded") == 2
        vencedor = next(p for p in r["parts"] if p["kind"] == "mega_max")
        assert r["bonus_raw_pct"] == vencedor["bonus_pct"]

    def test_lata_de_gatos_bloqueada_pelo_calice(self):
        r = compute_effective_bonus({"calice": True, "lata_gatos": True})
        lata = next(p for p in r["parts"] if p["id"] == "lata_gatos")
        assert lata["kind"] == "blocked"
        assert lata["bonus_pct"] == 0

    def test_lata_de_gatos_sozinha_conta(self):
        r = compute_effective_bonus({"lata_gatos": True})
        lata = next(p for p in r["parts"] if p["id"] == "lata_gatos")
        assert lata["kind"] == "cumulative"
        assert lata["bonus_pct"] > 0

    def test_buffs_cumulativos_somam(self):
        r = compute_effective_bonus({"drop_pote": True, "premium": True})
        soma = sum(p["bonus_pct"] for p in r["parts"])
        assert r["bonus_raw_pct"] == round(soma, 4)
        assert len(r["parts"]) == 2

    def test_black_candy_da_3_por_cento_de_drop_final(self):
        r = compute_effective_bonus({"black_candy": True})
        part = next(p for p in r["parts"] if p["id"] == "black_candy")
        assert part["kind"] == "final_drop" and part["final_drop_pct"] == 3
        assert r["bonus_raw_pct"] == 0 and r["final_drop_pct"] == 3
        # Soma com a Sorte do Herói (+5% final).
        assert compute_effective_bonus({"black_candy": True, "sorte_heroi": True})["final_drop_pct"] == 8

    def test_caixa_kafra_e_escudos_dao_1_por_cento_final_cada(self):
        from gdz_monitor.services.drop_calculator import load_buff_catalog_raw
        from gdz_monitor.core import resources
        ids = ("caixa_doces_kafra", "escudo_prata", "escudo_dourado")
        itens = {b["id"]: b for b in next(g for g in load_buff_catalog_raw()["grupos"] if g["id"] == "itens")["buffs"]}
        for bid in ids:
            r = compute_effective_bonus({bid: True})
            assert r["final_drop_pct"] == 1 and r["bonus_raw_pct"] == compute_effective_bonus({})["bonus_raw_pct"]
            assert resources.read_bytes("drop_buff_icons/" + itens[bid]["icon_file"])
        # Somam entre si e com a Black Candy: 1 + 1 + 1 + 3.
        todos = compute_effective_bonus({**{b: True for b in ids}, "black_candy": True})
        assert todos["final_drop_pct"] == 6

    def test_black_candy_no_catalogo_com_icone(self):
        from gdz_monitor.services.drop_calculator import load_buff_catalog_raw
        from gdz_monitor.core import resources
        itens = next(g for g in load_buff_catalog_raw()["grupos"] if g["id"] == "itens")
        buff = next(b for b in itens["buffs"] if b["id"] == "black_candy")
        assert buff["nome"] == "Black Candy" and buff["final_drop_pct"] == 3
        assert resources.read_bytes("drop_buff_icons/" + buff["icon_file"])

    def test_temporada_soma_70_por_cento(self):
        r = compute_effective_bonus({"temporada": True})
        part = next(p for p in r["parts"] if p["id"] == "temporada")
        assert part["kind"] == "cumulative" and part["bonus_pct"] == 70
        com_premium = compute_effective_bonus({"temporada": True, "premium": True})
        assert com_premium["bonus_raw_pct"] == r["bonus_raw_pct"] + 10

    def test_temporada_tem_icone_no_catalogo(self):
        from gdz_monitor.services.drop_calculator import load_buff_catalog_raw
        from gdz_monitor.core import resources
        bonus = next(g for g in load_buff_catalog_raw()["grupos"] if g["id"] == "bonus")
        buff = next(b for b in bonus["buffs"] if b["id"] == "temporada")
        assert buff["nome"] == "Temporada" and buff["bonus_pct"] == 70
        assert resources.read_bytes("drop_buff_icons/" + buff["icon_file"])

    def test_reputacao_entra_no_total(self):
        sem_rep = compute_effective_bonus({})
        com_rep = compute_effective_bonus({}, rep_levels={"bio": 3})
        assert com_rep["bonus_raw_pct"] >= sem_rep["bonus_raw_pct"]
        if com_rep["bonus_raw_pct"] > 0:
            rep_part = next(p for p in com_rep["parts"] if p["kind"] == "reputation")
            assert rep_part["level"] == 3


class TestPetGradesNovas:
    def test_pet_50_grade_a_da_200_como_no_jogo(self):
        # Valor mostrado no jogo: pet 50% com grade A = 200% de drop.
        assert compute_pet_effective_bonus(50, 4) == 200.0

    def test_grade_soma_pontos_ao_pet(self):
        # D/C/B/A/R/S/SS: +40/+80/+100/+150/+200/+250/+300 pontos de drop
        esperado = {1: 50, 2: 90, 3: 110, 4: 160, 5: 210, 6: 260, 7: 310}
        for grade, total in esperado.items():
            assert compute_pet_effective_bonus(10, grade) == total

    def test_pet_com_grade_entra_no_total(self):
        r = compute_effective_bonus({"pet_50": True}, pet_grades={"pet_50": 4})
        sem = compute_effective_bonus({})
        assert r["bonus_raw_pct"] == sem["bonus_raw_pct"] + 200


class TestAscensao:
    def test_nivel_15_sem_drop_final(self):
        r = compute_effective_bonus({}, rep_levels={"ascensao": 15})
        assert r["bonus_raw_pct"] == 60
        assert r["final_drop_pct"] == 0

    def test_niveis_16_a_20_so_dao_drop_final(self):
        for lv in range(16, 21):
            r = compute_effective_bonus({}, rep_levels={"ascensao": lv})
            assert r["bonus_raw_pct"] == 60
            assert r["final_drop_pct"] == lv - 15

    def test_drop_final_multiplica_depois_dos_bonus(self):
        # 1% * (1 + 60%) * (1 + 5%) = 1.68%
        assert compute_final_chance(1, 60, final_drop_pct=5) == 1.68

    def test_sem_drop_final_nao_muda_nada(self):
        assert compute_final_chance(10, 50, final_drop_pct=0) == 15.0


class TestNovosItens:
    def test_chiclete_comemorativo_soma_20(self):
        r = compute_effective_bonus({"chiclete_comemorativo": True, "chicle": True})
        assert r["bonus_raw_pct"] == 220  # cumula com o Chicle de Bola

    def test_sorte_do_heroi_da_drop_final(self):
        r = compute_effective_bonus({"sorte_heroi": True})
        assert r["bonus_raw_pct"] == 0
        assert r["final_drop_pct"] == 5

    def test_sorte_do_heroi_soma_com_ascensao(self):
        r = compute_effective_bonus({"sorte_heroi": True}, rep_levels={"ascensao": 20})
        assert r["final_drop_pct"] == 10

    def test_pocao_dimensional_so_na_singularidade(self):
        fora = compute_effective_bonus({"pocao_dimensional": True}, map_id="cheffenia")
        assert fora["bonus_raw_pct"] == 0
        assert fora["parts"][0]["kind"] == "map_restricted"
        dentro = compute_effective_bonus({"pocao_dimensional": True, "drop_pote": True}, map_id="singularidade")
        assert dentro["bonus_raw_pct"] == 60

    def test_singularidade_existe_no_catalogo_de_mapas(self):
        mapa = next(m for m in load_maps_catalog()["conteudos"] if m["id"] == "singularidade")
        nomes = {it["nome"] for s in mapa["secoes"] for it in s["itens"]}
        assert {"Omnidium", "Bolinho Saltitante", "Libra of Judgement"} <= nomes
