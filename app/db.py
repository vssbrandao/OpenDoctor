"""Camada de banco (Supabase/Postgres + pgvector)."""
import contextlib
import re
import time

import psycopg
from pgvector.psycopg import register_vector

from . import config

# config de full-text por idioma do documento
_TS = {"english": "english", "portuguese": "portuguese"}


def connect():
    """Conexão avulsa (usada por scripts one-shot, ex.: ingestão)."""
    conn = psycopg.connect(config.require_db())
    register_vector(conn)
    return conn


# --- pool para o servidor (evita reconectar ~3s por request) ---
_pool = None


def get_pool():
    global _pool
    if _pool is None:
        from psycopg_pool import ConnectionPool
        _pool = ConnectionPool(
            config.require_db(), min_size=1, max_size=5, open=True,
            kwargs={"connect_timeout": 15},
            configure=register_vector,
        )
    return _pool


def connection():
    """Context manager que empresta uma conexão do pool."""
    return get_pool().connection()


@contextlib.contextmanager
def trava(chave, espera=30):
    """Trava do banco por chave (pg_advisory_xact_lock na transação de uma conexão do pool, solta ao sair): vale entre
    processos — os dois servidores no ar durante uma publicação. Rende True com a trava; False se não conseguiu em
    `espera` segundos ou se o banco falhou (quem chama segue sem ela). O log só leva o tipo do erro."""
    try:
        cm = connection()
        conn = cm.__enter__()
    except Exception as e:
        print("[banco] trava indisponível:", type(e).__name__, flush=True)
        yield False
        return
    ok = False
    try:
        fim = time.monotonic() + espera
        while not ok:
            ok = conn.execute("select pg_try_advisory_xact_lock(hashtextextended(%s, 0))", (str(chave),)).fetchone()[0]
            if not ok:
                if time.monotonic() > fim:
                    break
                time.sleep(0.1)
    except Exception as e:
        print("[banco] trava falhou:", type(e).__name__, flush=True)
    try:
        yield ok
    finally:
        try:
            conn.rollback()                          # termina a transação: a trava sai junto
        except Exception:
            pass
        cm.__exit__(None, None, None)


def upsert_document(conn, *, source, source_type, title, url, language,
                    publication_date, license, raw_path, content_hash):
    """Insere o documento; se já existir (source+content_hash), devolve (id, created=False)."""
    with conn.cursor() as cur:
        cur.execute(
            """
            insert into documents
              (source, source_type, title, url, language, publication_date, license, raw_path, content_hash)
            values (%s,%s,%s,%s,%s,%s,%s,%s,%s)
            on conflict (source, content_hash) do nothing
            returning id
            """,
            (source, source_type, title, url, language, publication_date, license, raw_path, content_hash),
        )
        row = cur.fetchone()
        if row:
            return row[0], True
        cur.execute(
            "select id from documents where source=%s and content_hash=%s",
            (source, content_hash),
        )
        return cur.fetchone()[0], False


def insert_chunks(conn, document_id, language, chunks, embeddings):
    """chunks: [(section_title, text)]; embeddings: list[list[float]] alinhado a chunks."""
    ts = _TS.get((language or "").lower(), "simple")
    with conn.cursor() as cur:
        for idx, ((section, text), emb) in enumerate(zip(chunks, embeddings)):
            cur.execute(
                f"""
                insert into chunks (document_id, section_title, chunk_index, text, embedding, tsv)
                values (%s,%s,%s,%s,%s, to_tsvector('{ts}', %s))
                on conflict (document_id, chunk_index) do nothing
                """,
                (document_id, section, idx, text, emb, text),
            )
    conn.commit()


def upsert_documents_bulk(conn, rows):
    """rows: tuplas (source, source_type, title, url, language, publication_date,
    license, raw_path, content_hash). 1 round-trip. Devolve {content_hash: id} dos NOVOS."""
    if not rows:
        return {}
    ph = ",".join(["(%s,%s,%s,%s,%s,%s,%s,%s,%s)"] * len(rows))
    sql = ("insert into documents (source, source_type, title, url, language, "
           "publication_date, license, raw_path, content_hash) values " + ph +
           " on conflict (source, content_hash) do nothing returning content_hash, id")
    flat = [v for r in rows for v in r]
    with conn.cursor() as cur:
        cur.execute(sql, flat)
        return {h: i for (h, i) in cur.fetchall()}


def insert_chunks_bulk(conn, rows, language="english"):
    """rows: (document_id, section_title, chunk_index, text, embedding). 1 round-trip."""
    if not rows:
        return
    ts = _TS.get((language or "").lower(), "simple")
    unit = "(%s,%s,%s,%s,%s, to_tsvector('" + ts + "', %s))"
    ph = ",".join([unit] * len(rows))
    sql = ("insert into chunks (document_id, section_title, chunk_index, text, embedding, tsv) "
           "values " + ph + " on conflict (document_id, chunk_index) do nothing")
    flat = []
    for (doc_id, section, idx, text, emb) in rows:
        flat += [doc_id, section, idx, text, emb, text]
    with conn.cursor() as cur:
        cur.execute(sql, flat)
    conn.commit()


def counts(conn):
    with conn.cursor() as cur:
        cur.execute("select count(*) from documents")
        d = cur.fetchone()[0]
        cur.execute("select count(*) from chunks")
        c = cur.fetchone()[0]
    return d, c


# ===== usuários + tokens de calendário (Fase B, multiusuário) =====

_USER_COLS = "id, email, name, picture, session_version, crm_status, crm_fonte"
_DISPENSA = {"ok": None, "t": 0.0}
DISPENSA_RECHECA_S = 60


def tem_dispensa(conn):
    """A migração 0019 (users.crm_dispensado_em) já foi aplicada? Sem ela o servidor segue como antes: ninguém está
    liberado sem a confirmação no CFM, e a página de cadastros avisa que falta a migração (a publicação não derruba o
    login). Guardado: "sim" para sempre; "não" é conferido de novo a cada DISPENSA_RECHECA_S (o dono pode aplicar a
    migração com o app no ar). Usa a conexão de quem chama (não pega outra do pool)."""
    if _DISPENSA["ok"] or (_DISPENSA["ok"] is False and time.monotonic() - _DISPENSA["t"] < DISPENSA_RECHECA_S):
        return _DISPENSA["ok"]
    ok = bool(conn.execute("""select exists(select 1 from pg_attribute where attrelid = to_regclass('users')
                                            and attname = 'crm_dispensado_em' and not attisdropped)""").fetchone()[0])
    _DISPENSA.update(ok=ok, t=time.monotonic())
    return ok


def _user_cols(conn):
    """As colunas do usuário; com a 0019, também se a conta foi liberada sem a confirmação no CFM."""
    return _USER_COLS + (", crm_dispensado_em is not null" if tem_dispensa(conn) else "")


_EXCLUSAO = {"ok": None, "t": 0.0}


def tem_exclusao(conn):
    """A migração 0020 (users.excluida_em: conta excluída pelo médico) já foi aplicada? Sem ela o servidor segue como
    antes e só a exclusão espera (MigracaoPendente). Guardado como tem_dispensa."""
    if _EXCLUSAO["ok"] or (_EXCLUSAO["ok"] is False and time.monotonic() - _EXCLUSAO["t"] < DISPENSA_RECHECA_S):
        return _EXCLUSAO["ok"]
    ok = bool(conn.execute("""select exists(select 1 from pg_attribute where attrelid = to_regclass('users')
                                            and attname = 'excluida_em' and not attisdropped)""").fetchone()[0])
    _EXCLUSAO.update(ok=ok, t=time.monotonic())
    return ok


def _viva(conn, alias=""):
    """Filtro de conta não excluída (` and <alias>excluida_em is null`), só com a 0020: a conta excluída não entra,
    não aparece aos administradores e não conta como dona de um CRM."""
    return f" and {alias}excluida_em is null" if tem_exclusao(conn) else ""


def _row_to_user(row):
    """sv = versão da sessão (muda ao trocar a senha; o cookie guarda a versão com que foi criado).
    crm_status/crm_fonte: a conferência do CRM no cadastro (NULL = conta anterior a ela; veja 0017_crm.sql).
    crm_dispensado: aprovada à mão e liberada por um administrador sem a confirmação no CFM (0019)."""
    if not row:
        return None
    return {"id": str(row[0]), "email": row[1], "name": row[2], "picture": row[3],
            "sv": row[4] if len(row) > 4 else 0,
            "crm_status": row[5] if len(row) > 5 else None, "crm_fonte": row[6] if len(row) > 6 else None,
            "crm_dispensado": bool(row[7]) if len(row) > 7 else False}


def _crm_params(email, crm):
    """Parâmetros do CRM de uma conta nova, a partir da decisão do cadastro: {crm, uf, status, fonte, situacao}.
    Sem decisão (None), a conta nasce como as anteriores (só nos testes e scripts)."""
    crm = crm or {}
    return {"email": (email or "").strip().lower(), "crm": crm.get("crm") or None, "uf": crm.get("uf") or None,
            "st": crm.get("status"), "fonte": crm.get("fonte") or None, "sit": crm.get("situacao") or None}


def _crm_trava(cur, crm):
    """Dois cadastros do mesmo CRM/UF ao mesmo tempo (até em dois processos) esperam um o outro: o segundo já vê a
    conta do primeiro e fica pendente (pg_advisory_xact_lock: solta no commit)."""
    crm = crm or {}
    if crm.get("crm") and crm.get("uf"):
        cur.execute("select pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"crm:{crm['uf']}:{crm['crm']}",))


# O CRM repetido é decidido aqui, na hora de criar a conta (e não só no início do cadastro, que espera o código por até
# 30 min): 'verificado' de um CRM/UF que outra conta (não recusada nem excluída) já tem vira 'pendente', sem fonte —
# alguém com os dados de um médico não abre uma 2ª conta verificada enquanto o médico ainda está no passo do código.
def _crm_decisao(conn):
    return f"""with dec as (select case when %(st)s::text = 'verificado' and exists(
                      select 1 from users where crm = %(crm)s::text and crm_uf = %(uf)s::text
                        and coalesce(crm_status, '') <> 'recusado' and lower(email) <> %(email)s::text{_viva(conn)})
                    then 'pendente' else %(st)s::text end as st)"""
_CRM_COLS = "crm, crm_uf, crm_status, crm_fonte, crm_situacao, crm_verificado_em, crm_pedido_em"
_CRM_VALS = """%(crm)s::text, %(uf)s::text, dec.st, case when dec.st = 'verificado' then %(fonte)s::text end,
               %(sit)s::text, case when dec.st = 'verificado' then now() end, case when dec.st = 'pendente' then now() end"""


def upsert_user(email, name=None, picture=None, google_sub=None, crm=None, so_existente=False):
    """Cria ou atualiza o usuário pela conta Google; devolve o dict do usuário.
    E-mail sempre em minúsculas — o mesmo do login por código, para não duplicar a conta.
    O nome do Google só preenche um nome vazio: o que o médico corrigiu em Configurações (vai na receita) fica.
    `crm`: a decisão do Registro profissional (conta nova); numa conta que já existe, o CRM dela não muda.
    `so_existente`: a entrada numa conta que já existia — só atualiza; se ela não existe mais (excluída no meio do
    caminho), devolve None em vez de criar uma conta sem o Registro profissional."""
    email = (email or "").strip().lower()
    if so_existente:
        with connection() as conn:
            cols = _user_cols(conn)
            row = conn.execute(
                f"""update users set name = coalesce(nullif(name, ''), %(name)s), picture = coalesce(%(pic)s, picture),
                                     google_sub = coalesce(%(sub)s, google_sub), last_login = now()
                    where lower(email) = %(email)s{_viva(conn)} returning {cols}""",
                dict(email=email, name=name, pic=picture, sub=google_sub)).fetchone()
            conn.commit()
        return _row_to_user(row)
    with connection() as conn:
        cols = _user_cols(conn)
        with conn.cursor() as cur:
            _crm_trava(cur, crm)
            cur.execute(
                f"""
                {_crm_decisao(conn)}
                insert into users (email, name, picture, google_sub, terms_accepted_at, last_login, {_CRM_COLS})
                select %(email)s, %(name)s, %(pic)s, %(sub)s, now(), now(), {_CRM_VALS} from dec
                on conflict (email) do update set
                  name = coalesce(nullif(users.name, ''), excluded.name),
                  picture = coalesce(excluded.picture, users.picture),
                  google_sub = coalesce(excluded.google_sub, users.google_sub),
                  last_login = now()
                returning {cols}
                """,
                dict(_crm_params(email, crm), name=name, pic=picture, sub=google_sub),
            )
            row = cur.fetchone()
        conn.commit()
    return _row_to_user(row)


def get_user(user_id):
    """A conta pelo id (a da sessão) — a excluída não volta: nenhuma sessão, tíquete ou retorno do Google vale nela."""
    with connection() as conn:
        with conn.cursor() as cur:
            cur.execute(f"select {_user_cols(conn)} from users where id = %s{_viva(conn)}", (user_id,))
            return _row_to_user(cur.fetchone())


# ===== login por e-mail: senha + código de confirmação (cadastro / redefinir senha) =====

CODE_TTL_S = 10 * 60          # o código vale 10 min
CODE_MAX_ATTEMPTS = 5         # tentativas por código
CODE_RESEND_S = 30            # intervalo mínimo entre envios para o mesmo e-mail
CODE_MAX_PER_HOUR = 10        # envios por e-mail por hora (de um IP só, 5: server "codigo_email"; o aparelho conhecido
                              # da conta, na nova senha, fica fora deste teto)
CODE_MAX_WRONG_PER_HOUR = 25  # tentativas erradas somadas de todos os códigos do e-mail: com mais códigos, não mais chutes
CODE_MAX_WRONG_PER_DAY = 50


def user_by_email(email):
    with connection() as conn:
        with conn.cursor() as cur:
            cur.execute(f"select {_user_cols(conn)} from users where lower(email) = lower(%s){_viva(conn)}", (email,))
            return _row_to_user(cur.fetchone())


def user_by_google_sub(sub):
    """A conta ligada a esta conta Google (o `sub` não muda quando o e-mail do Google muda) ou None."""
    if not sub:
        return None
    with connection() as conn:
        with conn.cursor() as cur:
            cur.execute(f"select {_user_cols(conn)} from users where google_sub = %s{_viva(conn)}", (str(sub),))
            return _row_to_user(cur.fetchone())


LOCK_AFTER = 5               # senhas erradas seguidas até bloquear
LOCK_MINUTES = 15


def create_email_user(email, name, password_hash, crm=None, so_existente=False):
    """Cadastro por e-mail, depois de confirmar o código: grava a senha, o aceite dos termos e o CRM com a decisão
    do cadastro (`crm`: {crm, uf, status, fonte, situacao}).
    Se o e-mail passou a existir no meio do caminho (entrou pelo Google), o dono do e-mail acabou de
    prová-lo com o código: só define a senha se a conta ainda não tinha uma (o CRM dela não muda).
    CRM/UF que outra conta já tem: a conta nasce pendente mesmo que o tíquete diga 'verificado' (_crm_decisao).
    `so_existente`: a conta já existia — só atualiza; excluída no meio do caminho, devolve None (não cria uma conta
    sem o CRM)."""
    if so_existente:
        with connection() as conn:
            cols = _user_cols(conn)
            row = conn.execute(
                f"""update users set name = coalesce(name, %(name)s), password_hash = coalesce(password_hash, %(ph)s),
                                     terms_accepted_at = coalesce(terms_accepted_at, now()), last_login = now()
                    where lower(email) = %(email)s{_viva(conn)} returning {cols}""",
                dict(email=(email or "").strip().lower(), name=name, ph=password_hash)).fetchone()
            conn.commit()
        return _row_to_user(row)
    with connection() as conn:
        cols = _user_cols(conn)
        with conn.cursor() as cur:
            _crm_trava(cur, crm)
            cur.execute(
                f"""
                {_crm_decisao(conn)}
                insert into users (email, name, password_hash, terms_accepted_at, last_login, {_CRM_COLS})
                select %(email)s, %(name)s, %(ph)s, now(), now(), {_CRM_VALS} from dec
                on conflict (email) do update set
                  name = coalesce(users.name, excluded.name),
                  password_hash = coalesce(users.password_hash, excluded.password_hash),
                  terms_accepted_at = coalesce(users.terms_accepted_at, excluded.terms_accepted_at),
                  last_login = now()
                returning {cols}
                """,
                dict(_crm_params(email, crm), email=email, name=name, ph=password_hash),
            )
            row = cur.fetchone()
        conn.commit()
    return _row_to_user(row)


def account(email):
    """O que a tela inicial precisa saber: a conta existe? tem senha? (None = não existe)"""
    with connection() as conn:
        with conn.cursor() as cur:
            cur.execute(f"select password_hash is not null from users where lower(email) = lower(%s){_viva(conn)}", (email,))
            row = cur.fetchone()
    return None if row is None else {"password": bool(row[0])}


def password_login_info(email):
    """Dados para conferir a senha: dict com id, hash, sv, segundos restantes de bloqueio e a conferência do CRM
    (crm_status/crm_fonte/crm_dispensado, para a tela saber se a conta ainda espera) — ou None."""
    with connection() as conn:
        disp = ", crm_dispensado_em is not null" if tem_dispensa(conn) else ""
        with conn.cursor() as cur:
            cur.execute(
                f"""select id, password_hash, session_version,
                           greatest(0, ceil(extract(epoch from locked_until - now())))::int, crm_status, crm_fonte{disp}
                    from users where lower(email) = lower(%s){_viva(conn)}""", (email,))
            row = cur.fetchone()
    if not row:
        return None
    return {"id": str(row[0]), "hash": row[1], "sv": row[2], "locked_s": row[3] or 0,
            "crm_status": row[4], "crm_fonte": row[5], "crm_dispensado": bool(row[6]) if len(row) > 6 else False}


def login_failed(user_id):
    """Senha errada: conta o erro e bloqueia por LOCK_MINUTES após LOCK_AFTER seguidos.
    Devolve (tentativas restantes, segundos de bloqueio)."""
    with connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """update users set
                     failed_logins = case when failed_logins + 1 >= %s then 0 else failed_logins + 1 end,
                     locked_until  = case when failed_logins + 1 >= %s
                                          then now() + %s * interval '1 minute' else locked_until end
                   where id = %s returning failed_logins, locked_until > now()""",
                (LOCK_AFTER, LOCK_AFTER, LOCK_MINUTES, user_id))
            failed, locked = cur.fetchone()
        conn.commit()
    return (0, LOCK_MINUTES * 60) if locked else (LOCK_AFTER - failed, 0)


