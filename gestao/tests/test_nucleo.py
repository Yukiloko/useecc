"""Testes das regras que decidem os números: custo médio, CMV, caixa e DRE."""

import os
from datetime import date, timedelta

import pytest

from luv import create_app, db, seed
from luv.fmt import brl, hoje, ler_dinheiro, ler_numero, qtd
from luv.services import estoque, financeiro, vendas


PG = os.environ.get("LUV_TEST_PG")  # ex.: postgresql://luv@localhost:5433/luvtest


@pytest.fixture(params=["sqlite", "postgres"])
def alvo(request, tmp_path):
    """Cada teste roda no SQLite e, se LUV_TEST_PG estiver definida, também no Postgres."""
    if request.param == "sqlite":
        return str(tmp_path / "t.db")
    if not PG:
        pytest.skip("defina LUV_TEST_PG para testar no Postgres")
    import psycopg
    with psycopg.connect(PG, autocommit=True) as c:
        c.execute("DROP SCHEMA public CASCADE")
        c.execute("CREATE SCHEMA public")
    return PG


@pytest.fixture
def conn(alvo):
    c = db.connect(alvo)
    db.init_schema(c)
    seed.base(c)
    yield c
    c.close()


def insumo(conn, nome, unidade="g", minimo=0):
    return conn.execute(
        "INSERT INTO insumos (nome, unidade, estoque_minimo) VALUES (?, ?, ?)", (nome, unidade, minimo)
    ).lastrowid


def produto(conn, nome):
    return conn.execute("SELECT * FROM produtos WHERE nome = ?", (nome,)).fetchone()


def canal(conn, nome):
    return conn.execute("SELECT * FROM canais WHERE nome LIKE ?", (nome + "%",)).fetchone()


HOJE = hoje()
D = lambda dias=0: (HOJE + timedelta(days=dias)).isoformat()


# ---------------------------------------------------------------- formatação

def test_formatos_brasileiros():
    assert brl(123456) == "R$ 1.234,56"
    assert brl(-500) == "−R$ 5,00"
    assert ler_dinheiro("1.234,56") == 123456
    assert ler_dinheiro("12") == 1200
    assert ler_dinheiro("12.5") == 1250
    assert ler_numero("1.500") == 1500
    assert ler_numero("0,5") == 0.5
    assert qtd(2500, "g") == "2,5 kg"
    with pytest.raises(ValueError):
        ler_numero("abc")


# ---------------------------------------------------------------- estoque

def test_custo_medio_ponderado(conn):
    choc = insumo(conn, "Chocolate")
    estoque.registrar_compra(conn, D(-2), [(choc, 1000, 5000)])   # R$ 50/kg
    estoque.registrar_compra(conn, D(-1), [(choc, 1000, 7000)])   # R$ 70/kg
    r = conn.execute("SELECT estoque, custo_medio FROM insumos WHERE id = ?", (choc,)).fetchone()
    assert r["estoque"] == 2000
    assert r["custo_medio"] == pytest.approx(6.0)  # R$ 60/kg


def test_compra_gera_saida_no_caixa_e_nao_entra_na_dre(conn):
    choc = insumo(conn, "Chocolate")
    estoque.registrar_compra(conn, D(), [(choc, 1000, 5000)], conta_id=1, pago=True)
    l = conn.execute("SELECT * FROM lancamentos WHERE origem = 'compra'").fetchone()
    assert l["tipo"] == "saida" and l["valor"] == 5000 and l["pagamento"] == D()
    d = financeiro.dre_mes(conn, HOJE.year, HOJE.month)
    assert d["linha"]["lucro_liquido"]["total"] == 0


def test_compra_a_prazo_fica_pendente(conn):
    choc = insumo(conn, "Chocolate")
    estoque.registrar_compra(conn, D(), [(choc, 1000, 5000)], pago=False, vencimento=D(10))
    l = conn.execute("SELECT * FROM lancamentos WHERE origem = 'compra'").fetchone()
    assert l["pagamento"] is None and l["vencimento"] == D(10)


def _brownie_com_ficha(conn, nome="Tradicional"):
    choc = insumo(conn, "Chocolate")
    emb = insumo(conn, "Embalagem", "un")
    estoque.registrar_compra(conn, D(-3), [(choc, 1000, 6000), (emb, 100, 5000)])
    p = produto(conn, nome)
    conn.execute("UPDATE produtos SET rendimento = 10 WHERE id = ?", (p["id"],))
    estoque.salvar_ficha(conn, p["id"], [(choc, 300), (emb, 10)])  # 300 g × 6 + 10 × 50 = 2300 por lote
    return p["id"], choc, emb


