"""Receitas (aba Prescrições): rotas /prontuario/receitas*, /me/medico e a conferência de cada item
(app/prescricao.conferir). Banco em memória (tests/fake_receitas.py); nada toca banco de verdade nem a OpenAI."""
import pytest
from fastapi.testclient import TestClient

from app import auth, db, medicamentos, prescricao as pr, server
from tests.fake_receitas import FakeReceitas

UID, OUTRO = "u-1", "u-2"
PACIENTES = {7: {"id": 7, "key": "maria silva", "name": "Maria Silva", "birth_date": "1968-03-14", "sex": "F",
                 "allergies": "Penicilina", "problems": "", "medications": ""},
             8: {"id": 8, "key": "joao", "name": "João", "birth_date": "", "sex": "M", "allergies": "", "problems": "", "medications": ""}}
NOTAS = {70: 7, 80: 8}                                  # evolução → paciente
MEDICO = {"name": "Dra. Ana Souza", "crm": "123456", "crm_uf": "SP"}
LOS = {"nome": "Losartana", "dose": "50 mg", "posologia": "1 comprimido de 12/12 h", "quantidade": "60 comprimidos"}


@pytest.fixture
def cli(monkeypatch):
    fake = FakeReceitas({UID: dict(MEDICO)})
    fake.install(monkeypatch.setattr)
    quem = {"u": UID}
    monkeypatch.setattr(auth, "current_user", lambda request: {"id": quem["u"], "email": "medica@exemplo.com", "sv": 0})
    donos = {7: UID, 8: UID}
    monkeypatch.setattr(db, "get_patient", lambda uid, pid: dict(PACIENTES[pid]) if donos.get(pid) == uid else None)
    monkeypatch.setattr(db, "get_note", lambda uid, nid: {"id": nid, "patient_id": NOTAS[nid]} if nid in NOTAS and uid == UID else None)
    monkeypatch.setattr(db, "list_notes", lambda uid, pid, key: [])
    acessos = []
    monkeypatch.setattr(db, "log_access", lambda uid, action, pid=None, nid=None, dedupe_minutes=0: acessos.append((action, pid, nid)))
    c = TestClient(server.app)
    c.fake, c.quem, c.acessos = fake, quem, acessos
    return c


def nova(cli, **kw):
    r = cli.post("/prontuario/receitas", json=dict({"patient_id": 7, "note_id": 70, "itens": [LOS]}, **kw))
    assert r.status_code == 200, r.text
    return r.json()["receita"]


def test_rascunho_cria_lista_muda_e_apaga(cli):
    rx = nova(cli)
    assert rx["status"] == "rascunho" and rx["note_id"] == 70 and rx["itens"][0]["nome"] == "Losartana"
    assert rx["itens"][0]["origem"] == "manual" and rx["itens"][0]["via"] == ""          # limpo pelo servidor
    r = cli.patch(f"/prontuario/receitas/{rx['id']}", json={"patient_id": 7, "itens": [LOS, {"nome": "  "}, {"nome": "Metformina", "via": "x"}]})
    assert [i["nome"] for i in r.json()["receita"]["itens"]] == ["Losartana", "Metformina"]
    assert [x["id"] for x in cli.get("/prontuario/receitas?patient_id=7").json()["receitas"]] == [rx["id"]]
    assert cli.delete(f"/prontuario/receitas/{rx['id']}").status_code == 200
    assert cli.get("/prontuario/receitas?patient_id=7").json()["receitas"] == []


def test_renovacao_sem_consulta_e_evolucao_de_outro_paciente(cli):
    assert nova(cli, note_id=None)["note_id"] is None
    assert cli.post("/prontuario/receitas", json={"patient_id": 7, "note_id": 80}).status_code == 400   # evolução do João
    assert cli.post("/prontuario/receitas", json={"patient_id": 9}).status_code == 400