def login_succeeded(user_id):
    with connection() as conn:
        with conn.cursor() as cur:
            cur.execute("update users set failed_logins = 0, locked_until = null, last_login = now() where id = %s",
                        (user_id,))
        conn.commit()


def record_login(user_id, event, method, ip=None, user_agent=None, device=None):
    """Registra um acesso (tabela login_events). Numa entrada ("entrou"), devolve True se o aparelho é
    novo numa conta que já tinha entradas registradas — a primeira registrada não conta (não há com o
    que comparar: contas antigas e contas recém-criadas não recebem aviso)."""
    with connection() as conn:
        new_device = False
        if event == "entrou":
            before, known = conn.execute(
                """select exists(select 1 from login_events where user_id = %s and event = 'entrou'),
                          exists(select 1 from login_events where user_id = %s and event = 'entrou' and device = %s)""",
                (user_id, user_id, device)).fetchone()
            new_device = bool(before and not known)
        conn.execute("""insert into login_events (user_id, event, method, ip, user_agent, device)
                        values (%s,%s,%s,%s,%s,%s)""",
                     (user_id, event, method, (ip or "")[:64] or None, (user_agent or "")[:400] or None, device))
        conn.commit()
    return new_device


# ----- limpeza (LGPD: não guardar além do necessário) -----
# Códigos de e-mail: 1 dia. Registro de acessos: 1 ano (o Marco Civil exige pelo menos 6 meses).
# O registro de acesso ao PRONTUÁRIO (access_log) não entra aqui: faz parte do prontuário. Nem a transcrição da
# gravação (recordings, recording_segments: prontuário, 20 anos); só o ÁUDIO dela (recording_audio, migração 0022),
# guardado 1 ano para o player do prontuário (decisão de 13/11/2026).
RETENTION = {"login_codes": "1 day", "login_events": "1 year", "cfm_tentativas": "2 days", "recording_audio": "1 year"}


def cleanup_old_records():
    """Apaga o que passou do prazo. Devolve {tabela: linhas apagadas}."""
    out = {}
    with connection() as conn:
        for table, keep in RETENTION.items():
            if table == "recording_audio" and not tem_audio(conn):
                continue                                # sem a migração 0022: não há o que limpar
            cur = conn.execute(f"delete from {table} where created_at < now() - interval '{keep}'")
            out[table] = cur.rowcount
        # conta recusada não guarda a agenda: a recusa já apaga; isto cobre a falha dela e uma volta do Google que a
        # recusa não viu (a agenda pedida logo depois do cadastro pelo Google)
        cur = conn.execute("delete from oauth_tokens where user_id in (select id from users where crm_status = 'recusado')")
        out["oauth_tokens_recusadas"] = cur.rowcount
        # nem a conta excluída (a exclusão já apaga; isto cobre uma volta do Google que chegou depois)
        if tem_exclusao(conn):
            cur = conn.execute("delete from oauth_tokens where user_id in (select id from users where excluida_em is not null)")
            out["oauth_tokens_excluidas"] = cur.rowcount
        conn.commit()
    return out


def set_password(user_id, password_hash, sv=None):
    """Nova senha (redefinição): zera bloqueio e muda a versão da sessão — as sessões abertas em
    outros aparelhos deixam de valer. sv: a versão do tíquete; com ela, só troca se a conta ainda está nessa versão
    (o tíquete vale uma vez, mesmo com dois processos no ar durante uma publicação). Devolve o usuário atualizado,
    ou None se a versão já mudou."""
    with connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"""update users set password_hash = %s, session_version = session_version + 1,
                                     failed_logins = 0, locked_until = null, last_login = now()
                    where id = %s and (%s::int is null or session_version = %s){_viva(conn)} returning {_user_cols(conn)}""",
                (password_hash, user_id, sv, sv))
            row = cur.fetchone()
        conn.commit()
    return _row_to_user(row) if row else None


def excluir_conta(user_id, email):
    """Exclui a conta a pedido do médico (Perfil, com o e-mail digitado). A linha NÃO é apagada: as tabelas do
    prontuário apontam para users com on delete cascade, e prontuários, pacientes, receitas, gravações (o texto),
    exames e o registro de acessos ficam pelo prazo legal (Lei 13.787/2018), sem acesso pelo app. Numa transação:
    - sai o áudio das gravações (recording_audio, migração 0022): não é prontuário, só servia ao player;
    - o e-mail e a conta Google saem da linha (vão para email_excluido e google_sub_excluido; no lugar do e-mail fica
      'excluida:<id>', que não é e-mail e nunca é achado): o mesmo médico pode criar uma conta nova, vazia;
    - sem senha nem foto, e as sessões caem em todos os aparelhos (session_version + 1; get_user já não a acha);
    - saem a agenda (tokens), os códigos de e-mail do endereço e o contador da confirmação no CFM;
    - o encerramento fica no access_log (que nunca é limpo).
    Nome, CRM/UF, especialidade e consultório ficam: são a autoria do prontuário e o cabeçalho das receitas.
    Só exclui se o e-mail é o da conta e ela ainda não foi excluída (dois pedidos não excluem duas vezes).
    Devolve {email, name} (para o aviso por e-mail) ou None. Sem a migração 0020: MigracaoPendente."""
    email = (email or "").strip().lower()
    with connection() as conn:
        if not tem_exclusao(conn):
            raise MigracaoPendente("0020_conta_excluida.sql")
        r = conn.execute(
            """update users set excluida_em = now(), email_excluido = email, email = 'excluida:' || id::text,
                                google_sub_excluido = google_sub, google_sub = null, password_hash = null, picture = null,
                                session_version = session_version + 1, failed_logins = 0, locked_until = null
               where id = %s and lower(email) = %s and excluida_em is null returning email_excluido, name""",
            (user_id, email)).fetchone()
        if not r:
            conn.rollback()
            return None
        conn.execute("delete from oauth_tokens where user_id = %s", (user_id,))
        if tem_audio(conn):
            conn.execute("delete from recording_audio where user_id = %s", (user_id,))
        conn.execute("delete from login_codes where lower(email) = %s", (email,))
        conn.execute("delete from cfm_tentativas where chave = %s", ("conf:" + str(user_id),))
        conn.execute("insert into access_log (user_id, action) values (%s, 'conta_excluida')", (user_id,))
        conn.commit()
    return {"email": r[0], "name": r[1]}


def new_login_code(email, code_hash, teto=True):
    """Guarda um código novo e invalida os anteriores. Devolve ("ok", 0), ("aguarde", segundos)
    ou ("limite", 0) quando o e-mail já recebeu códigos demais. `teto=False`: o aparelho conhecido da conta (nova senha)
    não esbarra nos códigos que outra pessoa pediu para este e-mail (os 30 s continuam)."""
    with connection() as conn:
        with conn.cursor() as cur:
            cur.execute("delete from login_codes where created_at < now() - interval '1 day'")
            # os 30 s contam do último código que ainda dá para usar: o que acabou nas tentativas erradas não segura o
            # novo (a tela manda pedir outro em "Reenviar código"); o teto da hora conta todos
            cur.execute(
                """select count(*), extract(epoch from now() - max(created_at) filter (
                          where used_at is null and attempts < %s and expires_at > now()))
                   from login_codes where email = %s and created_at > now() - interval '1 hour'""",
                (CODE_MAX_ATTEMPTS, email))
            n, since = cur.fetchone()
            if since is not None and since < CODE_RESEND_S:
                conn.commit()
                return "aguarde", int(CODE_RESEND_S - since) + 1
            if teto and n >= CODE_MAX_PER_HOUR:
                conn.commit()
                return "limite", 0
            if teto:
                hora, dia = cur.execute(
                    """select coalesce(sum(attempts) filter (where created_at > now() - interval '1 hour'), 0),
                              coalesce(sum(attempts), 0)
                       from login_codes where email = %s and created_at > now() - interval '1 day'""", (email,)).fetchone()
                if hora >= CODE_MAX_WRONG_PER_HOUR or dia >= CODE_MAX_WRONG_PER_DAY:
                    conn.commit()
                    return "limite", 0                # o código não valeria: erradas demais neste e-mail
            cur.execute("update login_codes set used_at = now() where email = %s and used_at is null", (email,))
            cur.execute(
                "insert into login_codes (email, code_hash, expires_at) values (%s, %s, now() + %s * interval '1 second')",
                (email, code_hash, CODE_TTL_S))
        conn.commit()
    return "ok", 0


def discard_login_code(email):
    """O envio falhou: apaga o código que acabou de ser criado (não conta para reenvio/limite)."""
    with connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """delete from login_codes where id = (select id from login_codes
                   where email = %s and used_at is null order by created_at desc limit 1)""", (email,))
        conn.commit()


def check_login_code(email, code_hash, soma=True):
    """Confere o código mais recente do e-mail. Devolve ("ok", 0), ("errado", tentativas restantes),
    ("expirado", 0) ou ("bloqueado", 0). O código só serve uma vez."""
    import hmac
    with connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """select id, code_hash, attempts, expires_at > now() from login_codes
                   where email = %s and used_at is null order by created_at desc limit 1 for update""",
                (email,))
            row = cur.fetchone()
            if not row or not row[3]:
                conn.commit()
                return "expirado", 0
            cid, h, attempts, _ = row
            if attempts >= CODE_MAX_ATTEMPTS:
                conn.commit()
                return "bloqueado", 0
            # as erradas de todos os códigos do e-mail somadas: pedir códigos novos não dá mais chutes
            hora, dia = cur.execute(
                """select coalesce(sum(attempts) filter (where created_at > now() - interval '1 hour'), 0),
                          coalesce(sum(attempts), 0)
                   from login_codes where email = %s and created_at > now() - interval '1 day'""", (email,)).fetchone()
            if soma and (hora >= CODE_MAX_WRONG_PER_HOUR or dia >= CODE_MAX_WRONG_PER_DAY):
                conn.commit()
                return "bloqueado_email", 0
            if hmac.compare_digest(h, code_hash):
                cur.execute("update login_codes set used_at = now() where id = %s", (cid,))
                conn.commit()
                return "ok", 0
            cur.execute("update login_codes set attempts = attempts + 1 where id = %s", (cid,))
            conn.commit()
    left = CODE_MAX_ATTEMPTS - attempts - 1
    return ("errado", left) if left > 0 else ("bloqueado", 0)


def set_token(user_id, provider, *, access_token, refresh_token, expires_at, scope, account_email):
    """Grava/atualiza o token de calendário do usuário. Não apaga o refresh_token
    existente se o provedor não mandar um novo nesta troca. Na conta excluída não grava (a volta do Google que chega
    depois da exclusão)."""
    with connection() as conn:
        viva = "where not exists (select 1 from users where id = %s and excluida_em is not null)" if tem_exclusao(conn) else ""
        with conn.cursor() as cur:
            cur.execute(
                f"""
                insert into oauth_tokens
                  (user_id, provider, access_token, refresh_token, expires_at, scope, account_email, updated_at)
                select %s,%s,%s,%s,%s,%s,%s, now() {viva}
                on conflict (user_id, provider) do update set
                  access_token = excluded.access_token,
                  refresh_token = coalesce(excluded.refresh_token, oauth_tokens.refresh_token),
                  expires_at = excluded.expires_at,
                  scope = excluded.scope,
                  account_email = coalesce(excluded.account_email, oauth_tokens.account_email),
                  updated_at = now()
                """,
                (user_id, provider, access_token, refresh_token, expires_at, scope, account_email) + ((user_id,) if viva else ()),
            )
        conn.commit()