def test_producao_baixa_insumos_e_calcula_custo(conn):
    pid, choc, emb = _brownie_com_ficha(conn)
    estoque.registrar_producao(conn, D(-2), pid, 2)
    p = conn.execute("SELECT estoque, custo_medio FROM produtos WHERE id = ?", (pid,)).fetchone()
    assert p["estoque"] == 20
    assert p["custo_medio"] == pytest.approx(230)  # R$ 2,30 por brownie
    assert conn.execute("SELECT estoque FROM insumos WHERE id = ?", (choc,)).fetchone()[0] == 400


def test_producao_sem_insumo_suficiente(conn):
    pid, *_ = _brownie_com_ficha(conn)
    with pytest.raises(estoque.EstoqueInsuficiente):
        estoque.registrar_producao(conn, D(), pid, 5)
    # forçando, registra e deixa negativo
    estoque.registrar_producao(conn, D(), pid, 5, forcar=True)


def test_excluir_producao_devolve_insumos(conn):
    pid, choc, _ = _brownie_com_ficha(conn)
    prod_id = estoque.registrar_producao(conn, D(-2), pid, 1)
    estoque.excluir_producao(conn, prod_id)
    assert conn.execute("SELECT estoque FROM insumos WHERE id = ?", (choc,)).fetchone()[0] == 1000
    assert conn.execute("SELECT estoque FROM produtos WHERE id = ?", (pid,)).fetchone()[0] == 0


def test_perda_entra_no_cmv(conn):
    choc = insumo(conn, "Chocolate")
    estoque.registrar_compra(conn, D(), [(choc, 1000, 5000)])
    estoque.ajustar(conn, D(), "insumo", choc, "perda", 100)
    d = financeiro.dre_mes(conn, HOJE.year, HOJE.month)
    assert d["linha"]["custo"]["total"] == -500


def test_contagem_define_saldo(conn):
    choc = insumo(conn, "Chocolate")
    estoque.registrar_compra(conn, D(), [(choc, 1000, 5000)])
    estoque.ajustar(conn, D(), "insumo", choc, "contagem", 800)
    assert conn.execute("SELECT estoque FROM insumos WHERE id = ?", (choc,)).fetchone()[0] == 800


def test_lista_de_compras(conn):
    choc = insumo(conn, "Chocolate", minimo=500)
    estoque.registrar_compra(conn, D(), [(choc, 200, 1000)])
    lista = estoque.lista_de_compras(conn)
    assert lista[0]["id"] == choc and lista[0]["sugestao"] == 800


# ---------------------------------------------------------------- vendas

def test_venda_ifood_comissao_cmv_e_repasse(conn):
    pid, *_ = _brownie_com_ficha(conn)
    estoque.registrar_producao(conn, D(-2), pid, 1)
    ifood = canal(conn, "iFood")
    vid = vendas.registrar_venda(conn, D(), ifood["id"], [{"produto_id": pid, "quantidade": 2}])
    v = conn.execute("SELECT * FROM vendas WHERE id = ?", (vid,)).fetchone()
    assert v["bruto"] == 2000
    assert v["comissao"] == round(2000 * 0.262)  # 23% + 3,2%
    assert v["cmv"] == 460
    l = conn.execute("SELECT * FROM lancamentos WHERE origem = 'venda'").fetchone()
    assert l["valor"] == 2000 - v["comissao"]
    assert l["pagamento"] is None and l["vencimento"] == D(30)
    assert conn.execute("SELECT estoque FROM produtos WHERE id = ?", (pid,)).fetchone()[0] == 8


def test_venda_whatsapp_entra_no_caixa_na_hora(conn):
    pid, *_ = _brownie_com_ficha(conn)
    whats = canal(conn, "WhatsApp")
    vendas.registrar_venda(conn, D(), whats["id"], [{"produto_id": pid, "quantidade": 1}], desconto=100)
    l = conn.execute("SELECT * FROM lancamentos WHERE origem = 'venda'").fetchone()
    assert l["valor"] == 900 and l["pagamento"] == D()


def test_kit_baixa_sabores_e_embalagem(conn):
    pid, choc, emb = _brownie_com_ficha(conn)
    estoque.registrar_producao(conn, D(-2), pid, 1)
    caixa = insumo(conn, "Caixa dupla", "un")
    estoque.registrar_compra(conn, D(-2), [(caixa, 10, 2500)])
    dupla = produto(conn, "Dupla")
    estoque.salvar_ficha(conn, dupla["id"], [(caixa, 1)])
    whats = canal(conn, "WhatsApp")
    with pytest.raises(ValueError):
        vendas.registrar_venda(conn, D(), whats["id"], [{"produto_id": dupla["id"], "quantidade": 1, "sabores": [pid]}])
    vid = vendas.registrar_venda(conn, D(), whats["id"], [{"produto_id": dupla["id"], "quantidade": 1, "sabores": [pid, pid]}])
    v = conn.execute("SELECT * FROM vendas WHERE id = ?", (vid,)).fetchone()
    assert v["bruto"] == 2000 and v["unidades"] == 2
    assert v["cmv"] == 230 * 2 + 250
    assert conn.execute("SELECT estoque FROM produtos WHERE id = ?", (pid,)).fetchone()[0] == 8
    assert conn.execute("SELECT estoque FROM insumos WHERE id = ?", (caixa,)).fetchone()[0] == 9