def test_receita_de_outro_medico_nao_aparece(cli):
    rx = nova(cli)
    cli.quem["u"] = OUTRO
    assert cli.patch(f"/prontuario/receitas/{rx['id']}", json={"itens": [LOS]}).status_code == 404
    assert cli.delete(f"/prontuario/receitas/{rx['id']}").status_code == 404
    assert cli.post(f"/prontuario/receitas/{rx['id']}/emitir", json={}).status_code == 404
    assert cli.get("/prontuario/receitas?patient_id=7").status_code == 400
    assert cli.patch("/prontuario/receitas/nao-e-uuid", json={}).status_code == 404


def test_emitir_separa_por_tipo_e_trava(cli):
    rx = nova(cli)
    itens = [LOS, {"nome": "Sertralina", "dose": "50 mg"}, {"nome": "Azitromicina", "dose": "500 mg"}]
    r = cli.post(f"/prontuario/receitas/{rx['id']}/emitir", json={"patient_id": 7, "itens": itens})
    assert r.status_code == 200, r.text
    out = r.json()["receitas"]
    assert [(x["tipo"], [i["nome"] for i in x["itens"]]) for x in out] == [
        ("simples", ["Losartana"]), ("especial", ["Sertralina"]), ("antimicrobiano", ["Azitromicina"])]
    assert all(x["status"] == "emitida" and x["note_id"] == 70 and x["emitida_em"] for x in out) and out[0]["id"] == rx["id"]
    assert cli.acessos == [("receita_emitida", 7, 70)]
    # emitida não muda nem sai
    assert cli.patch(f"/prontuario/receitas/{rx['id']}", json={"patient_id": 7, "itens": [LOS]}).status_code == 409
    assert cli.delete(f"/prontuario/receitas/{rx['id']}").status_code == 409
    assert cli.post(f"/prontuario/receitas/{rx['id']}/emitir", json={"patient_id": 7}).status_code == 409


def test_controlada_escolhida_pelo_medico_e_so_a_aba_aberta_sai(cli):
    """Simples | Controlada (18/12): o que o médico pôs na Controlada sai na de controle especial, mesmo fora da Portaria
    344; o controlado reconhecido sem a marca também (a lei); o talão continua recusado. O resto (a outra aba) não sai:
    fica num rascunho novo da mesma consulta, com as mesmas orientações."""
    rx = nova(cli)
    dip = {"nome": "Dipirona", "dose": "500 mg", "posologia": "1 comprimido se dor", "quantidade": "10 comprimidos"}
    out = cli.post(f"/prontuario/receitas/{rx['id']}/emitir", json={
        "patient_id": 7, "itens": [dict(LOS, controlada=True), {"nome": "Sertralina", "dose": "50 mg"}], "resto": [dip],
        "orientacoes": "Beber água."}).json()["receitas"]
    assert [(x["tipo"], [i["nome"] for i in x["itens"]]) for x in out] == [("especial", ["Losartana", "Sertralina"])]
    assert out[0]["itens"][0]["controlada"] is True and "controlada" not in out[0]["itens"][1]
    fica = [x for x in cli.get("/prontuario/receitas?patient_id=7").json()["receitas"] if x["status"] == "rascunho"]
    assert [(x["note_id"], x["orientacoes"], [i["nome"] for i in x["itens"]]) for x in fica] == [(70, "Beber água.", ["Dipirona"])]
    # talão marcado como controlada continua fora; o resto grande demais é recusado, não cortado
    r = cli.post(f"/prontuario/receitas/{nova(cli)['id']}/emitir", json={"patient_id": 7, "itens": [{"nome": "Clonazepam", "dose": "2 mg", "controlada": True}]})
    assert r.status_code == 409 and r.json()["talao"]
    r = cli.post(f"/prontuario/receitas/{nova(cli)['id']}/emitir", json={"patient_id": 7, "resto": [dict(LOS, posologia="x" * 501)]})
    assert r.status_code == 400
    r = cli.post(f"/prontuario/receitas/{nova(cli)['id']}/emitir", json={"patient_id": 7, "resto": [dip]})   # sem os itens
    assert r.status_code == 400
    # avulsa sem evolução: o rascunho do resto volta na resposta (a página o liga à evolução quando ela for salva)
    j = cli.post(f"/prontuario/receitas/{nova(cli, note_id=None)['id']}/emitir", json={"patient_id": 7, "itens": [LOS], "resto": [dip]}).json()
    assert [x["status"] for x in j["receitas"]] == ["emitida"]
    assert j["rascunho"]["status"] == "rascunho" and j["rascunho"]["note_id"] is None and [i["nome"] for i in j["rascunho"]["itens"]] == ["Dipirona"]