def get_token(user_id, provider):
    with connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """select access_token, refresh_token, expires_at, scope, account_email
                   from oauth_tokens where user_id = %s and provider = %s""",
                (user_id, provider),
            )
            row = cur.fetchone()
    if not row:
        return None
    return {"access_token": row[0], "refresh_token": row[1], "expires_at": row[2],
            "scope": row[3], "account_email": row[4]}


def update_access_token(user_id, provider, access_token, expires_at, refresh_token=None):
    with connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """update oauth_tokens set access_token=%s, expires_at=%s,
                   refresh_token=coalesce(%s, refresh_token), updated_at=now()
                   where user_id=%s and provider=%s""",
                (access_token, expires_at, refresh_token, user_id, provider),
            )
        conn.commit()


def delete_token(user_id, provider):
    with connection() as conn:
        with conn.cursor() as cur:
            cur.execute("delete from oauth_tokens where user_id=%s and provider=%s",
                        (user_id, provider))
        conn.commit()


def mark_token_dead(user_id, provider, refresh_token):
    """O provedor recusou a renovação: tira o refresh_token e o token de acesso vencido (a linha fica, com o
    e-mail, até o médico reconectar ou desconectar). Assim a agenda não pede a renovação de novo a cada
    atualização e a tela mostra "Reconectar". Só mexe se o refresh_token ainda é o que falhou: uma reconexão
    gravada nesse meio-tempo fica intacta."""
    with connection() as conn:
        conn.execute("""update oauth_tokens set refresh_token = null, access_token = '',
                          expires_at = least(coalesce(expires_at, now()), now()), updated_at = now()
                        where user_id = %s and provider = %s and refresh_token = %s""", (user_id, provider, refresh_token))
        conn.commit()


def dead_providers(user_id):
    """Calendários conectados que não renovam mais (acesso vencido e sem refresh_token): precisam reconectar."""
    with connection() as conn:
        rows = conn.execute("""select provider from oauth_tokens where user_id = %s and refresh_token is null
                               and (expires_at is null or expires_at <= now())""", (user_id,)).fetchall()
    return {r[0] for r in rows}


def connected_providers(user_id):
    with connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "select provider, account_email from oauth_tokens where user_id=%s",
                (user_id,))
            return {p: email for (p, email) in cur.fetchall()}


# --- prontuário (anotações clínicas por paciente) ---
def patient_key(name):
    """Chave estável do paciente a partir do nome: minúsculas, sem acento, espaços únicos.
    Tira só os acentos (marcas combinantes): letras de outros alfabetos e ł/ø/ß continuam,
    então "李雷" ou "Łukasz" têm chave própria (antes viravam "" e "ukasz")."""
    import unicodedata
    n = unicodedata.normalize("NFKD", name or "")
    n = "".join(c for c in n if not unicodedata.combining(c))
    return " ".join(n.casefold().split())


class NoteLocked(Exception):
    """Evolução finalizada: não pode mais ser alterada (só adendos)."""


class NoteOtherPatient(Exception):
    """A consulta já tem evolução de outro paciente (o paciente do evento foi trocado): não sobrescreve nem muda de dono."""


_PCOLS = "id, name, patient_key, birth_date, sex, cpf, phone, allergies, problems, medications"
CONTATO = ("email", "coverage", "health_plan")            # migração 0021: e-mail, particular/convênio e o plano
_CONTATO = {"ok": None, "t": 0.0}


def tem_contato(conn):
    """A migração 0021 (patients.email, coverage, health_plan) já foi aplicada? Sem ela o cadastro segue como antes e
    só o paciente criado ou editado com esses campos espera (MigracaoPendente). Guardado como tem_dispensa."""
    if _CONTATO["ok"] or (_CONTATO["ok"] is False and time.monotonic() - _CONTATO["t"] < DISPENSA_RECHECA_S):
        return _CONTATO["ok"]
    ok = bool(conn.execute("""select exists(select 1 from pg_attribute where attrelid = to_regclass('patients')
                                            and attname = 'health_plan' and not attisdropped)""").fetchone()[0])
    _CONTATO.update(ok=ok, t=time.monotonic())
    return ok


def _pcols(conn):
    """As colunas do paciente; com a 0021, também o e-mail, particular/convênio e o plano (no fim: _patient lê por posição)."""
    return _PCOLS + (", " + ", ".join(CONTATO) if tem_contato(conn) else "")


def _patient(r):
    return {"id": r[0], "name": r[1], "key": r[2], "example": r[2] == EXAMPLE_KEY,
            "birth_date": r[3].isoformat() if r[3] else None, "sex": r[4], "cpf": r[5], "phone": r[6],
            "allergies": r[7] or "", "problems": r[8] or "", "medications": r[9] or "",
            "email": r[10] if len(r) > 10 else None, "coverage": r[11] if len(r) > 11 else None,
            "health_plan": r[12] if len(r) > 12 else None}


def list_patients(user_id, limit=1000, q=None):
    """Pacientes do médico (os usados mais recentemente primeiro), com nascimento/sexo (para
    diferenciar homônimos) e o resumo do prontuário: nº de anotações e data da última.
    q: só os que têm q no nome (sem acento nem maiúscula, como a busca da tela), procurados entre todos.
    Com a migração 0021, também particular/convênio e o plano (a coluna Convênio da tela Pacientes); sem ela, None."""
    filtro, args = "", ()
    if q is not None:                                 # a de exemplo é achada pelo nome, não pela chave
        k = patient_key(q)
        filtro = """and ((p.patient_key <> %s and position(%s in p.patient_key) > 0)
                         or (p.patient_key = %s and position(%s in lower(p.name)) > 0))"""
        args = (EXAMPLE_KEY, k, EXAMPLE_KEY, k)
    with connection() as conn:
        conv = ", p.coverage, p.health_plan" if tem_contato(conn) else ", null, null"
        with conn.cursor() as cur:
            cur.execute(
                f"""select p.id, p.name, p.birth_date, p.sex, p.patient_key = %s,
                          count(n.id) filter (where n.content <> ''),
                          max(coalesce(n.event_start, n.created_at)) filter (where n.content <> ''){conv}
                   from patients p
                   left join clinical_notes n on n.user_id = p.user_id and n.patient_id = p.id
                   where p.user_id = %s {filtro}
                   group by p.id
                   order by p.updated_at desc limit %s""",
                (EXAMPLE_KEY, user_id, *args, limit))
            return [{"id": r[0], "name": r[1], "birth_date": r[2].isoformat() if r[2] else None, "sex": r[3],
                     "example": r[4], "notes": r[5], "last": r[6].isoformat() if r[6] else None,
                     "coverage": r[7] or None, "health_plan": r[8] or None} for r in cur.fetchall()]


def find_patients(user_id, name):
    """Pacientes com o mesmo nome normalizado (homônimos)."""
    with connection() as conn:
        rows = conn.execute(f"select {_pcols(conn)} from patients where user_id = %s and patient_key = %s order by id",
                            (user_id, patient_key(name))).fetchall()
    return [_patient(r) for r in rows]


def find_by_cpf(user_id, cpf, exclude_id=None):
    """Outro paciente do médico com o mesmo CPF (o CPF identifica a pessoa)."""
    if not cpf:
        return None
    with connection() as conn:
        r = conn.execute(f"""select {_pcols(conn)} from patients where user_id = %s and cpf = %s
                             and (%s::bigint is null or id <> %s) limit 1""",
                         (user_id, cpf, exclude_id, exclude_id)).fetchone()
    return _patient(r) if r else None


# paciente fictícia criada em toda conta nova (app/exemplo.py); pode ser excluída com o prontuário fictício
# (só com ele: ver delete_patient). É reconhecida pela CHAVE, nunca pelo nome ("Maria Silva" é comum): patient_key()
# jamais devolve texto começando com espaço, então nenhum paciente real — nem consulta antiga só com o nome — cai nela.
EXAMPLE_NAME = "Maria Silva"
EXAMPLE_KEY = " exemplo"
EXAMPLE_FILE = "laudo-exemplo.pdf"                            # o laudo em PDF que vem com ela (exemplo.laudo_pdf):
EXAMPLE_FILE_MARK = b"/Title (Laudo de exemplo - OpenDoctor)"   # reconhecido pelo nome e por esta marca no PDF
# o médico excluiu a de exemplo: linha no access_log (nunca entra na limpeza; sem patient_id, não some com ela) que
# impede criá-la de novo (create_example_patient, exemplo.garante)
EXAMPLE_DELETED = "example_delete"
_EXAMPLE_DELETED_SQL = "select 1 from access_log where user_id = %(u)s and patient_id is null and action = %(a)s"


def has_example(user_id):
    """A conta tem a paciente de exemplo? (contas antigas não têm; o médico pode tê-la excluído)"""
    with connection() as conn:
        return conn.execute("select 1 from patients where user_id = %s and patient_key = %s limit 1",
                            (user_id, EXAMPLE_KEY)).fetchone() is not None


def example_state(user_id):
    """A paciente de exemplo da conta: (id ou None, o médico a excluiu?, tem receitas?, tem o laudo?)."""
    with connection() as conn:
        return conn.execute(f"""
            with p as (select id from patients where user_id = %(u)s and patient_key = %(k)s limit 1)
            select (select id from p), exists ({_EXAMPLE_DELETED_SQL}),
                   exists (select 1 from receitas where user_id = %(u)s and patient_id = (select id from p)),
                   exists (select 1 from patient_files where user_id = %(u)s and patient_id = (select id from p)
                             and name = %(f)s)""",
                            {"u": user_id, "k": EXAMPLE_KEY, "a": EXAMPLE_DELETED, "f": EXAMPLE_FILE}).fetchone()


def create_patient(user_id, name, birth_date=None, sex=None, cpf=None, phone=None, key=None,
                   email=None, coverage=None, health_plan=None):
    """Cria o paciente. E-mail, particular/convênio e plano só com a migração 0021 (sem ela: MigracaoPendente se algum
    vier preenchido; vazios, cria como antes)."""
    with connection() as conn:
        extra = (email, coverage, health_plan)
        if tem_contato(conn):
            cols, marks = ", " + ", ".join(CONTATO), ",%s,%s,%s"
        elif any(extra):
            raise MigracaoPendente("0021_paciente_contato.sql")
        else:
            cols, marks, extra = "", "", ()
        r = conn.execute(
            f"""insert into patients (user_id, patient_key, name, birth_date, sex, cpf, phone{cols})
                values (%s,%s,%s,%s,%s,%s,%s{marks}) returning {_pcols(conn)}""",
            (user_id, key or patient_key(name), name, birth_date, sex, cpf, phone, *extra)).fetchone()
        conn.commit()
    return _patient(r)


class AmbiguousPatient(Exception):
    """Há mais de um paciente com esse nome: não dá para adivinhar qual (homônimos)."""


def ensure_patient(user_id, name):
    """Paciente pelo nome (eventos antigos, só com o nome): o único cadastrado com esse nome, ou um
    novo. Com homônimos levanta AmbiguousPatient (nunca escolhe um ao acaso). Retorna ({...}, created)."""
    same = find_patients(user_id, name)
    if len(same) > 1:
        raise AmbiguousPatient()
    if same:
        return same[0], False
    return create_patient(user_id, name), True


def get_patient(user_id, patient_id):
    """Paciente do médico pelo id (cadastro completo) ou None (inclusive se for de outro médico)."""
    with connection() as conn:
        r = conn.execute(f"select {_pcols(conn)} from patients where user_id = %s and id = %s",
                         (user_id, patient_id)).fetchone()
    return _patient(r) if r else None


def device_known(user_id, device):
    """Esta conta já entrou por este aparelho (`device`: o hash do cookie od_dev)?"""
    if not device:
        return False
    with connection() as conn:
        return conn.execute("""select exists(select 1 from login_events
                                             where user_id = %s and event = 'entrou' and device = %s)""",
                            (user_id, device)).fetchone()[0]


def patient_id_exists(patient_id):
    """O id é de algum paciente (de qualquer médico)? Só sim ou não: separa o paciente excluído do de outro médico."""
    with connection() as conn:
        return conn.execute("select 1 from patients where id = %s", (patient_id,)).fetchone() is not None


_PATIENT_FIELDS = ("name", "birth_date", "sex", "cpf", "phone", "allergies", "problems", "medications") + CONTATO


def update_patient(user_id, patient_id, fields):
    """Atualiza campos do cadastro/resumo clínico. Mudou o nome → atualiza também as anotações.
    A de exemplo renomeada continua de exemplo (a marca é a chave, não o nome).
    Retorna o paciente atualizado ou None se não existir."""
    if "name" in fields:                                  # mesmo nome de novo (formulário inteiro): não mexe na chave
        cur_p = get_patient(user_id, patient_id)
        if cur_p and cur_p["name"] == fields["name"]:
            fields = {k: v for k, v in fields.items() if k != "name"}
    if any(k in fields for k in CONTATO):                 # sem a 0021: vazios não mudam nada; preenchido espera a migração
        with connection() as conn:
            if not tem_contato(conn):
                if any(fields.get(k) for k in CONTATO):
                    raise MigracaoPendente("0021_paciente_contato.sql")
                fields = {k: v for k, v in fields.items() if k not in CONTATO}
    sets, vals = [], []
    for k in _PATIENT_FIELDS:
        if k in fields:
            sets.append(f"{k} = %s"); vals.append(fields[k])
    if "name" in fields:
        sets.append("patient_key = case when patient_key = %s then patient_key else %s end")
        vals += [EXAMPLE_KEY, patient_key(fields["name"])]
    if not sets:
        return get_patient(user_id, patient_id)
    with connection() as conn:
        r = conn.execute(f"update patients set {', '.join(sets)}, updated_at = now() "
                         f"where user_id = %s and id = %s returning {_pcols(conn)}",
                         (*vals, user_id, patient_id)).fetchone()
        if r and "name" in fields:                        # r[2]: a chave que ficou (a de exemplo não muda)
            conn.execute("""update clinical_notes set patient_name = %s, patient_key = %s
                            where user_id = %s and patient_id = %s""",
                         (fields["name"], r[2], user_id, patient_id))
        conn.commit()
    return _patient(r) if r else None


def touch_patient(user_id, patient_id):
    """Marca o paciente como usado agora ("Pacientes recentes" na agenda)."""
    with connection() as conn:
        conn.execute("update patients set updated_at = now() where user_id = %s and id = %s",
                     (user_id, patient_id))
        conn.commit()