def test_excluir_venda_estorna_tudo(conn):
    pid, *_ = _brownie_com_ficha(conn)
    estoque.registrar_producao(conn, D(-2), pid, 1)
    vid = vendas.registrar_venda(conn, D(), canal(conn, "WhatsApp")["id"], [{"produto_id": pid, "quantidade": 3}])
    vendas.excluir_venda(conn, vid)
    assert conn.execute("SELECT estoque FROM produtos WHERE id = ?", (pid,)).fetchone()[0] == 10
    assert conn.execute("SELECT COUNT(*) FROM lancamentos WHERE origem = 'venda'").fetchone()[0] == 0


# ---------------------------------------------------------------- DRE e caixa

def _cat(conn, nome):
    return conn.execute("SELECT id FROM categorias WHERE nome = ?", (nome,)).fetchone()[0]


def test_dre_completa(conn):
    pid, *_ = _brownie_com_ficha(conn)
    estoque.registrar_producao(conn, D(-2), pid, 1)
    vendas.registrar_venda(conn, D(), canal(conn, "iFood")["id"], [{"produto_id": pid, "quantidade": 10}])
    financeiro.salvar_lancamento(conn, {"descricao": "Anota AI", "valor": 12990, "categoria_id": _cat(conn, "Anota AI"),
                                        "competencia": D(), "vencimento": D()})
    financeiro.salvar_lancamento(conn, {"descricao": "DAS", "valor": 500, "categoria_id": _cat(conn, "Impostos (DAS MEI)"),
                                        "competencia": D(), "vencimento": D()})
    financeiro.salvar_lancamento(conn, {"descricao": "Batedeira", "valor": 45000, "categoria_id": _cat(conn, "Equipamentos"),
                                        "competencia": D(), "vencimento": D(), "pagamento": D()})
    d = financeiro.dre_mes(conn, HOJE.year, HOJE.month)
    L = {k: v["total"] for k, v in d["linha"].items()}
    comissao = round(10000 * 0.262)
    assert L["receita"] == 10000
    assert L["deducao"] == -500
    assert L["custo"] == -2300
    assert L["despesa_variavel"] == -comissao
    assert L["margem_contribuicao"] == 10000 - 500 - 2300 - comissao
    assert L["despesa_fixa"] == -12990
    assert L["lucro_liquido"] == L["margem_contribuicao"] - 12990  # investimento fica fora
    ind = d["acumulado"]
    assert ind["ponto_equilibrio"] == pytest.approx(12990 / (L["margem_contribuicao"] / 10000))


def test_saldo_e_fluxo_projetado(conn):
    conn.execute("UPDATE contas SET saldo_inicial = 10000 WHERE id = 1")
    cat = _cat(conn, "Energia elétrica")
    financeiro.salvar_lancamento(conn, {"descricao": "Luz", "valor": 3000, "categoria_id": cat, "conta_id": 1,
                                        "competencia": D(), "vencimento": D(5)})
    assert financeiro.saldo_em(conn, D()) == 10000
    dias = financeiro.fluxo_diario(conn, HOJE, HOJE + timedelta(days=10))
    assert dias[0]["saldo"] == 10000
    assert dias[-1]["projetado"] == 7000


def test_atrasado_entra_no_projetado_de_hoje(conn):
    cat = _cat(conn, "Energia elétrica")
    financeiro.salvar_lancamento(conn, {"descricao": "Luz", "valor": 3000, "categoria_id": cat,
                                        "competencia": D(-10), "vencimento": D(-5)})
    dias = financeiro.fluxo_diario(conn, HOJE, HOJE + timedelta(days=2))
    assert dias[0]["prev_saidas"] == 3000


def test_recorrencias_nao_duplicam(conn):
    conn.execute("INSERT INTO recorrencias (descricao, valor, categoria_id, dia) VALUES ('Anota', 12990, ?, 31)",
                 (_cat(conn, "Anota AI"),))
    assert financeiro.gerar_recorrencias(conn, 2026, 2) == 1
    assert financeiro.gerar_recorrencias(conn, 2026, 2) == 0
    venc = conn.execute("SELECT vencimento FROM lancamentos").fetchone()[0]
    assert venc == "2026-02-28"