def test_conferir_diz_o_tipo_com_a_escolha_do_medico(cli):
    av = cli.post("/prontuario/receitas/conferir", json={"patient_id": 7, "itens": [
        dict(LOS, controlada=True), {"nome": "Sertralina"}, {"nome": "Azitromicina", "controlada": False}]}).json()["avisos"]
    assert [(a["tipo"], a["controle"]) for a in av] == [("especial", False), ("especial", True), ("antimicrobiano", False)]


def test_receita_avulsa_feita_antes_da_evolucao_sai_ligada_a_ela(cli):
    """Prontuário avulso: o rascunho feito antes de a evolução existir (sem consulta) sai na evolução já escrita, com as
    receitas separadas. A consulta que a receita já tem fica; evolução de outro paciente não serve."""
    rx = nova(cli, note_id=None)
    assert cli.post(f"/prontuario/receitas/{rx['id']}/emitir", json={"patient_id": 7, "note_id": 80}).status_code == 400   # do João
    itens = [LOS, {"nome": "Azitromicina", "dose": "500 mg"}]
    out = cli.post(f"/prontuario/receitas/{rx['id']}/emitir", json={"patient_id": 7, "itens": itens, "note_id": 70}).json()["receitas"]
    assert [x["note_id"] for x in out] == [70, 70] and cli.acessos == [("receita_emitida", 7, 70)]
    ev = nova(cli, note_id=None, event_id="ev1")
    assert cli.post(f"/prontuario/receitas/{ev['id']}/emitir", json={"patient_id": 7, "note_id": 70}).json()["receitas"][0]["note_id"] is None
    ja = nova(cli)
    assert cli.post(f"/prontuario/receitas/{ja['id']}/emitir", json={"patient_id": 7, "note_id": 80}).json()["receitas"][0]["note_id"] == 70


def test_salvar_a_evolucao_avulsa_liga_a_receita_feita_antes(cli, monkeypatch):
    """A evolução avulsa salva depois da receita (rascunho ou já emitida): o servidor liga as que a página manda e ainda
    estão sem consulta, deste paciente; devolve quais ligou."""
    monkeypatch.setattr(db, "upsert_note", lambda *a, **k: 70)
    monkeypatch.setattr(db, "touch_patient", lambda *a, **k: None)
    rasc, emit, ja, ev = nova(cli, note_id=None), nova(cli, note_id=None), nova(cli), nova(cli, note_id=None, event_id="ev1")
    assert cli.post(f"/prontuario/receitas/{emit['id']}/emitir", json={"patient_id": 7}).json()["receitas"][0]["note_id"] is None
    joao = cli.post("/prontuario/receitas", json={"patient_id": 8, "itens": [LOS]}).json()["receita"]
    corpo = {"patient_id": 7, "content": "S: renovação", "data": {"mode": "free"}}
    r = cli.post("/prontuario/notes", json=dict(corpo, receita_ids=[rasc["id"], emit["id"], ja["id"], ev["id"], joao["id"], "nao-e-uuid"]))
    assert r.json() == {"ok": True, "id": 70, "receitas": [rasc["id"], emit["id"]]}
    assert {x["id"]: x["note_id"] for x in cli.get("/prontuario/receitas?patient_id=7").json()["receitas"]} == {
        rasc["id"]: 70, emit["id"]: 70, ja["id"]: 70, ev["id"]: None}
    assert cli.get("/prontuario/receitas?patient_id=8").json()["receitas"][0]["note_id"] is None          # a do João fica
    assert cli.post("/prontuario/notes", json=corpo).json() == {"ok": True, "id": 70}                     # nada a ligar


def test_emitir_exige_dados_do_medico(cli):
    cli.fake.medicos[UID] = {"name": "Dra. Ana Souza"}
    r = cli.post(f"/prontuario/receitas/{nova(cli)['id']}/emitir", json={"patient_id": 7})
    assert r.status_code == 409 and r.json()["faltam"] == ["CRM", "UF do CRM"]