# O que, na paciente de exemplo, NÃO é do exemplo (foi o médico que gravou: pode ser de um paciente real que caiu
# nela por engano). A regra: o exemplo grava as evoluções e as receitas com as datas fictícias dele, todas anteriores
# à criação da paciente; tudo o que o app grava depois leva a hora do momento, posterior a ela. Então é do médico:
#  - evolução de consulta da agenda (o histórico fictício não tem event_id) ou criada, editada ou finalizada depois da
#    paciente, se tiver texto ou estiver finalizada (a vazia, aberta e não escrita, não guarda nada: sai junto, como
#    nos pacientes reais);
#  - adendo (o exemplo não tem nenhum);
#  - receita de consulta, rascunho ou criada depois da paciente (as fictícias saem emitidas, com a data da consulta
#    fictícia; cancelar uma delas não a torna de verdade);
#  - anexo que não seja o laudo do exemplo (o nome dele e a marca que exemplo.laudo_pdf grava no PDF: vale para a
#    Maria de qualquer época, criada numa transação só ou, antes, em passos);
#  - qualquer gravação.
# Um reparo que complete uma Maria depois precisa gravar com as mesmas datas, senão ela deixa de poder ser excluída.
_DO_MEDICO_NO_EXEMPLO = """
    select exists (select 1 from clinical_notes n where n.user_id = p.user_id and n.patient_id = p.id
                     and (n.content <> '' or n.signed_at is not null)
                     and (n.event_id is not null or greatest(n.created_at, n.updated_at, n.signed_at) >= p.created_at))
        or exists (select 1 from note_addenda a join clinical_notes n on n.id = a.note_id
                     where n.user_id = p.user_id and n.patient_id = p.id)
        or exists (select 1 from receitas x where x.user_id = p.user_id and x.patient_id = p.id
                     and (x.event_id is not null or x.status = 'rascunho' or x.created_at >= p.created_at))
        or exists (select 1 from patient_files f where f.user_id = p.user_id and f.patient_id = p.id
                     and (f.name <> %(laudo)s or position(%(marca)s in f.data) = 0))
        or exists (select 1 from recordings g where g.user_id = p.user_id and g.patient_id = p.id)
    from patients p where p.user_id = %(u)s and p.id = %(p)s"""


def delete_patient(user_id, patient_id):
    """Exclui o cadastro só se não houver prontuário (anotações são registro de saúde e ficam).
    A paciente de exemplo (fictícia) sai com tudo numa transação só, mas só se tudo nela for do exemplo: com qualquer
    coisa que o médico gravou nela (_DO_MEDICO_NO_EXEMPLO) ela fica, como um paciente real. Retorna 'ok', 'has_notes'
    ou 'not_found'."""
    with connection() as conn:
        with conn.cursor() as cur:
            # trava a linha até o fim: receita, anexo, gravação ou evolução nova dela espera, e não some sem ser vista
            cur.execute("select patient_key from patients where user_id = %s and id = %s for update", (user_id, patient_id))
            r = cur.fetchone()
            if not r:
                return "not_found"
            if r[0] == EXAMPLE_KEY:
                cur.execute(_DO_MEDICO_NO_EXEMPLO, {"u": user_id, "p": patient_id, "laudo": EXAMPLE_FILE,
                                                    "marca": EXAMPLE_FILE_MARK})
                if cur.fetchone()[0]:
                    return "has_notes"
                cur.execute("delete from patient_files where user_id = %s and patient_id = %s", (user_id, patient_id))
                cur.execute("delete from clinical_notes where user_id = %s and patient_id = %s", (user_id, patient_id))
                cur.execute("delete from patients where user_id = %s and id = %s", (user_id, patient_id))
                # excluída de propósito: a marca fica (na mesma transação), e ela não volta
                cur.execute("insert into access_log (user_id, action) values (%s, %s)", (user_id, EXAMPLE_DELETED))
                conn.commit()
                return "ok"
            cur.execute("""select 1 from clinical_notes where user_id = %s and (content <> '' or signed_at is not null)
                           and (patient_id = %s or (patient_id is null and patient_key = %s)) limit 1""",
                        (user_id, patient_id, r[0]))
            if cur.fetchone():
                return "has_notes"
            cur.execute("select 1 from patient_files where user_id = %s and patient_id = %s limit 1", (user_id, patient_id))
            if cur.fetchone():                          # exame anexado também é prontuário
                return "has_notes"
            cur.execute("""select 1 from recording_segments s join recordings r on r.id = s.rec_id
                           where r.user_id = %s and r.patient_id = %s limit 1""", (user_id, patient_id))
            if cur.fetchone():                          # transcrição de consulta também (gravação vazia sai junto)
                return "has_notes"
            if tem_audio(conn):                         # e a gravação só com áudio (o texto ainda não chegou)
                cur.execute("""select 1 from recording_audio a join recordings r on r.id = a.rec_id
                               where r.user_id = %s and r.patient_id = %s limit 1""", (user_id, patient_id))
                if cur.fetchone():
                    return "has_notes"
            cur.execute("""select 1 from receitas where user_id = %s and patient_id = %s and status <> 'rascunho'
                           limit 1""", (user_id, patient_id))
            if cur.fetchone():                          # receita emitida também (rascunho sai junto, em cascata)
                return "has_notes"
            cur.execute("delete from clinical_notes where user_id = %s and patient_id = %s", (user_id, patient_id))
            cur.execute("delete from patients where user_id = %s and id = %s", (user_id, patient_id))
        conn.commit()
    return "ok"


_NOTE_COLS = """n.id, n.event_id, n.event_title, n.event_start, n.content, n.updated_at, n.data, n.signed_at,
                coalesce((select json_agg(json_build_object('id', a.id, 'content', a.content, 'created_at', a.created_at)
                                          order by a.created_at)
                          from note_addenda a where a.note_id = n.id), '[]'::json)"""


def _note(r):
    return {"id": r[0], "event_id": r[1], "event_title": r[2],
            "event_start": r[3].isoformat() if r[3] else None, "content": r[4],
            "updated_at": r[5].isoformat() if r[5] else None, "data": r[6],
            "signed_at": r[7].isoformat() if r[7] else None, "addenda": r[8] or []}


def list_notes(user_id, patient_id, pkey):
    """Prontuário do paciente: evoluções ligadas a ele (e antigas, só com o nome, sem vínculo),
    com dados estruturados, finalização e adendos."""
    with connection() as conn:
        rows = conn.execute(
            f"""select {_NOTE_COLS} from clinical_notes n
                where n.user_id = %s and (n.patient_id = %s or (n.patient_id is null and n.patient_key = %s))
                order by coalesce(n.event_start, n.created_at) desc limit 300""",
            (user_id, patient_id, pkey)).fetchall()
    return [_note(r) for r in rows]


def upsert_note(user_id, patient_id, pkey, patient_name, event_id, event_title, event_start, content,
                note_id=None, data=None):
    """Uma evolução por consulta (event_id); sem consulta, cria uma nova (ou atualiza a avulsa
    note_id que está sendo escrita). Evolução finalizada não muda: levanta NoteLocked. A da consulta escrita
    para outro paciente também não (NoteOtherPatient); só uma vazia, ainda não finalizada, passa para este."""
    from psycopg.types.json import Jsonb
    jd = Jsonb(data) if data is not None else None
    with connection() as conn:
        with conn.cursor() as cur:
            if not event_id and note_id:
                cur.execute("select signed_at from clinical_notes where user_id = %s and id = %s and patient_id = %s",
                            (user_id, note_id, patient_id))
                r = cur.fetchone()
                if r and r[0]:
                    raise NoteLocked()
                if r:
                    cur.execute("""update clinical_notes set content = %s, data = %s, updated_at = now()
                                   where user_id = %s and id = %s returning id""", (content, jd, user_id, note_id))
                    nid = cur.fetchone()[0]
                    conn.commit()
                    return nid
            if event_id:
                cur.execute("""select signed_at, patient_id, patient_key, content from clinical_notes
                               where user_id = %s and event_id = %s""", (user_id, event_id))
                r = cur.fetchone()
                if _de_outro_paciente(r, patient_id, pkey):
                    raise NoteOtherPatient()
                if r and r[0]:
                    raise NoteLocked()
                cur.execute(   # o "where" repete as duas regras: vale mesmo se a evolução mudou entre a checagem e aqui
                    """insert into clinical_notes
                         (user_id, patient_id, patient_key, patient_name, event_id, event_title, event_start, content, data)
                       values (%s,%s,%s,%s,%s,%s,%s,%s,%s)
                       on conflict (user_id, event_id) where event_id is not null do update set
                         content = excluded.content, data = excluded.data, patient_id = excluded.patient_id,
                         patient_key = excluded.patient_key, patient_name = excluded.patient_name,
                         event_title = excluded.event_title, event_start = excluded.event_start,
                         updated_at = now()
                       where clinical_notes.signed_at is null
                         and (clinical_notes.content = '' or clinical_notes.patient_id = excluded.patient_id
                              or (clinical_notes.patient_id is null and clinical_notes.patient_key = excluded.patient_key))
                       returning id""",
                    (user_id, patient_id, pkey, patient_name, event_id, event_title, event_start, content, jd))
            else:
                cur.execute(
                    """insert into clinical_notes (user_id, patient_id, patient_key, patient_name, content, data)
                       values (%s,%s,%s,%s,%s,%s) returning id""",
                    (user_id, patient_id, pkey, patient_name, content, jd))
            r = cur.fetchone()
            if not r:                                   # finalizada entre a checagem e o update
                conn.rollback()
                raise NoteLocked()
            nid = r[0]
        conn.commit()
    return nid


def _de_outro_paciente(r, patient_id, pkey):
    """r = (signed_at, patient_id, patient_key, content) da evolução da consulta: escrita ou finalizada para outro
    paciente. A vazia, ainda não finalizada, não conta (passa para quem salvar)."""
    return bool(r) and bool(r[0] or r[3]) and not (r[1] == patient_id if r[1] is not None else r[2] == pkey)


def event_note_other_patient(user_id, event_id, patient_id, pkey):
    """A consulta da agenda já tem evolução de outro paciente (o paciente do evento foi trocado)? A mesma regra do
    NoteOtherPatient: a gravação também não entra nela."""
    if not event_id:
        return False
    with connection() as conn:
        r = conn.execute("""select signed_at, patient_id, patient_key, content from clinical_notes
                            where user_id = %s and event_id = %s""", (user_id, event_id)).fetchone()
    return _de_outro_paciente(r, patient_id, pkey)


def get_note(user_id, note_id):
    with connection() as conn:
        r = conn.execute(f"select {_NOTE_COLS}, n.patient_id from clinical_notes n where n.user_id = %s and n.id = %s",
                         (user_id, note_id)).fetchone()
    if not r:
        return None
    n = _note(r); n["patient_id"] = r[9]
    return n


def update_note(user_id, note_id, content, data=None):
    """Edita uma evolução ainda não finalizada (pelo id). False se finalizada, None se não existe."""
    from psycopg.types.json import Jsonb
    with connection() as conn:
        r = conn.execute("select signed_at from clinical_notes where user_id = %s and id = %s",
                         (user_id, note_id)).fetchone()
        if not r:
            return None
        if r[0]:
            return False
        conn.execute("""update clinical_notes set content = %s, data = %s, updated_at = now()
                        where user_id = %s and id = %s and signed_at is null""",
                     (content, Jsonb(data) if data is not None else None, user_id, note_id))
        conn.commit()
    return True


def delete_draft_note(user_id, note_id):
    """Apaga uma evolução ainda não finalizada (rascunho), pedido do médico (28/12). A finalizada nunca é apagada (registro
    imutável: só adendos). None se não existe, False se finalizada, o patient_id se apagou. Receitas, gravações, anexos e o
    registro de acessos que apontavam para ela ficam (on delete set null)."""
    with connection() as conn:
        r = conn.execute("select signed_at, patient_id from clinical_notes where user_id = %s and id = %s",
                         (user_id, note_id)).fetchone()
        if not r:
            return None
        if r[0]:
            return False
        x = conn.execute("delete from clinical_notes where user_id = %s and id = %s and signed_at is null returning id",
                         (user_id, note_id)).fetchone()
        conn.commit()
    return (r[1] or 0) if x else False


def finalize_note(user_id, note_id, timing=None):
    """Finaliza (assina) a evolução: a partir daí só adendos. Devolve signed_at (ISO) ou None.
    timing: só números do tempo de documentação (sem conteúdo), gravados na primeira finalização."""
    from psycopg.types.json import Jsonb
    with connection() as conn:
        r = conn.execute("""update clinical_notes set signed_at = coalesce(signed_at, now()),
                                   data = case when signed_at is null and %s::jsonb is not null
                                               then coalesce(data, '{}'::jsonb) || jsonb_build_object('timing', %s::jsonb)
                                               else data end
                            where user_id = %s and id = %s and (content ~ '\\S' or signed_at is not null)   -- algo visível (não só espaços/quebras)
                            returning signed_at""",
                         (Jsonb(timing) if timing else None, Jsonb(timing) if timing else None, user_id, note_id)).fetchone()
        conn.commit()
    return r[0].isoformat() if r else None


def add_addendum(user_id, note_id, content):
    """Adendo a uma evolução finalizada. Devolve o adendo ou None (nota inexistente/não finalizada)."""
    with connection() as conn:
        ok = conn.execute("select 1 from clinical_notes where user_id = %s and id = %s and signed_at is not null",
                          (user_id, note_id)).fetchone()
        if not ok:
            return None
        r = conn.execute("""insert into note_addenda (note_id, user_id, content) values (%s,%s,%s)
                            returning id, content, created_at""", (note_id, user_id, content)).fetchone()
        conn.commit()
    return {"id": r[0], "content": r[1], "created_at": r[2].isoformat()}


def notes_by_event(user_id, event_ids):
    """Situação da evolução de cada consulta: {event_id: {note_id, signed_at, has_content}}."""
    if not event_ids:
        return {}
    with connection() as conn:
        rows = conn.execute("""select event_id, id, signed_at, content <> '' from clinical_notes
                               where user_id = %s and event_id = any(%s)""", (user_id, list(event_ids))).fetchall()
    return {r[0]: {"note_id": r[1], "signed_at": r[2].isoformat() if r[2] else None, "has_content": r[3]}
            for r in rows}


def add_example_notes(user_id, patient_id, pkey, patient_name, rows):
    """Histórico da paciente de exemplo: rows = (título, início, texto, dados, finalizada_em, atualizada_em).
    Devolve os ids, na mesma ordem."""
    from psycopg.types.json import Jsonb
    with connection() as conn:
        with conn.cursor() as cur:
            ids = []
            for title, start, content, data, signed_at, updated_at in rows:
                cur.execute("""insert into clinical_notes (user_id, patient_id, patient_key, patient_name, event_title,
                                 event_start, content, data, signed_at, created_at, updated_at)
                               values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) returning id""",
                            (user_id, patient_id, pkey, patient_name, title, start, content, Jsonb(data), signed_at,
                             updated_at, updated_at))
                ids.append(cur.fetchone()[0])
        conn.commit()
    return ids