# ---------------------------------------------------------------- telas

def test_todas_as_telas_abrem_com_dados_de_exemplo(alvo):
    app = create_app(database=alvo, demo=True, testing=True)
    c = app.test_client()
    for url in ["/", "/vendas/", "/vendas/nova", "/lancamentos", "/lancamentos/novo", "/recorrentes",
                "/fluxo", "/fluxo/anual", "/dre", "/dre?visao=ano", "/dre.csv", "/lancamentos.csv",
                "/estoque", "/estoque/movimentos", "/estoque/insumos/novo", "/estoque/insumos/1",
                "/compras", "/compras/nova?sugestao=1", "/producao", "/produtos", "/produtos/1", "/produtos/5",
                "/configuracoes/"]:
        assert c.get(url).status_code == 200, url


def test_fluxo_de_venda_pelo_formulario(alvo):
    app = create_app(database=alvo, testing=True)
    c = app.test_client()
    r = c.post("/vendas/nova", data={
        "data": D(), "canal_id": "2", "item_produto": ["1"], "item_qtd": ["3"], "item_preco": ["10,00"],
        "item_sabores": [""], "desconto": "", "comissao": "", "comissao_manual": "0", "recebido": "1",
    })
    assert r.status_code == 302
    with app.app_context():
        conn = db.get_db()
        v = conn.execute("SELECT * FROM vendas").fetchone()
        assert v["bruto"] == 3000 and v["comissao"] == 0
    r = c.post("/lancamentos/novo", data={
        "descricao": "Gás", "valor": "110,00", "categoria_id": "5", "competencia": D(), "vencimento": D(), "pago": "1",
    })
    assert r.status_code == 302


# ---------------------------------------------------------------- login

def test_login_protege_tudo(alvo):
    app = create_app(database=alvo, testing=True, senha="brownie123")
    c = app.test_client()
    r = c.get("/dre")
    assert r.status_code == 302 and "/entrar" in r.headers["Location"]
    assert c.post("/vendas/nova", data={}).status_code == 302
    assert c.post("/entrar", data={"senha": "errada"}).status_code == 200
    r = c.post("/entrar", data={"senha": "brownie123", "proximo": "/dre"})
    assert r.status_code == 302 and r.headers["Location"].endswith("/dre")
    assert c.get("/dre").status_code == 200
    c.post("/sair")
    assert c.get("/").status_code == 302


def test_login_nao_redireciona_para_fora(alvo):
    app = create_app(database=alvo, testing=True, senha="x")
    r = app.test_client().post("/entrar", data={"senha": "x", "proximo": "//site-malicioso.com"})
    assert r.headers["Location"] == "/"


def test_sem_senha_fica_aberto_localmente(alvo):
    app = create_app(database=alvo, testing=True, senha="")
    assert app.test_client().get("/").status_code == 200


# ---------------------------------------------------------------- pago do bolso

def test_despesa_paga_do_bolso_gera_aporte(conn):
    cat = _cat(conn, "Gás de cozinha")
    lid = financeiro.salvar_lancamento(conn, {"descricao": "Botijão", "valor": 11000, "categoria_id": cat, "conta_id": 1,
                                              "competencia": D(), "vencimento": D()})
    financeiro.sincronizar_bolso(conn, lid, True)
    aporte = conn.execute("SELECT * FROM lancamentos WHERE origem = 'bolso'").fetchone()
    assert aporte["tipo"] == "entrada" and aporte["valor"] == 11000 and aporte["pagamento"] == D()
    assert conn.execute("SELECT grupo FROM categorias WHERE id = ?", (aporte["categoria_id"],)).fetchone()[0] == "aporte"
    # a despesa fica paga, o saldo não muda e a DRE enxerga só a despesa
    assert conn.execute("SELECT pagamento FROM lancamentos WHERE id = ?", (lid,)).fetchone()[0] == D()
    assert financeiro.saldo_em(conn, D()) == 0
    assert financeiro.dre_mes(conn, HOJE.year, HOJE.month)["linha"]["lucro_liquido"]["total"] == -11000
    # salvar de novo não duplica; desligar remove
    financeiro.sincronizar_bolso(conn, lid, True)
    assert conn.execute("SELECT COUNT(*) FROM lancamentos WHERE origem = 'bolso'").fetchone()[0] == 1
    financeiro.sincronizar_bolso(conn, lid, False)
    assert conn.execute("SELECT COUNT(*) FROM lancamentos WHERE origem = 'bolso'").fetchone()[0] == 0