def test_emitir_recusa_o_que_pede_talao_e_receita_vazia(cli):
    r = cli.post(f"/prontuario/receitas/{nova(cli)['id']}/emitir", json={"patient_id": 7, "itens": [LOS, {"nome": "Clonazepam", "dose": "2 mg"}]})
    assert r.status_code == 409 and r.json()["talao"] == ["Clonazepam: Notificação de Receita B (azul)"]
    assert cli.post(f"/prontuario/receitas/{nova(cli, itens=[])['id']}/emitir", json={"patient_id": 7}).status_code == 400


def test_receita_de_outro_paciente_nao_muda_nem_sai(cli):
    """A página manda o paciente que está na tela: o rascunho da Maria não recebe o que era do João (nem sem paciente)."""
    rx = nova(cli)
    joao = {"nome": "Amoxicilina", "dose": "500 mg"}
    for corpo in ({"patient_id": 8, "itens": [joao]}, {"itens": [joao]}):
        r = cli.patch(f"/prontuario/receitas/{rx['id']}", json=corpo)
        assert r.status_code == 409 and r.json()["error"] == "receita de outro paciente"
        assert cli.post(f"/prontuario/receitas/{rx['id']}/emitir", json=corpo).status_code == 409
    (r,) = cli.get("/prontuario/receitas?patient_id=7").json()["receitas"]
    assert r["status"] == "rascunho" and [i["nome"] for i in r["itens"]] == ["Losartana"] and cli.acessos == []
    assert cli.patch(f"/prontuario/receitas/{rx['id']}", json={"patient_id": "7", "itens": [LOS]}).status_code == 200


def test_nada_do_que_sai_no_papel_e_cortado(cli):
    """Posologia, quantidade ou remédios além do limite: 400 com o motivo (a tela mostra), nunca cortado sem aviso."""
    desmame = ("Tomar 4 comprimidos por dia por 5 dias, depois 3 comprimidos por dia por 5 dias, depois 2 comprimidos por dia "
               "por 5 dias, depois 1 comprimido por dia por 5 dias e suspender.")
    pred = {"nome": "Prednisona", "dose": "20 mg", "posologia": desmame, "quantidade": "50 comprimidos"}
    assert len(desmame) > 160
    rx = nova(cli, itens=[pred])
    assert rx["itens"][0]["posologia"] == desmame                                   # inteira (antes parava em 160)
    longa = dict(pred, posologia="x" * 501)
    r = cli.patch(f"/prontuario/receitas/{rx['id']}", json={"patient_id": 7, "itens": [longa]})
    assert r.status_code == 400 and r.json()["error"] == "a posologia de Prednisona 20 mg passou do limite de 500 caracteres"
    assert cli.get("/prontuario/receitas?patient_id=7").json()["receitas"][0]["itens"][0]["posologia"] == desmame
    assert cli.post("/prontuario/receitas", json={"patient_id": 7, "itens": [longa]}).status_code == 400
    emitir = f"/prontuario/receitas/{rx['id']}/emitir"
    r = cli.post(emitir, json={"patient_id": 7, "itens": [dict(pred, quantidade="q" * 61)]})
    assert r.status_code == 400 and r.json()["error"].startswith("a quantidade de Prednisona 20 mg passou do limite")
    muitos = [{"nome": f"Remédio {i}"} for i in range(21)]
    r = cli.post(emitir, json={"patient_id": 7, "itens": muitos})
    assert r.status_code == 400 and "limite de 20 remédios" in r.json()["error"]
    assert cli.patch(f"/prontuario/receitas/{rx['id']}", json={"patient_id": 7, "itens": muitos[:20] + [{"nome": " "}]}).status_code == 200
    assert cli.acessos == []                                                        # nada foi emitido
    out = cli.post(emitir, json={"patient_id": 7, "itens": [dict(pred, posologia="x" * 500)]}).json()["receitas"]
    assert out[0]["itens"][0]["posologia"] == "x" * 500