def create_example_patient(user_id, name, birth_date, sex, cadastro, notes, receitas, arquivo):
    """Cria a paciente de exemplo inteira numa transação só: ou ela sai completa, ou nada fica no banco (antes,
    cada passo gravava sozinho e uma falha no meio deixava uma paciente pela metade, sem nada que a refizesse).
    O essencial é o cadastro e as evoluções; as receitas e o laudo em PDF são extras — se um deles falhar (tabela
    que ainda não existe, limite do banco), ele fica de fora e a paciente sai mesmo assim.
    notes = (título, início, texto, dados, finalizada_em, atualizada_em); receitas = (índice da evolução em notes,
    emitida_em, itens); arquivo = (nome, mime, bytes) ou None. Devolve o id, ou None se a conta já tem a de exemplo
    ou o médico a excluiu (duas confirmações ao mesmo tempo não criam duas: a linha do médico fica travada até o fim)."""
    from psycopg.types.json import Jsonb
    with connection() as conn:
        with conn.cursor() as cur:
            cur.execute("select 1 from users where id = %s for update", (user_id,))
            cur.execute(f"""select exists (select 1 from patients where user_id = %(u)s and patient_key = %(k)s)
                                or exists ({_EXAMPLE_DELETED_SQL})""", {"u": user_id, "k": EXAMPLE_KEY, "a": EXAMPLE_DELETED})
            if cur.fetchone()[0]:
                conn.rollback()
                return None
            cur.execute("""insert into patients (user_id, patient_key, name, birth_date, sex, allergies, problems, medications)
                           values (%s,%s,%s,%s,%s,%s,%s,%s) returning id""",
                        (user_id, EXAMPLE_KEY, name, birth_date, sex, cadastro.get("allergies"), cadastro.get("problems"),
                         cadastro.get("medications")))
            pid = cur.fetchone()[0]
            ids = []
            for title, start, content, data, signed_at, updated_at in notes:
                cur.execute("""insert into clinical_notes (user_id, patient_id, patient_key, patient_name, event_title,
                                 event_start, content, data, signed_at, created_at, updated_at)
                               values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) returning id""",
                            (user_id, pid, EXAMPLE_KEY, name, title, start, content, Jsonb(data), signed_at,
                             updated_at, updated_at))
                ids.append(cur.fetchone()[0])
            try:
                with conn.transaction():                      # ponto de retorno: falhou, só as receitas ficam de fora
                    for i, emitida_em, itens in receitas:
                        cur.execute("""insert into receitas (user_id, patient_id, note_id, tipo, status, itens, emitida_em,
                                         created_at, updated_at)
                                       values (%s,%s,%s,'simples','emitida',%s,%s,%s,%s)""",
                                    (user_id, pid, ids[i], Jsonb(itens), emitida_em, emitida_em, emitida_em))
            except Exception as e:  # noqa: BLE001
                print("[exemplo] receitas de exemplo ficaram de fora:", str(e)[:200], flush=True)
            if arquivo:
                try:
                    with conn.transaction():                  # idem para o laudo em PDF
                        cur.execute("""insert into patient_files (user_id, patient_id, name, mime, size, data)
                                       values (%s,%s,%s,%s,%s,%s)""",
                                    (user_id, pid, arquivo[0], arquivo[1], len(arquivo[2]), arquivo[2]))
                except Exception as e:  # noqa: BLE001
                    print("[exemplo] laudo de exemplo ficou de fora:", str(e)[:200], flush=True)
        conn.commit()
    return pid


def complete_example_patient(user_id, patient_id, itens, laudo):
    """Completa a de exemplo que ficou sem as receitas ou sem o laudo em PDF (criada antes deles, ou o extra falhou na
    criação): grava só o que falta, e só se tudo nela ainda é do exemplo (_DO_MEDICO_NO_EXEMPLO). As receitas levam a
    data da consulta fictícia (anterior à paciente), então ela continua podendo ser excluída.
    itens[i] = itens da receita da i-ésima consulta, da mais antiga para a mais nova (só com as consultas fictícias
    inteiras); laudo(início da consulta mais recente) = (nome, mime, bytes). Devolve (receitas gravadas, gravou o laudo)."""
    from psycopg.types.json import Jsonb
    with connection() as conn:
        with conn.cursor() as cur:
            # trava a linha como delete_patient: excluir e completar não correm juntos
            cur.execute("select 1 from patients where user_id = %s and id = %s and patient_key = %s for update",
                        (user_id, patient_id, EXAMPLE_KEY))
            if not cur.fetchone():
                return 0, False
            cur.execute(_DO_MEDICO_NO_EXEMPLO, {"u": user_id, "p": patient_id, "laudo": EXAMPLE_FILE, "marca": EXAMPLE_FILE_MARK})
            if cur.fetchone()[0]:
                return 0, False                           # o médico já gravou nela: fica como está
            cur.execute("""select id, event_start, signed_at from clinical_notes where user_id = %s and patient_id = %s
                           and signed_at is not null and event_start is not null order by event_start, id""",
                        (user_id, patient_id))
            cs = cur.fetchall()
            # anexo excluído pelo médico (pode ter sido o laudo): o laudo não volta
            cur.execute("""select exists (select 1 from receitas where user_id = %(u)s and patient_id = %(p)s),
                                  exists (select 1 from patient_files where user_id = %(u)s and patient_id = %(p)s
                                            and name = %(f)s)
                               or exists (select 1 from access_log where user_id = %(u)s and patient_id = %(p)s
                                            and action = 'file_delete')""",
                        {"u": user_id, "p": patient_id, "f": EXAMPLE_FILE})
            tem_rx, tem_laudo = cur.fetchone()
            n = 0
            if not tem_rx and len(cs) == len(itens):
                for (nid, _, emitida_em), it in zip(cs, itens):
                    cur.execute("""insert into receitas (user_id, patient_id, note_id, tipo, status, itens, emitida_em,
                                     created_at, updated_at)
                                   values (%s,%s,%s,'simples','emitida',%s,%s,%s,%s)""",
                                (user_id, patient_id, nid, Jsonb(it), emitida_em, emitida_em, emitida_em))
                n = len(cs)
            pdf = not tem_laudo and bool(cs)
            if pdf:
                nome, mime, data = laudo(cs[-1][1])
                cur.execute("""insert into patient_files (user_id, patient_id, name, mime, size, data)
                               values (%s,%s,%s,%s,%s,%s)""", (user_id, patient_id, nome, mime, len(data), data))
        conn.commit()
    return n, pdf


# --- exames anexados (PDF/imagem), sempre filtrados pelo médico ---
def add_file(user_id, patient_id, name, mime, data):
    with connection() as conn:
        r = conn.execute("""insert into patient_files (user_id, patient_id, name, mime, size, data)
                            values (%s,%s,%s,%s,%s,%s) returning id, created_at""",
                         (user_id, patient_id, name, mime, len(data), data)).fetchone()
        conn.commit()
    return {"id": r[0], "name": name, "mime": mime, "size": len(data), "created_at": r[1].isoformat()}


def list_files(user_id, patient_id):
    with connection() as conn:
        rows = conn.execute("""select id, name, mime, size, created_at from patient_files
                               where user_id = %s and patient_id = %s order by created_at desc""",
                            (user_id, patient_id)).fetchall()
    return [{"id": r[0], "name": r[1], "mime": r[2], "size": r[3], "created_at": r[4].isoformat()} for r in rows]


def get_file(user_id, file_id):
    with connection() as conn:
        r = conn.execute("select patient_id, name, mime, data from patient_files where user_id = %s and id = %s",
                         (user_id, file_id)).fetchone()
    return {"patient_id": r[0], "name": r[1], "mime": r[2], "data": bytes(r[3])} if r else None


# --- receitas (aba Prescrições): rascunho → emitida (não muda mais) → cancelada (com motivo); sempre do médico ---
_RX_COLS = ("id, patient_id, note_id, event_id, tipo, status, itens, emitida_em, cancelada_em, motivo_cancelamento, "
            "created_at, updated_at, orientacoes")


def _receita(r):
    iso = lambda d: d.isoformat() if d else None  # noqa: E731
    return {"id": str(r[0]), "patient_id": r[1], "note_id": r[2], "event_id": r[3], "tipo": r[4], "status": r[5],
            "itens": r[6] or [], "emitida_em": iso(r[7]), "cancelada_em": iso(r[8]), "motivo_cancelamento": r[9],
            "created_at": iso(r[10]), "updated_at": iso(r[11]), "orientacoes": r[12] or ""}


def list_receitas(user_id, patient_id):
    """Receitas do paciente, da mais nova para a mais velha (rascunhos, emitidas e canceladas)."""
    with connection() as conn:
        rows = conn.execute(f"""select {_RX_COLS} from receitas where user_id = %s and patient_id = %s
                                order by coalesce(emitida_em, created_at) desc limit 300""", (user_id, patient_id)).fetchall()
    return [_receita(r) for r in rows]


RX_BUSCA_LIDAS = 2000          # busca da aba Receitas: lê as mais recentes do médico até este teto e filtra aqui


def _rx_remedio(nome, dose):
    """"Losartana 50 mg": o nome do item e a dose, quando há."""
    nome, dose = str(nome or "").strip(), str(dose or "").strip()
    return f"{nome} {dose}" if dose else nome


_RX_PRAZO = re.compile(r"(\d{1,3})\s*(dias?|semanas?|m[eê]s(?:es)?)\b", re.I)


def _rx_duracao(itens):
    """Duração do tratamento (tela Prescrições), dos itens (continuo, posologia): quantos são de uso contínuo, quantos
    não, e o prazo dos que não são, lido da posologia ("por 7 dias", "2 semanas", "1 mês"; o maior, em dias; None sem)."""
    cont = sum(1 for c, _ in itens if c)
    dias = []
    for c, po in itens:
        for n, u in ([] if c else _RX_PRAZO.findall(str(po or ""))):
            n, u = int(n), u.lower()
            dias.append(n * 7 if u.startswith("semana") else n * 30 if u.startswith("m") else n)
    return {"continuos": cont, "temporarios": len(itens) - cont, "dias": max(dias) if dias else None}


def search_receitas(user_id, q, limit):
    """Busca global (aba Receitas): receitas do médico em que q está no nome do paciente ou no nome de um remédio,
    da mais nova para a mais velha. A comparação é aqui, com patient_key (sem acento nem maiúscula; % e _ são letras
    como as outras; a de exemplo é achada pelo nome, nunca pela chave " exemplo"). q vazio: as mais recentes. O rascunho
    sem remédio não entra; emitidas e canceladas entram. Cada uma: id, paciente (e o CPF dele, para a tela Prescrições),
    tipo, status, data, os remédios e a duração do tratamento (_rx_duracao)."""
    k = patient_key(q)
    with connection() as conn:
        rows = conn.execute("""select x.id, x.patient_id, p.name, x.tipo, x.status, coalesce(x.emitida_em, x.created_at),
                                      (select jsonb_agg(jsonb_build_array(i.v ->> 'nome', i.v ->> 'dose', i.v -> 'continuo', i.v ->> 'posologia') order by i.n)
                                         from jsonb_array_elements(x.itens) with ordinality i(v, n)),
                                      p.cpf
                               from receitas x
                               join patients p on p.id = x.patient_id and p.user_id = x.user_id
                               where x.user_id = %s and (x.status <> 'rascunho' or x.itens <> '[]'::jsonb)
                               order by coalesce(x.emitida_em, x.created_at) desc limit %s""",
                            (user_id, RX_BUSCA_LIDAS if k else limit)).fetchall()
    out = []
    for rid, pid, nome, tipo, status, quando, itens, cpf in rows:
        itens = [(n, d, c is True, po) for n, d, c, po in itens or [] if str(n or "").strip()]
        if k and k not in patient_key(nome) and not any(k in patient_key(n) for n, *_ in itens):
            continue
        out.append({"id": str(rid), "patient_id": pid, "patient": nome, "cpf": cpf or None, "tipo": tipo, "status": status,
                    "data": quando.isoformat(), "remedios": [_rx_remedio(n, d) for n, d, *_ in itens],
                    "duracao": _rx_duracao([(c, po) for *_, c, po in itens])})
        if len(out) >= limit:
            break
    return out


def get_receita(user_id, receita_id):
    with connection() as conn:
        r = conn.execute(f"select {_RX_COLS} from receitas where user_id = %s and id = %s", (user_id, receita_id)).fetchone()
    return _receita(r) if r else None


def create_receita(user_id, patient_id, itens, tipo="simples", note_id=None, event_id=None, orientacoes=""):
    from psycopg.types.json import Jsonb
    with connection() as conn:
        r = conn.execute(f"""insert into receitas (user_id, patient_id, note_id, event_id, tipo, itens, orientacoes)
                             values (%s,%s,%s,%s,%s,%s,%s) returning {_RX_COLS}""",
                         (user_id, patient_id, note_id, event_id, tipo, Jsonb(itens), orientacoes or "")).fetchone()
        conn.commit()
    return _receita(r)


def update_receita(user_id, receita_id, itens, orientacoes=None):
    """Só o rascunho muda (orientações None = ficam como estão). None se não existe, é de outro médico ou já foi emitida."""
    from psycopg.types.json import Jsonb
    with connection() as conn:
        r = conn.execute(f"""update receitas set itens = %s, orientacoes = coalesce(%s, orientacoes), updated_at = now()
                             where user_id = %s and id = %s and status = 'rascunho' returning {_RX_COLS}""",
                         (Jsonb(itens), orientacoes, user_id, receita_id)).fetchone()
        conn.commit()
    return _receita(r) if r else None


def delete_receita(user_id, receita_id):
    """Só o rascunho sai de verdade (a emitida se cancela). Devolve o patient_id ou None."""
    with connection() as conn:
        r = conn.execute("""delete from receitas where user_id = %s and id = %s and status = 'rascunho'
                            returning patient_id""", (user_id, receita_id)).fetchone()
        conn.commit()
    return r[0] if r else None


def emit_receita(user_id, receita_id, grupos, orientacoes=None, note_id=None, resto=None):
    """Emite o rascunho já conferido. grupos = [(tipo, itens)]: o primeiro fica nesta receita; os outros (controle
    especial, antimicrobiano) viram receitas próprias da mesma consulta, emitidas juntas, com as mesmas orientações.
    note_id: a evolução avulsa escrita depois do rascunho; só o rascunho sem consulta passa a ser dela (e só evolução
    deste médico e paciente). resto: os itens que ficam (a outra aba, Simples | Controlada), num rascunho novo da mesma
    consulta e com as mesmas orientações. Tudo ou nada. Devolve a lista de receitas emitidas (e, por último, o rascunho
    do resto, se houver) ou None (não é rascunho deste médico)."""
    from psycopg.types.json import Jsonb
    with connection() as conn:
        with conn.cursor() as cur:
            cur.execute(f"""update receitas set tipo = %s, itens = %s, orientacoes = coalesce(%s, orientacoes), status = 'emitida',
                            note_id = coalesce(note_id, (select n.id from clinical_notes n where n.id = %s and receitas.event_id is null
                                                         and n.user_id = receitas.user_id and n.patient_id = receitas.patient_id)),
                            emitida_em = now(), updated_at = now()
                            where user_id = %s and id = %s and status = 'rascunho' returning {_RX_COLS}""",
                        (grupos[0][0], Jsonb(grupos[0][1]), orientacoes, note_id, user_id, receita_id))
            r = cur.fetchone()
            if not r:
                return None
            out = [_receita(r)]
            for tipo, itens in grupos[1:]:
                cur.execute(f"""insert into receitas (user_id, patient_id, note_id, event_id, tipo, itens, orientacoes, status, emitida_em)
                                values (%s,%s,%s,%s,%s,%s,%s,'emitida',now()) returning {_RX_COLS}""",
                            (user_id, r[1], r[2], r[3], tipo, Jsonb(itens), r[12] or ""))
                out.append(_receita(cur.fetchone()))
            if resto:
                cur.execute(f"""insert into receitas (user_id, patient_id, note_id, event_id, tipo, itens, orientacoes, status)
                                values (%s,%s,%s,%s,'simples',%s,%s,'rascunho') returning {_RX_COLS}""",
                            (user_id, r[1], r[2], r[3], Jsonb(resto), r[12] or ""))
                out.append(_receita(cur.fetchone()))
        conn.commit()
    return out