def test_compra_paga_do_bolso(conn):
    choc = insumo(conn, "Chocolate")
    cid = estoque.registrar_compra(conn, D(), [(choc, 1000, 6000)], conta_id=1, pago=False, bolso=True)
    l = conn.execute("SELECT tipo, valor, pagamento FROM lancamentos WHERE origem = 'compra' ORDER BY tipo").fetchall()
    assert [(r["tipo"], r["valor"], r["pagamento"]) for r in l] == [("entrada", 6000, D()), ("saida", 6000, D())]
    assert financeiro.saldo_em(conn, D()) == 0
    estoque.excluir_compra(conn, cid)
    assert conn.execute("SELECT COUNT(*) FROM lancamentos").fetchone()[0] == 0


def test_bolso_pelos_formularios(alvo):
    app = create_app(database=alvo, testing=True)
    c = app.test_client()
    r = c.post("/lancamentos/novo", data={"descricao": "Formas", "valor": "89,90", "categoria_id": "5",
                                          "conta_id": "1", "competencia": D(), "vencimento": D(), "bolso": "1"})
    assert r.status_code == 302
    with app.app_context():
        conn = db.get_db()
        pai = conn.execute("SELECT * FROM lancamentos WHERE origem = 'manual'").fetchone()
        filho = conn.execute("SELECT * FROM lancamentos WHERE origem = 'bolso'").fetchone()
        assert pai["pagamento"] == D() and filho["valor"] == 8990 and filho["origem_id"] == pai["id"]
        pid, fid = pai["id"], filho["id"]
    assert "pago do seu bolso" in c.get(f"/lancamentos?mes={D()[:7]}").data.decode()
    # o aporte leva à despesa; excluir a despesa leva o aporte junto
    assert c.get(f"/lancamentos/{fid}").headers["Location"].endswith(f"/lancamentos/{pid}")
    c.post(f"/lancamentos/{fid}/excluir")
    c.post(f"/lancamentos/{pid}/excluir")
    with app.app_context():
        assert db.get_db().execute("SELECT COUNT(*) FROM lancamentos").fetchone()[0] == 0


# ---------------------------------------------------------------- parcelas e acerto de saldo

def test_somar_meses_e_dividir():
    assert financeiro.somar_meses("2026-12-05", 1) == "2027-01-05"
    assert financeiro.somar_meses("2027-01-31", 1) == "2027-02-28"
    assert financeiro.dividir(200000, 8) == [25000] * 8
    assert financeiro.dividir(100, 3) == [34, 33, 33]


def test_forno_parcelado_em_8x(conn):
    cat = _cat(conn, "Equipamentos")
    ids = financeiro.salvar_parcelado(conn, {"descricao": "Forno Progás", "valor": 200000, "categoria_id": cat,
                                             "conta_id": 1, "competencia": "2026-11-03", "vencimento": "2026-12-05"}, 8)
    rows = conn.execute("SELECT * FROM lancamentos ORDER BY vencimento").fetchall()
    assert len(ids) == 8 and sum(r["valor"] for r in rows) == 200000
    assert [r["vencimento"] for r in rows][:2] == ["2026-12-05", "2027-01-05"] and rows[-1]["vencimento"] == "2027-07-05"
    assert rows[-1]["descricao"] == "Forno Progás · parcela 8/8"
    assert all(r["pagamento"] is None and r["competencia"] == "2026-11-03" for r in rows)
    with pytest.raises(ValueError):
        financeiro.salvar_parcelado(conn, {"descricao": "X", "valor": 1000, "categoria_id": cat,
                                           "competencia": D(), "vencimento": D()}, 1)


def test_parcelado_pelo_formulario(alvo):
    app = create_app(database=alvo, testing=True)
    c = app.test_client()
    with app.app_context():
        cat = _cat(db.get_db(), "Equipamentos")
    r = c.post("/lancamentos/novo", data={"descricao": "Forno", "valor": "2.000,00", "categoria_id": str(cat), "conta_id": "1",
                                          "competencia": "2026-11-03", "vencimento": "2026-12-05",
                                          "parcelar": "1", "parcelas": "8", "pago": "1", "bolso": "1"})
    assert r.status_code == 302
    with app.app_context():
        conn = db.get_db()
        assert conn.execute("SELECT COUNT(*), SUM(valor) FROM lancamentos WHERE pagamento IS NULL").fetchone()[:] in ([8, 200000], (8, 200000))
        assert conn.execute("SELECT COUNT(*) FROM lancamentos WHERE origem = 'bolso'").fetchone()[0] == 0