def test_a_pagina_manda_o_paciente_que_o_servidor_exige():
    """PATCH e emitir sem o patient_id da receita dão 409: a página manda o paciente da hora em que mexeu."""
    import os
    import re
    html = open(os.path.join(os.path.dirname(server.__file__), "..", "web", "opendoctor-agenda.html"), encoding="utf-8").read()
    corpos = re.findall(r"api\('(?:PATCH|POST)', '/prontuario/receitas/' \+ [\w.]+\.id(?: \+ '/emitir')?, \{([^}]*)\}", html)
    assert len(corpos) == 2 and all(c.strip().startswith("patient_id:") for c in corpos), corpos


def busca(cli, q=None):
    """POST /prontuario/receitas/busca (o termo vai no corpo: pode ser o nome do paciente)."""
    r = cli.post("/prontuario/receitas/busca", json={} if q is None else {"q": q})
    assert r.status_code == 200, r.text
    return r.json()["receitas"]


def ids(cli, q=None):
    return [x["id"] for x in busca(cli, q)]


def test_busca_acha_pelo_remedio_e_pelo_paciente(cli, capsys):
    """Busca da aba Receitas: o termo no nome de um remédio ou do paciente, sem acento nem maiúscula, da mais nova para
    a mais velha. O termo (que pode ser o nome do paciente) não vai para o log."""
    maria = nova(cli, itens=[LOS, {"nome": "Ácido fólico", "dose": "5 mg"}])
    joao = cli.post("/prontuario/receitas", json={"patient_id": 8, "itens": [{"nome": "Metformina", "dose": "850 mg"}]}).json()["receita"]
    assert ids(cli, "  LOSARTANA ") == [maria["id"]] and ids(cli, "acido FOL") == [maria["id"]]      # pelo remédio
    assert ids(cli, "metformína") == [joao["id"]]
    assert ids(cli, "MARIA sil") == [maria["id"]] and ids(cli, "joão") == ids(cli, "JOAO") == [joao["id"]]   # pelo paciente
    assert ids(cli, "a") == [joao["id"], maria["id"]]                                                # a mais nova primeiro
    assert ids(cli, "silva maria") == [] and ids(cli, "dipirona") == []
    out = capsys.readouterr()
    assert "joao" not in (out.out + out.err).lower() and "maria" not in (out.out + out.err).lower()


def test_busca_nao_mostra_receita_de_outro_medico(cli):
    rx = nova(cli)
    cli.fake._nova(OUTRO, 7, [LOS], status="emitida", emitida_em="2030-01-01T00:00:00+00:00")   # do outro, mais nova
    assert ids(cli, "losartana") == ids(cli, "") == [rx["id"]]
    cli.quem["u"] = OUTRO
    assert busca(cli, "losartana") == [] and busca(cli, "maria") == [] and busca(cli, "") == []


def test_busca_deixa_de_fora_o_rascunho_vazio(cli):
    """O rascunho sem remédio não entra; rascunho com remédio, emitida e cancelada entram."""
    nova(cli, itens=[])
    rasc, emit, canc = nova(cli), nova(cli), nova(cli)
    for x in (emit, canc):
        assert cli.post(f"/prontuario/receitas/{x['id']}/emitir", json={"patient_id": 7}).status_code == 200
    assert cli.post(f"/prontuario/receitas/{canc['id']}/cancelar", json={"motivo": "erro"}).status_code == 200
    r = busca(cli, "")
    assert [(x["id"], x["status"]) for x in r] == [(canc["id"], "cancelada"), (emit["id"], "emitida"), (rasc["id"], "rascunho")]
    assert ids(cli, "maria") == ids(cli, "")


def test_busca_sem_termo_traz_as_recentes(cli):
    """Sem termo (ou só espaço): as 20 mais recentes; com termo, até 30. A data da emitida é a da emissão."""
    for i in range(35):
        cli.fake._nova(UID, 7, [LOS], status="emitida", emitida_em=f"2026-01-01T00:00:{i:02d}+00:00")
    rasc = nova(cli)                                                                  # criada agora: a mais nova
    datas = [x["data"] for x in busca(cli)]
    assert len(datas) == 20 and datas[0] == rasc["created_at"]
    assert datas[1:] == [f"2026-01-01T00:00:{i:02d}+00:00" for i in range(34, 15, -1)]
    assert ids(cli, "") == ids(cli, "   ") == ids(cli) and len(busca(cli, "losartana")) == 30