def rx_link_orphans(user_id, patient_id, receita_ids, note_id):
    """A evolução avulsa acabou de ser salva: a receita desta consulta feita antes dela (rascunho ou já emitida), ainda
    sem consulta, passa a ser dela (card do Histórico e PDF). Só evolução deste médico e paciente. Devolve os ids ligados."""
    ids = [str(x) for x in receita_ids or ()][:20]
    if note_id is None or not ids:
        return []
    with connection() as conn:
        rows = conn.execute("""update receitas x set note_id = %s
                               where x.user_id = %s and x.patient_id = %s and x.id::text = any(%s::text[])
                                 and x.note_id is null and x.event_id is null
                                 and exists (select 1 from clinical_notes n where n.id = %s and n.user_id = %s and n.patient_id = %s)
                               returning x.id""", (note_id, user_id, patient_id, ids, note_id, user_id, patient_id)).fetchall()
        conn.commit()
    return [str(r[0]) for r in rows]


def cancel_receita(user_id, receita_id, motivo):
    """Cancela uma receita emitida (fica no prontuário com o motivo e a hora). None se não for emitida deste médico."""
    with connection() as conn:
        r = conn.execute(f"""update receitas set status = 'cancelada', cancelada_em = now(), motivo_cancelamento = %s,
                             updated_at = now() where user_id = %s and id = %s and status = 'emitida' returning {_RX_COLS}""",
                         (motivo, user_id, receita_id)).fetchone()
        conn.commit()
    return _receita(r) if r else None


def add_example_receitas(user_id, patient_id, rows):
    """Receitas da paciente de exemplo, já emitidas: rows = (note_id, emitida_em, itens)."""
    from psycopg.types.json import Jsonb
    with connection() as conn:
        with conn.cursor() as cur:
            for note_id, emitida_em, itens in rows:
                cur.execute("""insert into receitas (user_id, patient_id, note_id, tipo, status, itens, emitida_em, created_at, updated_at)
                               values (%s,%s,%s,'simples','emitida',%s,%s,%s,%s)""",
                            (user_id, patient_id, note_id, Jsonb(itens), emitida_em, emitida_em, emitida_em))
        conn.commit()


# --- dados do médico para a receita (Configurações) ---
MEDICO_CAMPOS = ("name", "crm", "crm_uf", "especialidade", "consultorio_endereco", "consultorio_telefone", "receita_papel")


def get_medico(user_id):
    with connection() as conn:
        r = conn.execute(f"select {', '.join(MEDICO_CAMPOS)} from users where id = %s", (user_id,)).fetchone()
    return dict(zip(MEDICO_CAMPOS, r)) if r else None


def update_medico(user_id, campos):
    """Atualiza só os campos conhecidos (o servidor já limpou e limitou os valores)."""
    campos = {k: v for k, v in campos.items() if k in MEDICO_CAMPOS}
    if not campos:
        return get_medico(user_id)
    sets = ", ".join(f"{k} = %s" for k in campos)
    with connection() as conn:
        conn.execute(f"update users set {sets} where id = %s", (*campos.values(), user_id))
        conn.commit()
    return get_medico(user_id)


# --- conferência do CRM (cadastro de médicos; página de cadastros dos administradores) ---

def crm_in_use(crm, uf):
    """Outra conta (que não foi recusada nem excluída) já tem este CRM/UF? Inclui as contas antigas, que o puseram em
    Configurações."""
    with connection() as conn:
        r = conn.execute(f"""select exists(select 1 from users where crm = %s and crm_uf = %s
                                           and coalesce(crm_status, '') <> 'recusado'{_viva(conn)})""", (crm, uf)).fetchone()
    return bool(r[0])


def pending_doctors(limit=200):
    """Cadastros esperando a aprovação à mão, os mais antigos primeiro: id, nome, e-mail, CRM/UF, quando pediu e quantas
    outras contas têm o mesmo CRM/UF (sinal de alerta)."""
    with connection() as conn:
        rows = conn.execute(
            f"""select u.id, u.name, u.crm, u.crm_uf, coalesce(u.crm_pedido_em, u.created_at), u.crm_situacao,
                      (select count(*) from users o where o.id <> u.id and o.crm = u.crm and o.crm_uf = u.crm_uf
                                                    and coalesce(o.crm_status, '') <> 'recusado'{_viva(conn, "o.")}), u.email
               from users u where u.crm_status = 'pendente'{_viva(conn, "u.")}
               order by coalesce(u.crm_pedido_em, u.created_at) limit %s""", (limit,)).fetchall()
    return [{"id": str(r[0]), "name": r[1], "email": r[7], "crm": r[2], "crm_uf": r[3],
             "pedido_em": r[4].isoformat() if r[4] else None, "situacao": r[5], "outras_contas": int(r[6] or 0)}
            for r in rows]


def manual_doctors(janela_s, limit=200):
    """Contas aprovadas à mão que ainda não confirmaram o CPF e o nascimento no CFM (nem foram liberadas sem confirmar),
    as aprovadas há mais tempo primeiro: id, nome, e-mail, CRM/UF, quando foi aprovada e quantas confirmações não
    bateram nos últimos `janela_s` segundos (o contador `conf:<id>` de cfm_tentativas, limpo depois de 2 dias).
    Devolve (lista, a migração 0019 já foi aplicada?): sem ela a lista sai igual, mas ninguém pode ser liberado."""
    with connection() as conn:
        disp = tem_dispensa(conn)
        rows = conn.execute(
            f"""select u.id, u.name, u.email, u.crm, u.crm_uf, u.crm_verificado_em,
                       (select count(*) from cfm_tentativas t where t.chave = 'conf:' || u.id::text
                                                             and t.created_at > now() - %s * interval '1 second')
                from users u where u.crm_status = 'verificado' and u.crm_fonte = 'manual'{_viva(conn, "u.")}
                {"and u.crm_dispensado_em is null" if disp else ""}
                order by u.crm_verificado_em nulls first limit %s""", (float(janela_s), limit)).fetchall()
    return [{"id": str(r[0]), "name": r[1], "email": r[2], "crm": r[3], "crm_uf": r[4],
             "aprovado_em": r[5].isoformat() if r[5] else None, "falhas": int(r[6] or 0)} for r in rows], disp


class MigracaoPendente(RuntimeError):
    """A coluna que a operação precisa ainda não existe no banco (migração não aplicada)."""


def crm_dispensa(user_id):
    """Libera uma conta aprovada à mão sem a confirmação no CFM (o Validar insiste em "false" e o médico ficou preso):
    ela nunca mais é pedida a confirmar, e as sessões abertas deixam de ser barradas. Só muda conta aprovada à mão
    (verificado + manual); de novo na mesma conta não muda nada (fica a data da primeira liberação). Devolve
    {id, email, name} ou None (não é conta aprovada à mão: pendente, recusada, conferida no CFM, antiga ou inexistente).
    Sem a migração 0019: MigracaoPendente."""
    with connection() as conn:
        if not tem_dispensa(conn):
            raise MigracaoPendente("0019_crm_dispensado.sql")
        r = conn.execute(
            f"""update users set crm_dispensado_em = coalesce(crm_dispensado_em, now())
               where id = %s and crm_status = 'verificado' and crm_fonte = 'manual'{_viva(conn)} returning id, email, name""",
            (user_id,)).fetchone()
        conn.commit()
    return {"id": str(r[0]), "email": r[1], "name": r[2]} if r else None


def decide_crm(user_id, aprovado):
    """Aprovação (ou recusa) à mão de um cadastro pendente: só muda se a conta ainda está pendente (dois cliques ou dois
    administradores juntos não decidem duas vezes). Devolve {id, email, name} ou None."""
    with connection() as conn:
        r = conn.execute(
            f"""update users set crm_status = %s, crm_fonte = 'manual',
                                crm_verificado_em = case when %s then now() else crm_verificado_em end
               where id = %s and crm_status = 'pendente'{_viva(conn)} returning id, email, name""",
            ("verificado" if aprovado else "recusado", bool(aprovado), user_id)).fetchone()
        conn.commit()
    return {"id": str(r[0]), "email": r[1], "name": r[2]} if r else None


def cfm_tentativa_usa(chave, maximo, janela_s):
    """Conta uma conferência no CFM para `chave` (ex.: 'crm:SP:123456') se ainda cabe no limite — no máximo `maximo` em
    `janela_s` segundos, somando todos os processos. True: pode chamar o CFM (e já ficou contada); False: passou."""
    with connection() as conn:
        conn.execute("select pg_advisory_xact_lock(hashtextextended(%s, 0))", ("cfm_tentativas:" + str(chave),))
        n = conn.execute("""select count(*) from cfm_tentativas
                            where chave = %s and created_at > now() - %s * interval '1 second'""",
                         (str(chave), float(janela_s))).fetchone()[0]
        if n >= maximo:
            conn.commit()
            return False
        conn.execute("insert into cfm_tentativas (chave) values (%s)", (str(chave),))
        conn.commit()
    return True


def cfm_tentativas(chave, janela_s):
    """Quantas vezes `chave` foi contada nos últimos `janela_s` segundos."""
    with connection() as conn:
        return int(conn.execute("""select count(*) from cfm_tentativas
                                   where chave = %s and created_at > now() - %s * interval '1 second'""",
                                (str(chave), float(janela_s))).fetchone()[0])


def cfm_tentativa_registra(chave):
    with connection() as conn:
        conn.execute("insert into cfm_tentativas (chave) values (%s)", (str(chave),))
        conn.commit()


def crm_confirmed(user_id):
    """Conta aprovada à mão confirmou o CPF e a data de nascimento no CFM (Validar): a fonte passa a ser o CFM."""
    with connection() as conn:
        r = conn.execute(
            f"""update users set crm_fonte = 'cfm', crm_verificado_em = now()
               where id = %s and crm_status = 'verificado' and crm_fonte = 'manual'{_viva(conn)} returning id""",
            (user_id,)).fetchone()
        conn.commit()
    return bool(r)


def delete_file(user_id, file_id):
    """Apaga o anexo (ex.: arquivo errado ou de outro paciente). Devolve o patient_id ou None."""
    with connection() as conn:
        r = conn.execute("delete from patient_files where user_id = %s and id = %s returning patient_id",
                         (user_id, file_id)).fetchone()
        conn.commit()
    return r[0] if r else None


# --- gravação da consulta: o texto de cada trecho (prontuário) e, com a migração 0022, o áudio original (1 ano) ---
_AUDIO = {"ok": None, "t": 0.0}


def tem_audio(conn):
    """A migração 0022 (recording_audio: o áudio da gravação, 1 ano) já foi aplicada? Sem ela a gravação segue só com o
    texto: o envio do áudio espera (MigracaoPendente → 503, a página tenta de novo), o player usa a voz do computador e
    a limpeza, a exclusão da conta e a do paciente não citam a tabela. Guardado como tem_dispensa."""
    if _AUDIO["ok"] or (_AUDIO["ok"] is False and time.monotonic() - _AUDIO["t"] < DISPENSA_RECHECA_S):
        return _AUDIO["ok"]
    ok = bool(conn.execute("select to_regclass('public.recording_audio') is not null").fetchone()[0])
    _AUDIO.update(ok=ok, t=time.monotonic())
    return ok


_FALAS = {"ok": None, "t": 0.0}
FALA_Q = ("m", "p", "a")                              # médico, paciente, acompanhante (docs/falante-contrato.md)


def tem_falas(conn):
    """A migração 0023 (recording_segments.falas: quem fala em cada fala) já foi aplicada? Sem ela os trechos seguem sem
    rótulo: nada é gravado nem lido da coluna e a troca do rótulo à mão espera (MigracaoPendente → 503). Guardado como
    tem_audio."""
    if _FALAS["ok"] or (_FALAS["ok"] is False and time.monotonic() - _FALAS["t"] < DISPENSA_RECHECA_S):
        return _FALAS["ok"]
    ok = bool(conn.execute("""select 1 from information_schema.columns where table_schema = 'public'
                              and table_name = 'recording_segments' and column_name = 'falas'""").fetchone())
    _FALAS.update(ok=ok, t=time.monotonic())
    return ok


_SEM_PAC = {"ok": None, "t": 0.0}
_MIG_SEM_PAC = "0024_gravacao_sem_paciente.sql"


def tem_sem_paciente(conn):
    """A migração 0024 (recordings.patient_id pode ser nulo + recordings.sem_paciente) já foi aplicada? Sem ela a
    gravação sem paciente (tela Nova consulta) espera (MigracaoPendente → 503) e todo o resto segue como antes. Guardado
    como tem_audio."""
    if _SEM_PAC["ok"] or (_SEM_PAC["ok"] is False and time.monotonic() - _SEM_PAC["t"] < DISPENSA_RECHECA_S):
        return _SEM_PAC["ok"]
    ok = bool(conn.execute("""select 1 from information_schema.columns where table_schema = 'public'
                              and table_name = 'recordings' and column_name = 'sem_paciente'""").fetchone())
    _SEM_PAC.update(ok=ok, t=time.monotonic())
    return ok


def sem_paciente_pronto():
    """A gravação sem paciente já pode ser usada (a 0024 foi aplicada)?"""
    with connection() as conn:
        return tem_sem_paciente(conn)


def rec_info(user_id, rec_id):
    """A gravação rec_id DESTE médico: {patient_id (None = ainda sem paciente), sem_paciente (começou sem paciente)} ou
    None (não existe ou é de outro médico). Sem a 0024: sem_paciente sempre False."""
    with connection() as conn:
        sp = "sem_paciente" if tem_sem_paciente(conn) else "false"
        r = conn.execute(f"select patient_id, {sp} from recordings where id = %s and user_id = %s",
                         (rec_id, user_id)).fetchone()
    return {"patient_id": r[0], "sem_paciente": bool(r[1])} if r else None


def _ligar(conn, user_id, patient_id, rec_ids, note_id, trocar=False):
    """A regra (única) de ligar gravação e evolução: só evolução deste médico e deste paciente (id inexistente ou de
    outro é ignorado); sem trocar, só a gravação que ainda não tem evolução ganha esta — a que já tem fica com a dela.
    trocar=True: a evolução que a gravação gerou (data.scribe.rec_ids) passa a ser a dela."""
    ids = [str(x) for x in rec_ids or ()][:20]
    if note_id is None or not ids or not conn.execute(
            "select 1 from clinical_notes where id = %s and user_id = %s and patient_id = %s",
            (note_id, user_id, patient_id)).fetchone():
        return
    conn.execute("update recordings set note_id = %s where user_id = %s and patient_id = %s and id::text = any(%s::text[])"
                 + ("" if trocar else " and note_id is null"), (note_id, user_id, patient_id, ids))