def test_acertar_saldo_pelo_banco(conn):
    cat = _cat(conn, "Equipamentos")
    financeiro.salvar_lancamento(conn, {"descricao": "Impressora", "valor": 8799, "categoria_id": cat, "conta_id": 1,
                                        "competencia": D(-5), "vencimento": D(-5), "pagamento": D(-5)})
    financeiro.salvar_lancamento(conn, {"descricao": "Parcela futura", "valor": 25000, "categoria_id": cat, "conta_id": 1,
                                        "competencia": D(), "vencimento": D(20)})
    novo = financeiro.acertar_saldo(conn, 1, 50000)
    assert novo == 58799
    assert financeiro.saldo_em(conn, D(), 1) == 50000


# ---------------------------------------------------------------- data de corte

def test_estoque_inicial_nao_entra_na_dre(conn):
    choc = insumo(conn, "Chocolate")
    estoque.ajustar(conn, D(), "insumo", choc, "inicial", 1500, custo=6.0)
    r = conn.execute("SELECT estoque, custo_medio FROM insumos WHERE id = ?", (choc,)).fetchone()
    assert r["estoque"] == 1500 and r["custo_medio"] == pytest.approx(6.0)
    d = financeiro.dre_mes(conn, HOJE.year, HOJE.month)
    assert d["linha"]["custo"]["total"] == 0 and d["linha"]["lucro_liquido"]["total"] == 0


def test_brownie_pronto_no_estoque_inicial_usa_custo_da_ficha(conn):
    pid, *_ = _brownie_com_ficha(conn)          # ficha dá R$ 2,30 por brownie
    estoque.ajustar(conn, D(), "produto", pid, "inicial", 12)
    p = conn.execute("SELECT estoque, custo_medio FROM produtos WHERE id = ?", (pid,)).fetchone()
    assert p["estoque"] == 12 and p["custo_medio"] == pytest.approx(230)
    assert financeiro.dre_mes(conn, HOJE.year, HOJE.month)["linha"]["custo"]["total"] == 0


def test_venda_antiga_nao_baixa_estoque(conn):
    pid, *_ = _brownie_com_ficha(conn)
    estoque.ajustar(conn, D(), "produto", pid, "inicial", 5)
    ifood = canal(conn, "iFood")
    vid = vendas.registrar_venda(conn, D(-3), ifood["id"], [{"produto_id": pid, "quantidade": 2}], baixar_estoque=False)
    v = conn.execute("SELECT * FROM vendas WHERE id = ?", (vid,)).fetchone()
    assert v["cmv"] == 460 and v["bruto"] == 2000 and "anterior" in v["observacao"]
    assert conn.execute("SELECT estoque FROM produtos WHERE id = ?", (pid,)).fetchone()[0] == 5
    # o repasse do iFood fica a receber normalmente
    l = conn.execute("SELECT * FROM lancamentos WHERE origem = 'venda'").fetchone()
    assert l["pagamento"] is None and l["vencimento"] == D(27)
    vendas.excluir_venda(conn, vid)
    assert conn.execute("SELECT estoque FROM produtos WHERE id = ?", (pid,)).fetchone()[0] == 5


def test_estoque_inicial_antigo_sai_da_dre(alvo):
    # versões anteriores gravavam o estoque inicial como ajuste, que aparecia como ganho na DRE
    c = db.connect(alvo)
    db.init_schema(c)
    seed.base(c)
    choc = insumo(c, "Chocolate")
    estoque.movimentar(c, D(), "insumo", choc, "ajuste_entrada", 1000, 6.0, "ajuste", None, "Estoque inicial")
    c.commit()
    c.close()
    app = create_app(database=alvo, testing=True)
    with app.app_context():
        conn = db.get_db()
        assert conn.execute("SELECT tipo FROM movimentos").fetchone()[0] == "inicial"
        assert financeiro.dre_mes(conn, HOJE.year, HOJE.month)["linha"]["custo"]["total"] == 0


def test_recorrencia_que_vence_no_mes_seguinte(conn):
    conn.execute("INSERT INTO recorrencias (descricao, valor, categoria_id, dia, mes_seguinte) VALUES ('DAS', 8200, ?, 10, 1)",
                 (_cat(conn, "Impostos (DAS MEI)"),))
    assert financeiro.gerar_recorrencias(conn, 2026, 11) == 1
    assert financeiro.gerar_recorrencias(conn, 2026, 11) == 0
    financeiro.gerar_recorrencias(conn, 2026, 12)
    rows = conn.execute("SELECT competencia, vencimento FROM lancamentos ORDER BY competencia").fetchall()
    assert [tuple(r) for r in rows] == [("2026-11-10", "2026-12-10"), ("2026-12-10", "2027-01-10")]
    d = financeiro.dre_mes(conn, 2026, 11)
    assert d["linha"]["deducao"]["total"] == -8200