def test_duracao_do_tratamento():
    # tela Prescrições: uso contínuo pela marca do item; o prazo dos outros, lido da posologia (o maior, em dias)
    d = db._rx_duracao
    assert d([]) == {"continuos": 0, "temporarios": 0, "dias": None}
    assert d([(True, "1 cp por dia"), (True, None)]) == {"continuos": 2, "temporarios": 0, "dias": None}
    assert d([(False, "1 cp de 8/8 h por 7 dias")]) == {"continuos": 0, "temporarios": 1, "dias": 7}
    assert d([(False, "por 2 semanas"), (False, "1 mês"), (False, "3 MESES")]) == {"continuos": 0, "temporarios": 3, "dias": 90}
    assert d([(True, "por 30 dias"), (False, "se dor")]) == {"continuos": 1, "temporarios": 1, "dias": None}   # o contínuo não conta prazo
    assert d([(False, "10 mg 2x ao dia")]) == {"continuos": 0, "temporarios": 1, "dias": None}                  # "mg" não é prazo


def test_busca_formato_do_resultado(cli):
    rx = nova(cli, itens=[LOS, {"nome": "Dipirona", "dose": "  "}])
    assert busca(cli, "dipirona") == [{"id": rx["id"], "patient_id": 7, "patient": "Maria Silva", "cpf": None, "tipo": "simples",
                                       "status": "rascunho", "data": rx["created_at"], "remedios": ["Losartana 50 mg", "Dipirona"],
                                       "duracao": {"continuos": 0, "temporarios": 2, "dias": None}}]
    out = cli.post(f"/prontuario/receitas/{rx['id']}/emitir",
                   json={"patient_id": 7, "itens": [LOS, {"nome": "Sertralina", "dose": "50 mg"}]}).json()["receitas"]
    assert busca(cli, "sertralina") == [{"id": out[1]["id"], "patient_id": 7, "patient": "Maria Silva", "cpf": None, "tipo": "especial",
                                         "status": "emitida", "data": out[1]["emitida_em"], "remedios": ["Sertralina 50 mg"],
                                         "duracao": {"continuos": 0, "temporarios": 1, "dias": None}}]


def test_busca_sem_curinga(cli):
    """% e _ são letras como as outras (a comparação não é LIKE)."""
    ureia = nova(cli, itens=[{"nome": "Ureia 10%", "dose": "creme"}])
    nova(cli)
    assert ids(cli, "10%") == ids(cli, "%") == [ureia["id"]]
    assert busca(cli, "l%a") == [] and busca(cli, "u_eia") == [] and busca(cli, "_") == []


def test_limite_mede_o_texto_como_sai():
    assert pr.erro_itens([{"nome": "Losartana", "posologia": "  " + "a " * 250}]) == ""   # espaço sobrando não conta (499)
    assert pr.erro_itens(None) == "" and pr.erro_itens([{"nome": " ", "posologia": "x" * 900}]) == ""   # sem nome sai
    assert pr.item_limpo({"nome": "Losartana", "posologia": "p" * 900})["posologia"] == "p" * 500   # gravação/IA: no limite
    assert pr.erro_itens([{"nome": "x" * 2001}]) == "o nome de " + "x" * 60 + " passou do limite de 2000 caracteres"   # abuso


def _apresentacoes_cmed():
    """Cada apresentação da base CMED como a barra "Buscar remédio…" a põe na receita (escolhe() da página): o nome do
    resultado, a dose e a forma da apresentação e cada quantidade de embalagem."""
    subs, marcas = medicamentos._carrega()
    for g in subs + marcas:
        nome = medicamentos._saida(g)["nome"]
        for (dose, forma), qs in g["aps"].items():
            for q in sorted(qs) or [""]:
                yield {"nome": nome, "dose": dose, "forma": forma, "quantidade": q, "posologia": "Conforme orientação médica."}