def rec_open(user_id, patient_id, rec_id, event_id=None, note_id=None, consent_at=None):
    """Garante a gravação rec_id deste médico e paciente. Devolve False se o id já é de outro médico ou
    paciente (não mistura); se existe ou foi criada, o que está guardado: {patient_id, sem_paciente} (sempre verdadeiro;
    lido no mesmo select, para a rota decidir o rótulo sem outra consulta). A evolução vem pela regra de _ligar.
    patient_id None (tela Nova consulta, migração 0024): cria a gravação sem paciente (patient_id nulo, sem_paciente true,
    sem consulta e sem evolução); a que já existe vale se é deste médico e começou sem paciente (ainda sem paciente ou
    já ligada: trechos cortados antes de ligar chegam sem o paciente). Sem a 0024: MigracaoPendente."""
    with connection() as conn:
        if patient_id is None:
            if not tem_sem_paciente(conn):
                raise MigracaoPendente(_MIG_SEM_PAC)
            conn.execute("""insert into recordings (id, user_id, patient_id, event_id, consent_at, sem_paciente)
                            values (%s,%s,null,null,coalesce(%s::timestamptz, now()),true) on conflict (id) do nothing""",
                         (rec_id, user_id, consent_at))
            r = conn.execute("select user_id::text, patient_id, sem_paciente from recordings where id = %s", (rec_id,)).fetchone()
            conn.commit()
            ok = bool(r) and r[0] == str(user_id) and (r[1] is None or bool(r[2]))
            return {"patient_id": r[1], "sem_paciente": bool(r[2])} if ok else False
        conn.execute("""insert into recordings (id, user_id, patient_id, event_id, consent_at)
                        values (%s,%s,%s,%s,coalesce(%s::timestamptz, now())) on conflict (id) do nothing""",
                     (rec_id, user_id, patient_id, event_id, consent_at))
        _ligar(conn, user_id, patient_id, [rec_id], note_id)
        sp = "sem_paciente" if tem_sem_paciente(conn) else "false"     # sem a 0024 a coluna não existe
        r = conn.execute(f"select user_id::text, patient_id, {sp} from recordings where id = %s", (rec_id,)).fetchone()
        conn.commit()
    ok = bool(r) and r[0] == str(user_id) and r[1] is not None and r[1] == patient_id
    return {"patient_id": r[1], "sem_paciente": bool(r[2])} if ok else False


def rec_segment(user_id, rec_id, seq):
    """Trecho já transcrito (reenvio): {text, duvidas, falas} ou None (falas = [] sem a 0023 ou sem rótulo)."""
    with connection() as conn:
        f = "s.falas" if tem_falas(conn) else "'[]'::jsonb"
        r = conn.execute(f"""select s.text, s.duvidas, {f} from recording_segments s join recordings r on r.id = s.rec_id
                             where r.user_id = %s and s.rec_id = %s and s.seq = %s""", (user_id, rec_id, seq)).fetchone()
    return {"text": r[0], "duvidas": r[1] or [], "falas": r[2] or []} if r else None


def rec_prev_text(user_id, rec_id, seq):
    """Texto do trecho anterior (vai como contexto para a transcrição do próximo)."""
    with connection() as conn:
        r = conn.execute("""select s.text from recording_segments s join recordings r on r.id = s.rec_id
                            where r.user_id = %s and s.rec_id = %s and s.seq < %s order by s.seq desc limit 1""",
                         (user_id, rec_id, seq)).fetchone()
    return r[0] if r else ""


def rec_prev_segment(user_id, rec_id, seq):
    """O trecho anterior: {text, falas} ("" e [] se não há). O texto vai como contexto da transcrição do próximo; o fim
    dele com os rótulos, como contexto do rotulador (app/falante.py)."""
    with connection() as conn:
        f = "s.falas" if tem_falas(conn) else "'[]'::jsonb"
        r = conn.execute(f"""select s.text, {f} from recording_segments s join recordings r on r.id = s.rec_id
                             where r.user_id = %s and s.rec_id = %s and s.seq < %s order by s.seq desc limit 1""",
                         (user_id, rec_id, seq)).fetchone()
    return {"text": r[0], "falas": r[1] or []} if r else {"text": "", "falas": []}


def rec_add_segment(user_id, rec_id, seq, at, dur, text, duvidas, falas=()):
    """Guarda o texto do trecho (uma vez só por rec_id + seq) e avança a gravação. falas: quem fala em cada fala
    (app/falante.py; vazia = sem rótulo); sem a 0023 não é gravada. Devolve se gravou (False: outro pedido já tinha
    gravado este trecho — vale o do banco)."""
    from psycopg.types.json import Jsonb
    with connection() as conn:
        if tem_falas(conn):
            cur = conn.execute("""insert into recording_segments (rec_id, seq, at_s, dur_s, text, duvidas, falas)
                            select %s,%s,%s,%s,%s,%s,%s where exists (select 1 from recordings where id = %s and user_id = %s)
                            on conflict (rec_id, seq) do nothing""",
                         (rec_id, seq, at, dur, text, Jsonb(list(duvidas or [])), Jsonb(list(falas or [])), rec_id, user_id))
        else:
            cur = conn.execute("""insert into recording_segments (rec_id, seq, at_s, dur_s, text, duvidas)
                            select %s,%s,%s,%s,%s,%s where exists (select 1 from recordings where id = %s and user_id = %s)
                            on conflict (rec_id, seq) do nothing""",
                         (rec_id, seq, at, dur, text, Jsonb(list(duvidas or [])), rec_id, user_id))
        conn.execute("""update recordings set seconds = greatest(seconds, %s), status = 'gravando', updated_at = now()
                        where id = %s and user_id = %s""", (at + dur, rec_id, user_id))
        conn.commit()
        return cur.rowcount > 0


def rec_set_fala(user_id, patient_id, rec_id, seq, i, q):
    """O médico troca à mão quem fala na fala i do trecho seq (manual: true). Só na gravação deste médico e paciente e só
    numa fala que existe. Devolve as falas do trecho, já trocadas, ou None. Sem a 0023: MigracaoPendente."""
    if q not in FALA_Q:
        raise ValueError("q")
    with connection() as conn:
        if not tem_falas(conn):
            raise MigracaoPendente("0023_falantes.sql")
        r = conn.execute("""update recording_segments s
                            set falas = jsonb_set(s.falas, array[%s::text], (s.falas -> %s) || jsonb_build_object('q', %s::text, 'manual', true))
                            from recordings r
                            where r.id = s.rec_id and r.user_id = %s and r.patient_id = %s and s.rec_id = %s and s.seq = %s
                              and jsonb_typeof(s.falas) = 'array' and %s < jsonb_array_length(s.falas)
                            returning s.falas""",
                         (str(i), i, q, user_id, patient_id, rec_id, seq, i)).fetchone()
        conn.commit()
    return r[0] if r else None


MAX_FALA_CHARS = 5000                                   # texto de uma fala corrigido à mão (rec_set_texto)


def duvidas_fora(duvidas, resto):
    """As palavras ouvidas com dúvida que continuam valendo depois de o médico corrigir uma fala: só as que aparecem no
    texto que ele NÃO corrigiu (resto). A fala corrigida foi conferida por ele, e o original não fica (nem nas dúvidas)."""
    import re
    return [w for w in (duvidas if isinstance(duvidas, list) else []) if isinstance(w, str) and w
            and re.search(r"(?<!\w)" + re.escape(w) + r"(?!\w)", resto or "", flags=re.I)]


def rec_set_texto(user_id, patient_id, rec_id, seq, i, t):
    """O médico corrige à mão o texto da fala i do trecho seq (i None: o trecho sem falas). SUBSTITUI o texto (decisão do
    usuário de 17/12/2026: o original da transcrição não fica guardado); com falas, o texto do trecho passa a ser as falas
    juntas (é ele que vai ao SOAP). Só na gravação deste médico e paciente, numa fala que existe e enquanto a evolução
    ligada à gravação não foi assinada. Devolve {"text", "falas"} do trecho, já corrigido, ou None."""
    from psycopg.types.json import Jsonb
    t = (t or "").strip()
    if not t or len(t) > MAX_FALA_CHARS:
        raise ValueError("t")
    with connection() as conn:
        com_falas = tem_falas(conn)
        row = conn.execute(f"""select s.text, {"s.falas" if com_falas else "'[]'::jsonb"}, s.duvidas
                               from recording_segments s join recordings r on r.id = s.rec_id
                               where r.user_id = %s and r.patient_id = %s and s.rec_id = %s and s.seq = %s
                                 and not exists (select 1 from clinical_notes n where n.id = r.note_id and n.signed_at is not null)
                               for update of s""", (user_id, patient_id, rec_id, seq)).fetchone()
        if not row:
            return None
        falas = list(row[1]) if isinstance(row[1], list) else []
        if i is None:
            if falas:
                return None
            text, resto = t, ""
        else:
            if not 0 <= i < len(falas):
                return None
            falas[i] = dict(falas[i], t=t)
            text = " ".join(f["t"].strip() for f in falas)
            resto = " ".join(f["t"] for k, f in enumerate(falas) if k != i)
        duvidas = duvidas_fora(row[2], resto)
        if com_falas:
            conn.execute("update recording_segments set text = %s, falas = %s, duvidas = %s where rec_id = %s and seq = %s",
                         (text, Jsonb(falas), Jsonb(duvidas), rec_id, seq))
        else:
            conn.execute("update recording_segments set text = %s, duvidas = %s where rec_id = %s and seq = %s",
                         (text, Jsonb(duvidas), rec_id, seq))
        conn.commit()
    return {"text": text, "falas": falas, "duvidas": duvidas}


def rec_add_audio(user_id, patient_id, rec_id, part, n, at, upto, mime, data, max_day_bytes, *, sess, max_part_bytes):
    """Guarda um pedaço do áudio da gravação (uma vez só por rec_id + part + n). NUNCA cria a gravação: ela nasce no
    primeiro trecho transcrito (rec_open). sess: o id da sessão do MediaRecorder que a página gerou (o n = 0 grava; os
    outros pedaços da parte precisam ter o mesmo). Devolve:
    - "sem_gravacao": a gravação deste médico e paciente ainda não existe (a página tenta de novo depois); patient_id None:
      só vale a gravação deste médico que começou sem paciente (sem_paciente; ainda sem paciente ou já ligada) — sem a 0024,
      MigracaoPendente;
    - "repetido": o pedaço já estava guardado, da mesma sessão;
    - "ocupada": a parte é de outra sessão (o n = 0 dela tem outro sess; ou este pedaço já existe com outro sess):
      a página renumera a sessão para uma parte livre, e nada se mistura;
    - "sem_inicio": n > 0 sem o pedaço n = 0 da parte (é dele que vem o tipo e a sessão: os outros herdam);
    - "teto": passaria de max_day_bytes de áudio nas últimas 24 h deste médico;
    - "teto_parte": a parte passaria de max_part_bytes (o GET junta a parte inteira na memória);
    - "ok".
    mime só vale para n = 0 (o servidor confere pelos bytes); n > 0 herda o da parte. Sem a 0022: MigracaoPendente."""
    with connection() as conn:
        if not tem_audio(conn):
            raise MigracaoPendente("0022_gravacao_audio.sql")
        if patient_id is None:                        # sem o paciente (Nova consulta): só a gravação que começou sem ele
            if not tem_sem_paciente(conn):
                raise MigracaoPendente(_MIG_SEM_PAC)
            achou = conn.execute("select 1 from recordings where id = %s and user_id = %s and sem_paciente",
                                 (rec_id, user_id)).fetchone()
        else:
            achou = conn.execute("select 1 from recordings where id = %s and user_id = %s and patient_id = %s",
                                 (rec_id, user_id, patient_id)).fetchone()
        if not achou:
            return "sem_gravacao"
        ja = {r[0]: (r[1], r[2]) for r in conn.execute(
            "select n, sess, mime from recording_audio where rec_id = %s and part = %s and n in (0, %s)",
            (rec_id, part, n)).fetchall()}
        if n in ja:
            return "repetido" if ja[n][0] == sess else "ocupada"
        if n > 0:
            if 0 not in ja:
                return "sem_inicio"
            if ja[0][0] != sess:
                return "ocupada"
            mime = ja[0][1]
        hoje = conn.execute("""select coalesce(sum(size), 0) from recording_audio
                               where user_id = %s and created_at > now() - interval '1 day'""", (user_id,)).fetchone()[0]
        if int(hoje) + len(data) > max_day_bytes:
            return "teto"
        na_parte = conn.execute("select coalesce(sum(size), 0) from recording_audio where rec_id = %s and part = %s",
                                (rec_id, part)).fetchone()[0]
        if int(na_parte) + len(data) > max_part_bytes:
            return "teto_parte"
        cur = conn.execute("""insert into recording_audio (rec_id, part, n, user_id, at_s, upto_s, mime, size, data, sess)
                              values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) on conflict (rec_id, part, n) do nothing""",
                           (rec_id, part, n, user_id, at, upto, mime, len(data), bytes(data), sess))
        if not cur.rowcount:                          # outro pedido gravou o mesmo pedaço entre a conferência e aqui
            r = conn.execute("select sess from recording_audio where rec_id = %s and part = %s and n = %s",
                             (rec_id, part, n)).fetchone()
            conn.commit()
            return "repetido" if r and r[0] == sess else "ocupada"
        conn.commit()
    return "ok"


def rec_audio(user_id, rec_id, part):
    """O áudio de uma parte da gravação (só do médico dono): os pedaços contíguos a partir de n = 0, juntos (para no
    primeiro buraco). {mime, data, patient_id} ou None (sem áudio, de outro médico ou sem a 0022). A parte tem no
    máximo MAX_PART_BYTES (server), então cabe na memória."""
    with connection() as conn:
        if not tem_audio(conn):
            return None
        rows = conn.execute("""select a.n, a.mime, a.data, r.patient_id from recording_audio a join recordings r on r.id = a.rec_id
                               where r.user_id = %s and a.user_id = %s and a.rec_id = %s and a.part = %s order by a.n""",
                            (user_id, user_id, rec_id, part)).fetchall()
    if not rows or rows[0][0] != 0:
        return None
    k = 0
    while k < len(rows) and rows[k][0] == k:          # só os contíguos a partir de n = 0
        k += 1
    return {"mime": rows[0][1], "data": b"".join(bytes(r[2]) for r in rows[:k]), "patient_id": rows[0][3]}


def _audio_partes(linhas):
    """[(part, n, at_s, upto_s)] em ordem → [{part, at, upto}]: só as partes com n = 0; upto = o maior dos contíguos."""
    out, atual, prox = [], None, 0
    for part, n, at, upto in linhas:
        if atual is None or atual["part"] != part:
            atual, prox = None, 0
            if n != 0:
                continue
            atual = {"part": part, "at": float(at), "upto": float(upto)}
            out.append(atual)
        elif n != prox:
            continue                                  # depois de um buraco (o resto da parte não toca)
        atual["upto"] = max(atual["upto"], float(upto))
        prox = n + 1
    return out