def test_banco_antigo_ganha_coluna_nova(tmp_path):
    import sqlite3
    caminho = tmp_path / "antigo.db"
    c = sqlite3.connect(caminho)
    c.execute("CREATE TABLE recorrencias (id INTEGER PRIMARY KEY, descricao TEXT NOT NULL, valor INTEGER NOT NULL, "
              "categoria_id INTEGER NOT NULL, conta_id INTEGER, dia INTEGER NOT NULL DEFAULT 5, ativa INTEGER NOT NULL DEFAULT 1)")
    c.execute("INSERT INTO recorrencias (descricao, valor, categoria_id) VALUES ('DAS', 8200, 1)")
    c.commit(); c.close()
    app = create_app(database=caminho, testing=True)
    with app.app_context():
        assert db.get_db().execute("SELECT mes_seguinte FROM recorrencias").fetchone()[0] == 0
    r = app.test_client().post("/recorrentes", data={"id": "1", "descricao": "DAS", "valor": "82,00", "categoria_id": "1",
                                                      "dia": "10", "ativa": "1", "mes_seguinte": "1"})
    assert r.status_code == 302
    with app.app_context():
        assert db.get_db().execute("SELECT mes_seguinte FROM recorrencias").fetchone()[0] == 1


# ---------------------------------------------------------------- receber com desconto ou em parte

def _venda_a_receber(conn, preco_total_qtd=3):
    pid, *_ = _brownie_com_ficha(conn)
    estoque.registrar_producao(conn, D(-2), pid, 1)
    whats = canal(conn, "WhatsApp")
    vid = vendas.registrar_venda(conn, D(-1), whats["id"], [{"produto_id": pid, "quantidade": preco_total_qtd}],
                                 cliente="Ana", recebido=False)
    lid = conn.execute("SELECT id FROM lancamentos WHERE origem = 'venda' AND origem_id = ?", (vid,)).fetchone()[0]
    return vid, lid


def test_receber_com_desconto_vai_para_a_dre(conn):
    vid, lid = _venda_a_receber(conn)                 # 3 × R$ 10
    financeiro.baixar(conn, lid, D(), 2700, "desconto")
    v = conn.execute("SELECT desconto FROM vendas WHERE id = ?", (vid,)).fetchone()
    l = conn.execute("SELECT valor, pagamento FROM lancamentos WHERE id = ?", (lid,)).fetchone()
    assert v["desconto"] == 300 and l["valor"] == 2700 and l["pagamento"] == D()
    d = financeiro.dre_mes(conn, HOJE.year, HOJE.month) if D(-1)[:7] == D()[:7] else None
    if d:
        assert d["linha"]["deducao"]["total"] == -300 and d["linha"]["receita"]["total"] == 3000
    with pytest.raises(ValueError):
        financeiro.baixar(conn, lid, D(), 2700)         # já baixado


def test_receber_em_parte_deixa_o_resto_pendente(alvo):
    app = create_app(database=alvo, testing=True)
    with app.app_context():
        conn = db.get_db()
        vid, lid = _venda_a_receber(conn)
        conn.commit()
    c = app.test_client()
    r = c.post(f"/lancamentos/{lid}/baixar", data={"valor": "10,00", "data": D(), "modo": "parcial"})
    assert r.status_code == 302
    with app.app_context():
        conn = db.get_db()
        rows = conn.execute("SELECT valor, pagamento FROM lancamentos WHERE origem = 'venda' ORDER BY id").fetchall()
        assert [(x["valor"], x["pagamento"]) for x in rows] == [(1000, D()), (2000, None)]
        assert conn.execute("SELECT desconto FROM vendas").fetchone()[0] == 0
    # a lista de vendas continua com uma linha por venda e mostra o que falta
    html = c.get(f"/vendas/?mes={D(-1)[:7]}").data.decode()
    assert html.count("Ana") == 1 and "falta R$ 20,00" in html
    # valor maior que o da venda é recusado
    resto = rows[1]
    with app.app_context():
        lid2 = db.get_db().execute("SELECT id FROM lancamentos WHERE pagamento IS NULL").fetchone()[0]
    c.post(f"/lancamentos/{lid2}/baixar", data={"valor": "50,00", "data": D()})
    with app.app_context():
        assert db.get_db().execute("SELECT pagamento FROM lancamentos WHERE id = ?", (lid2,)).fetchone()[0] is None


def test_desconto_do_fornecedor_baixa_o_custo_medio(conn):
    choc = insumo(conn, "Chocolate")
    cid = estoque.registrar_compra(conn, D(), [(choc, 1000, 6000)], conta_id=1, pago=False, vencimento=D(5))
    lid = conn.execute("SELECT id FROM lancamentos WHERE origem = 'compra'").fetchone()[0]
    financeiro.baixar(conn, lid, D(), 5400, "desconto")
    assert conn.execute("SELECT custo_medio FROM insumos WHERE id = ?", (choc,)).fetchone()[0] == pytest.approx(5.4)
    assert conn.execute("SELECT total FROM compras WHERE id = ?", (cid,)).fetchone()[0] == 5400