def test_toda_apresentacao_da_base_cabe_na_receita():
    """Nome, dose e forma vêm da base CMED e não se editam na folha: nenhuma apresentação pode passar do limite (com 120,
    60 e 80, 148 delas, como Foraseq, Enbrel e Enfuvirtida, travavam o rascunho inteiro). O teto tem folga para a base nova."""
    maior, n = dict.fromkeys(("nome", "dose", "forma", "quantidade"), 0), 0
    for it in _apresentacoes_cmed():
        n += 1
        assert pr.erro_itens([it]) == "", it
        for k in maior:
            maior[k] = max(maior[k], len(it[k]))
    assert n > 15000 and maior["nome"] > 1400                           # a base inteira (o maior nome: Pneumovax 23)
    assert all(maior[k] * 1.25 < pr.LIMITE[k] for k in maior), maior     # 25% de folga sobre o maior da base


def test_a_apresentacao_mais_longa_da_base_salva_e_sai_inteira(cli):
    """O maior nome, a maior dose e a maior forma da base CMED, e o Foraseq escolhido pela busca de verdade: o rascunho
    salva, muda e é emitido com o texto inteiro (a folha impressa é a resposta do servidor)."""
    todas = list(_apresentacoes_cmed())
    itens = [max(todas, key=lambda it: len(it[k])) for k in ("nome", "dose", "forma")]
    (fs, *_) = cli.get("/prontuario/remedios/busca?q=foraseq&patient_id=7").json()["itens"]
    a = fs["apresentacoes"][0]
    itens.append({"nome": fs["nome"], "dose": a["dose"], "forma": a["forma"], "posologia": "Inalar 1 cápsula de 12/12 h.",
                  "quantidade": "1 caixa"})
    assert len(itens[0]["nome"]) == 1471 and len(itens[2]["forma"]) == 120 and len(a["forma"]) > 80   # Foraseq: antes, 400
    texto = lambda its: sorted((i["nome"], i["dose"], i["forma"], i["quantidade"]) for i in its)   # noqa: E731
    rx = nova(cli, itens=itens)
    assert texto(rx["itens"]) == texto(itens)
    r = cli.patch(f"/prontuario/receitas/{rx['id']}", json={"patient_id": 7, "itens": itens})
    assert r.status_code == 200 and texto(r.json()["receita"]["itens"]) == texto(itens)
    r = cli.post(f"/prontuario/receitas/{rx['id']}/emitir", json={"patient_id": 7, "itens": itens})
    assert r.status_code == 200, r.text
    assert texto([i for x in r.json()["receitas"] for i in x["itens"]]) == texto(itens) and cli.acessos == [("receita_emitida", 7, 70)]


def test_cancelar_so_emitida_e_com_motivo(cli):
    rx = nova(cli)
    assert cli.post(f"/prontuario/receitas/{rx['id']}/cancelar", json={"motivo": "erro"}).status_code == 409   # rascunho
    cli.post(f"/prontuario/receitas/{rx['id']}/emitir", json={"patient_id": 7})
    assert cli.post(f"/prontuario/receitas/{rx['id']}/cancelar", json={"motivo": "  "}).status_code == 400
    r = cli.post(f"/prontuario/receitas/{rx['id']}/cancelar", json={"motivo": "Dose  errada"})
    assert r.json()["receita"]["status"] == "cancelada" and r.json()["receita"]["motivo_cancelamento"] == "Dose errada"
    assert cli.acessos[-1] == ("receita_cancelada", 7, 70)


def test_conferir_avisa_cada_item(cli):
    r = cli.post("/prontuario/receitas/conferir", json={"patient_id": 7, "itens": [
        {"nome": "Amoxicilina", "dose": "500 mg"}, {"nome": "Losartana", "dose": "500 mg"}, {"nome": "losartana potássica"},
        {"nome": "Tramadol", "dose": "50 mg"}, {"nome": "Remediox"}]})
    amox, los, los2, tram, x = r.json()["avisos"]
    assert amox["alergias"] == ["Penicilina"] and amox["tipo"] == "antimicrobiano"
    assert los["faixa"] == [12.5, 100.0] and los["repetido"] and los2["repetido"]
    assert tram["tipo"] == "especial" and tram["lista"].startswith("A2")
    assert x["nome"].startswith("Remédio fora da lista")