def rec_seconds_today(user_id):
    """Segundos transcritos nas últimas 24 h (teto diário por médico)."""
    with connection() as conn:
        r = conn.execute("""select coalesce(sum(s.dur_s), 0) from recording_segments s join recordings r on r.id = s.rec_id
                            where r.user_id = %s and s.created_at > now() - interval '1 day'""", (user_id,)).fetchone()
    return float(r[0] or 0)


def rec_list(user_id, patient_id, event_id=None, note_id=None, rec_ids=(), orphans=False, sem_paciente=False):
    """Gravações de uma consulta (pela consulta da agenda, pela evolução ou pelos ids que a página conhece),
    da mais antiga para a mais nova, com os trechos. orphans: também as gravações sem consulta e sem evolução
    deste paciente das últimas 12 h (consulta avulsa que ainda não foi salva).
    sem_paciente=True (Nova consulta): só pelos ids, só as gravações deste médico que começaram sem paciente e AINDA
    estão sem (patient_id é ignorado). Sem a 0024: MigracaoPendente."""
    ids = [str(x) for x in rec_ids or ()][:20]
    if sem_paciente:
        with connection() as conn:
            if not tem_sem_paciente(conn):
                raise MigracaoPendente(_MIG_SEM_PAC)
        if not ids:
            return []
        where, args = "r.user_id = %s and r.patient_id is null and r.sem_paciente and r.id::text = any(%s::text[])", (user_id, ids)
    elif patient_id is None or not (event_id or note_id or ids or orphans):
        return []
    else:
        where = """r.user_id = %s and r.patient_id = %s
                 and ((%s::text is not null and r.event_id = %s) or (%s::bigint is not null and r.note_id = %s)
                      or r.id::text = any(%s::text[])
                      or (%s and r.event_id is null and r.note_id is null and r.updated_at > now() - interval '12 hours'))"""
        args = (user_id, patient_id, event_id, event_id, note_id, note_id, ids, bool(orphans))
    with connection() as conn:
        falas = "s.falas" if tem_falas(conn) else "'[]'::jsonb"      # sem a 0023: os trechos vêm sem rótulo
        rows = conn.execute(
            """select r.id::text, r.status, r.consent_at, r.seconds, r.updated_at, r.event_id, r.note_id, r.scribe,
                      coalesce((select json_agg(json_build_object('seq', s.seq, 'at', s.at_s, 'dur', s.dur_s, 'text', s.text,
                                                                  'duvidas', s.duvidas, 'falas', """ + falas + """) order by s.seq)
                                from recording_segments s where s.rec_id = r.id), '[]'::json)
               from recordings r
               where """ + where + """
               order by r.created_at""", args).fetchall()
        aud = {}
        if rows and tem_audio(conn):                    # só os números de cada parte: os bytes ficam no banco
            for rid, part, n, at, upto in conn.execute(
                    """select rec_id::text, part, n, at_s, upto_s from recording_audio
                       where user_id = %s and rec_id = any(%s::uuid[]) order by rec_id, part, n""",
                    (user_id, [r[0] for r in rows])).fetchall():
                aud.setdefault(rid, []).append((part, n, at, upto))
    return [{"rec_id": r[0], "status": r[1], "consent_at": r[2].isoformat(), "seconds": r[3],
             "updated_at": r[4].isoformat(), "event_id": r[5], "note_id": r[6], "scribe": r[7], "segments": r[8] or [],
             "audio": _audio_partes(aud.get(r[0], []))}
            for r in rows]


def rec_generated(user_id, patient_id, rec_ids, meta, note_id=None):
    """Marca as gravações como geradas. meta: versão do prompt, modelo, contagem dos pontos e a saída conferida
    ("saida": evolução e pontos para conferir), para a revisão continuar depois de recarregar ou noutro dia."""
    from psycopg.types.json import Jsonb
    with connection() as conn:
        conn.execute("""update recordings set status = 'gerada', scribe = %s, updated_at = now()
                        where user_id = %s and patient_id = %s and id::text = any(%s::text[])""",
                     (Jsonb(meta), user_id, patient_id, [str(x) for x in rec_ids]))
        _ligar(conn, user_id, patient_id, rec_ids, note_id)
        conn.commit()


def rec_link_note(user_id, patient_id, rec_ids, note_id):
    """A evolução salva com data.scribe passa a ser a das gravações que a geraram (_ligar com trocar)."""
    with connection() as conn:
        _ligar(conn, user_id, patient_id, rec_ids, note_id, trocar=True)
        conn.commit()


def rec_link_orphans(user_id, patient_id, rec_ids, note_id):
    """A evolução avulsa acabou de ser salva: a gravação desta consulta que ainda não tinha evolução passa a ter."""
    with connection() as conn:
        _ligar(conn, user_id, patient_id, rec_ids, note_id)
        conn.commit()


def rec_delete(user_id, rec_id):
    """Apaga a transcrição (gravação + trechos + o áudio, pela cascata de recording_audio). Devolve {"patient_id": ...}
    (None na gravação ainda sem paciente) ou None (não achou: não existe ou é de outro médico)."""
    with connection() as conn:
        r = conn.execute("delete from recordings where user_id = %s and id = %s returning patient_id", (user_id, rec_id)).fetchone()
        conn.commit()
    return {"patient_id": r[0]} if r else None


def rec_pendentes(user_id, limit=100):
    """As gravações deste médico ainda sem paciente (Nova consulta), da mais nova para a mais antiga: só ids, datas e
    segundos (nada de texto). Sem a 0024: MigracaoPendente."""
    with connection() as conn:
        if not tem_sem_paciente(conn):
            raise MigracaoPendente(_MIG_SEM_PAC)
        rows = conn.execute("""select id::text, created_at, updated_at, seconds from recordings
                               where user_id = %s and patient_id is null order by created_at desc limit %s""",
                            (user_id, limit)).fetchall()
    return [{"rec_id": r[0], "created_at": r[1].isoformat(), "updated_at": r[2].isoformat(), "seconds": r[3]} for r in rows]


def _item_da_gravacao(item, meds):
    """O remédio do rascunho veio DESTA gravação? Origem "gravacao" e o nome entre os que ela levou à receita."""
    nome = str((item or {}).get("nome") or "").strip().lower() if isinstance(item, dict) else ""
    return bool(nome) and item.get("origem") == "gravacao" and nome in {str(m).strip().lower() for m in meds or ()}


def rec_set_patient(user_id, rec_ids, patient_id, de=None, note_ids=(), rx_ids=(), da_gravacao=_item_da_gravacao):
    """Liga o paciente às gravações que começaram sem ele (Nova consulta) ou TROCA o paciente delas antes de assinar
    (pedido do usuário, 20/11). Em UMA transação: o paciente precisa ser deste médico; cada gravação precisa ser deste
    médico e ter começado sem paciente.
    Ligar (de None): só de nenhum paciente para este (refazer com o mesmo vale); já de outro → conflito. Uma aba antiga
    ou um pedido atrasado nunca desfaz uma troca.
    Trocar (de = o paciente que a tela mostra): a gravação precisa estar sem paciente ou com `de`; e nada da consulta
    pode estar assinado — a evolução dela (recordings.note_id, data.scribe.rec_ids ou note_ids, a da tela) sem signed_at
    e a receita dela (da evolução, rx_ids — a feita na tela antes de a evolução existir — ou a lembrada em
    scribe.receita_id) só em rascunho; senão "assinada". Na troca o que foi escrito para `de` sai: a evolução e a
    receita desta consulta (geradas com o cadastro e a última evolução dele: não podem ir para o outro); do rascunho que
    ele já tinha e que a gravação alimentou saem só os remédios que ESTA gravação levou (da_gravacao); a gravação volta a
    "gravando", sem a geração. Os trechos e o áudio não levam paciente: seguem a gravação. Sem gravação (rec_ids
    vazio, só com `de`): só a limpeza da evolução e da receita da tela.
    Devolve ("ok", n, trocas) — trocas = [(rec_id, paciente anterior)] —, ("paciente", 0, []), ("conflito", 0, []) ou
    ("assinada", 0, []). Sem a 0024: MigracaoPendente."""
    from psycopg.types.json import Jsonb
    ids = sorted({str(x) for x in rec_ids or ()})[:20]
    troca = de is not None and de != patient_id
    with connection() as conn:
        if not tem_sem_paciente(conn):
            raise MigracaoPendente(_MIG_SEM_PAC)
        if not conn.execute("select 1 from patients where id = %s and user_id = %s for share",
                            (patient_id, user_id)).fetchone():
            conn.rollback()
            return "paciente", 0, []
        rows = conn.execute("""select id::text, user_id::text, patient_id, sem_paciente, note_id, scribe->>'receita_id',
                               scribe->'receita_meds' from recordings where id::text = any(%s::text[]) order by id for update""",
                            (ids,)).fetchall()
        if (not ids and not troca) or len(rows) != len(ids) or not all(r[1] == str(user_id) and r[3] for r in rows):
            conn.rollback()
            return "conflito", 0, []
        trocas, notas, lembradas = [], set(), {}
        for rid, _, antes, _, nid, rx, meds in rows:
            if antes is None or antes == patient_id:
                continue
            if not troca or antes != de:                   # ligada a outro (aba antiga, pedido atrasado): não mexe
                conn.rollback()
                return "conflito", 0, []
            trocas.append((rid, antes))
            notas |= {n[0] for n in conn.execute(
                """select id from clinical_notes where user_id = %s and patient_id = %s
                   and (id = %s or coalesce(data->'scribe'->'rec_ids', '[]'::jsonb) ? %s)""", (user_id, antes, nid, rid))}
            if rx:
                lembradas[rx] = list(meds) if isinstance(meds, list) else []
        if troca:
            ns = [int(x) for x in note_ids or () if str(x).isdigit()][:5]
            notas |= {n[0] for n in conn.execute(
                """select id from clinical_notes where user_id = %s and patient_id = %s and event_id is null and id = any(%s::bigint[])""",
                (user_id, de, ns))}
        notas = sorted(notas)
        ns = conn.execute("select id, signed_at from clinical_notes where user_id = %s and id = any(%s::bigint[]) for update",
                          (user_id, notas)).fetchall()
        if any(n[1] is not None for n in ns):
            conn.rollback()
            return "assinada", 0, []
        tela = [str(x) for x in rx_ids or ()][:20] if troca else []
        rr = conn.execute("""select id::text, status, note_id, itens from receitas where user_id = %s and patient_id = %s
                             and (note_id = any(%s::bigint[]) or id::text = any(%s::text[])
                                  or (event_id is null and id::text = any(%s::text[]))) for update""",
                          (user_id, de if troca else None, notas, list(lembradas), tela)).fetchall() if troca else []
        if any(x[1] != "rascunho" for x in rr):
            conn.rollback()
            return "assinada", 0, []
        for xid, _, xn, itens in rr:
            # a receita desta consulta (da evolução que sai ou a da tela) sai inteira; o rascunho que ele já tinha e que a
            # gravação alimentou perde só o que ela levou (sem nenhum remédio, sai)
            inteira = xn in notas or xid in tela or xid not in lembradas
            fica = [] if inteira else [i for i in (itens or []) if not da_gravacao(i, lembradas[xid])]
            if fica:
                conn.execute("update receitas set itens = %s, updated_at = now() where user_id = %s and id::text = %s and status = 'rascunho'",
                             (Jsonb(fica), user_id, xid))
            else:
                conn.execute("delete from receitas where user_id = %s and status = 'rascunho' and id::text = %s", (user_id, xid))
        if notas:
            conn.execute("delete from clinical_notes where user_id = %s and signed_at is null and id = any(%s::bigint[])",
                         (user_id, notas))
        if trocas:
            conn.execute("""update recordings set patient_id = %s, note_id = null, status = 'gravando', scribe = null,
                            updated_at = now() where user_id = %s and sem_paciente and id::text = any(%s::text[])""",
                         (patient_id, user_id, [t[0] for t in trocas]))
        if ids:
            conn.execute("""update recordings set patient_id = %s, updated_at = now()
                            where user_id = %s and id::text = any(%s::text[]) and sem_paciente and patient_id is null""",
                         (patient_id, user_id, ids))
        conn.commit()
    return "ok", len(ids), trocas


def rec_de_outro(user_id, patient_id, rec_ids):
    """Alguma destas gravações (Nova consulta) já é de outro paciente? Um salvamento atrasado da evolução, feito antes da
    troca do paciente, não pode criar a evolução da consulta no prontuário do paciente anterior. Sem a 0024: False."""
    ids = [str(x) for x in rec_ids or ()][:40]
    if not ids:
        return False
    with connection() as conn:
        if not tem_sem_paciente(conn):
            return False
        return bool(conn.execute("""select 1 from recordings where user_id = %s and id::text = any(%s::text[]) and sem_paciente
                                    and patient_id is not null and patient_id <> %s limit 1""",
                                 (user_id, ids, patient_id)).fetchone())


def last_note_content(user_id, patient_id, exclude_note_id=None, exclude_event_id=None):
    """Texto da evolução mais recente do paciente (para a continuidade da evolução gerada), fora a da consulta atual
    e os registros só de exames."""
    with connection() as conn:
        r = conn.execute("""select content from clinical_notes
                            where user_id = %s and patient_id = %s and content ~ '\\S' and coalesce(data->>'kind', '') <> 'labs'
                              and id is distinct from %s and (%s::text is null or event_id is distinct from %s)
                            order by coalesce(event_start, created_at) desc limit 1""",
                         (user_id, patient_id, exclude_note_id, exclude_event_id, exclude_event_id)).fetchone()
    return r[0] if r else ""


def recent_notes(user_id, limit=30):
    """Últimas evoluções do médico (para o perfil de escrita, calculado aqui no servidor: nenhum texto sai)."""
    with connection() as conn:
        rows = conn.execute("""select content, data from clinical_notes where user_id = %s and content <> ''
                               order by updated_at desc limit %s""", (user_id, limit)).fetchall()
    return [{"content": r[0], "data": r[1] or {}} for r in rows]


def log_access(user_id, action, patient_id=None, note_id=None, dedupe_minutes=0):
    """Registro de acesso ao prontuário. dedupe_minutes evita uma linha por salvamento automático."""
    with connection() as conn:
        if dedupe_minutes:
            r = conn.execute("""select 1 from access_log where user_id = %s and action = %s
                                and patient_id is not distinct from %s and note_id is not distinct from %s
                                and created_at > now() - make_interval(mins => %s) limit 1""",
                             (user_id, action, patient_id, note_id, dedupe_minutes)).fetchone()
            if r:
                return
        conn.execute("insert into access_log (user_id, patient_id, note_id, action) values (%s,%s,%s,%s)",
                     (user_id, patient_id, note_id, action))
        conn.commit()


def list_access(user_id, patient_id, limit=100):
    with connection() as conn:
        rows = conn.execute("""select action, note_id, created_at from access_log
                               where user_id = %s and patient_id = %s order by created_at desc limit %s""",
                            (user_id, patient_id, limit)).fetchall()
    return [{"action": r[0], "note_id": r[1], "at": r[2].isoformat()} for r in rows]