def test_conta_manual_paga_com_juros(conn):
    lid = financeiro.salvar_lancamento(conn, {"descricao": "Luz", "valor": 12000, "categoria_id": _cat(conn, "Energia elétrica"),
                                              "competencia": D(), "vencimento": D(-2)})
    financeiro.baixar(conn, lid, D(), 12500)
    assert conn.execute("SELECT valor, pagamento FROM lancamentos WHERE id = ?", (lid,)).fetchone()[:] in ([12500, D()], (12500, D()))


# ---------------------------------------------------------------- produtos montados com brownies fixos (torta)

def _torta(conn):
    """Fornada Tradicional rende 25 (custo R$ 2,30 cada); torta = 16 Tradicional + 100 g de cobertura."""
    pid, choc, emb = _brownie_com_ficha(conn)
    conn.execute("UPDATE produtos SET rendimento = 25 WHERE id = ?", (pid,))
    estoque.salvar_ficha(conn, pid, [(choc, 625), (emb, 25)])          # 625 g × 6 + 25 × 50 = 5000 → R$ 2,00 cada
    cob = insumo(conn, "Cobertura de brigadeiro")
    estoque.registrar_compra(conn, D(-3), [(cob, 1000, 4000)])          # R$ 40/kg
    tid = conn.execute("INSERT INTO produtos (nome, preco, montado) VALUES ('Torta de Natal', 9900, 1)").lastrowid
    estoque.salvar_componentes(conn, tid, [(pid, 16)])
    estoque.salvar_ficha(conn, tid, [(cob, 100)])
    estoque.registrar_compra(conn, D(-3), [(choc, 1000, 6000)])
    estoque.registrar_producao(conn, D(-2), pid, 1)                     # +25 Tradicional
    return pid, tid, cob


def test_torta_baixa_16_brownies_e_a_cobertura(conn):
    pid, tid, cob = _torta(conn)
    assert estoque.custo_teorico(conn, tid) == pytest.approx(16 * 200 + 100 * 4.0)
    vid = vendas.registrar_venda(conn, D(), canal(conn, "WhatsApp")["id"], [{"produto_id": tid, "quantidade": 1}])
    v = conn.execute("SELECT * FROM vendas WHERE id = ?", (vid,)).fetchone()
    assert v["bruto"] == 9900 and v["cmv"] == 16 * 200 + 400 and v["unidades"] == 16
    assert conn.execute("SELECT estoque FROM produtos WHERE id = ?", (pid,)).fetchone()[0] == 9   # sobram 9 unitários
    assert conn.execute("SELECT estoque FROM insumos WHERE id = ?", (cob,)).fetchone()[0] == 900
    with pytest.raises(ValueError):
        estoque.registrar_producao(conn, D(), tid, 1)                   # torta não é produzida em lote
    vendas.excluir_venda(conn, vid)
    assert conn.execute("SELECT estoque FROM produtos WHERE id = ?", (pid,)).fetchone()[0] == 25


def test_componente_precisa_ser_brownie_de_lote(conn):
    pid, tid, _ = _torta(conn)
    dupla = produto(conn, "Dupla")
    with pytest.raises(ValueError):
        estoque.salvar_componentes(conn, tid, [(dupla["id"], 1)])


def test_torta_pelo_formulario(alvo):
    app = create_app(database=alvo, testing=True)
    c = app.test_client()
    with app.app_context():
        conn = db.get_db()
        trad = produto(conn, "Tradicional")["id"]
        assert produto(conn, "Dupla")["montado"] == 1 and produto(conn, "Tradicional")["montado"] == 0
    r = c.post("/produtos/novo", data={"nome": "Torta de Natal", "preco": "99,00", "eh_kit": "1", "sabores_por_kit": "0",
                                       "comp_produto": [str(trad)], "comp_qtd": ["16"]})
    assert r.status_code == 302
    with app.app_context():
        t = produto(db.get_db(), "Torta de Natal")
        assert t["montado"] == 1 and t["sabores_por_kit"] == 0
        assert estoque.componentes(db.get_db(), t["id"]) == [{"id": trad, "nome": "Tradicional", "quantidade": 16}]
    html = c.get("/produtos").data.decode()
    assert "16 Tradicional" in html
    assert "Torta de Natal" not in c.get("/producao").data.decode()
    assert c.get(f"/produtos/{t['id']}").status_code == 200