def test_conferir_funcao_renal():
    (met,) = pr.conferir(pr.itens_limpos([{"nome": "Metformina", "dose": "850 mg"}]), "", 38)
    assert met["renal"].startswith("TFG entre 30 e 44")


def test_medico_configuracoes(cli):
    r = cli.get("/me/medico").json()
    assert r["medico"]["crm"] == "123456" and r["faltam"] == []
    r = cli.patch("/me/medico", json={"crm": "CRM-SP 98.765", "crm_uf": "rj", "consultorio_telefone": " (11) 99999-0000 ",
                                      "especialidade": "Clínica médica", "x": "ignora"}).json()
    assert r["medico"]["crm"] == "98765" and r["medico"]["crm_uf"] == "RJ" and r["medico"]["consultorio_telefone"] == "(11) 99999-0000"
    assert cli.patch("/me/medico", json={"crm_uf": "XX"}).status_code == 400
    assert cli.patch("/me/medico", json={"name": " "}).status_code == 400
    assert cli.patch("/me/medico", json={"crm": ""}).json()["faltam"] == ["CRM"]
    assert cli.patch("/me/medico", json={"receita_papel": "a5"}).json()["medico"]["receita_papel"] == "A5"
    assert cli.patch("/me/medico", json={"receita_papel": "A3"}).status_code == 400
    assert cli.patch("/me/medico", json={"receita_papel": ""}).json()["medico"]["receita_papel"] is None


@pytest.mark.parametrize("metodo,rota", [("get", "/prontuario/receitas?patient_id=7"), ("post", "/prontuario/receitas"),
                                         ("post", "/prontuario/receitas/conferir"), ("post", "/prontuario/receitas/busca"),
                                         ("get", "/me/medico"), ("patch", "/me/medico")])
def test_exige_login(monkeypatch, metodo, rota):
    monkeypatch.setattr(auth, "current_user", lambda request: None)
    assert getattr(TestClient(server.app), metodo)(rota).status_code == 401


def test_remedios_para_sugerir(cli):
    nomes = cli.get("/prontuario/remedios").json()["nomes"]
    assert "Losartana" in nomes and "Metformina" in nomes and len(nomes) > 500 and nomes == sorted(set(nomes), key=lambda x: pr.scribe.norm(x))


def test_da_gravacao_so_o_que_continua():
    itens = pr.da_gravacao([{"nome": "losartana", "dose": "50 mg", "posologia": "12/12h", "acao": "mantido"},
                            {"nome": "metformina", "acao": "suspenso"}, {"nome": "dapagliflozina", "dose": "10 mg", "acao": "iniciado"}, "x"])
    assert [(i["nome"], i["continuo"], i["origem"]) for i in itens] == [("Losartana", True, "gravacao"), ("Dapagliflozina", False, "gravacao")]


def test_orientacoes_salvam_limpas_e_vao_em_cada_receita_emitida(cli):
    rx = nova(cli, orientacoes="  Beber   bastante água.  \r\n\n\n\nRetorno em 30 dias. ")
    assert rx["orientacoes"] == "Beber bastante água.\n\nRetorno em 30 dias."
    r = cli.patch(f"/prontuario/receitas/{rx['id']}", json={"patient_id": 7, "itens": [LOS]}).json()["receita"]
    assert r["orientacoes"] == rx["orientacoes"]                                   # sem o campo: ficam como estavam
    r = cli.patch(f"/prontuario/receitas/{rx['id']}", json={"patient_id": 7, "itens": [LOS], "orientacoes": "x" * 1500}).json()["receita"]
    assert len(r["orientacoes"]) == 1000
    amox = {"nome": "Amoxicilina", "dose": "500 mg", "posologia": "1 cápsula de 8/8 h por 7 dias", "quantidade": "21 cápsulas"}
    out = cli.post(f"/prontuario/receitas/{rx['id']}/emitir", json={"patient_id": 7, "itens": [LOS, amox], "orientacoes": "Repouso."}).json()["receitas"]
    assert [x["tipo"] for x in out] == ["simples", "antimicrobiano"] and [x["orientacoes"] for x in out] == ["Repouso.", "Repouso."]
