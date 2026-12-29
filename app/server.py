"""Servidor FastAPI do assistente (spec §5.2 / §8.5).

Endpoint SSE /ask: envia as FONTES assim que a busca termina (antes do LLM),
depois faz o streaming do texto da resposta. Recusa (insufficient_evidence) é
decidida antes do LLM pelo limiar da busca.

Rodar:  uvicorn app.server:app --reload --port 8000
"""
import os
import re
import json
import time
import base64
import hashlib
import urllib.parse
import posixpath
import datetime
import threading
import collections
import hmac
import secrets
import concurrent.futures
import contextlib
import mimetypes
import asyncio
import struct
import ipaddress
import unicodedata

from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse, JSONResponse, RedirectResponse, FileResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool

from . import search, synthesize, llm, validate, db, config, ingest, integrations, auth, tools, cid10, mailer, exemplo
from . import medicamentos, prescricao, scribe, stt, cfm, falante, anexos

mimetypes.add_type("text/javascript", ".mjs")   # pdf.js (web/vendor) é módulo: o navegador exige esse tipo

app = FastAPI(title="OpenDoctor Assistant")
WEB_DIR = os.path.join(config.ROOT, "web")

# Abaixo deste cosseno, a evidência local é fraca → consulta o PubMed ao vivo
# antes de responder (em vez de recusar). Acima, usa só o corpus (mais rápido).
# calibrado com a pergunta em INGLÊS (cosseno ~0,1 maior que em PT): temas bem
# cobertos pelo corpus ficam em 0,69–0,79; abaixo disso, busca no PubMed.
FETCH_SIM = 0.68
# entre FETCH_BLOCK_SIM e FETCH_SIM a evidência local já é razoável: responde na
# hora e busca no PubMed em 2º plano (enriquece o corpus p/ as próximas perguntas).
# Abaixo de FETCH_BLOCK_SIM, espera a busca ao vivo antes de responder.
FETCH_BLOCK_SIM = 0.60
# busca ao vivo: artigos dos últimos ~12 anos, ordenados por relevância (Best Match)
FETCH_MINDATE = 2014
FETCH_RETMAX = 10

# nunca usar artigos retratados
_NOT_RETRACTED = " NOT retracted publication[ptyp] NOT retraction of publication[ptyp]"
# filtro p/ priorizar artigos que RESUMEM conduta (revisões/diretrizes/metanálises)
_EVID_FILTER = (" AND (review[ptyp] OR systematic review[ptyp] OR "
                "meta-analysis[ptyp] OR practice guideline[ptyp])" + _NOT_RETRACTED)


@app.on_event("startup")
def _warm_pool():
    # abre o pool no startup p/ a 1ª requisição já pegar conexão quente
    try:
        db.get_pool()
    except Exception:
        pass


def _cleanup_loop():
    """Limpeza diária dos registros vencidos (db.RETENTION). A primeira roda logo após subir."""
    while True:
        try:
            print("[limpeza]", db.cleanup_old_records(), flush=True)
        except Exception as e:
            print("[limpeza] falhou:", str(e)[:200], flush=True)
        time.sleep(24 * 60 * 60)


@app.on_event("startup")
def _start_cleanup():
    if config.DATABASE_URL:
        threading.Thread(target=_cleanup_loop, name="limpeza", daemon=True).start()


def _sse(event, data):
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


# respostas com dados de pacientes/agenda: nunca guardar em cache (LGPD, dado de saúde)
_NO_STORE = ("/patients", "/prontuario/", "/calendar/")


def _inline_script_hashes():
    """Hash de cada <script> escrito dentro das páginas: o navegador só roda esses blocos exatos, e um
    script injetado (XSS) é recusado. Calculado ao subir, a partir dos próprios arquivos — editar um
    script não exige mexer aqui. (Por isso nada de onclick= no HTML: use addEventListener.)"""
    out = set()
    if os.path.isdir(WEB_DIR):
        for f in sorted(os.listdir(WEB_DIR)):
            if f.endswith(".html"):
                with open(os.path.join(WEB_DIR, f), encoding="utf-8") as fh:
                    for body in re.findall(r"<script>(.*?)</script>", fh.read(), re.S):
                        out.add("'sha256-" + base64.b64encode(hashlib.sha256(body.encode()).digest()).decode() + "'")
    return sorted(out)


# cabeçalhos de segurança em todas as respostas
_CSP = "; ".join((
    "default-src 'self'",
    # de fora, só o arquivo exato (o mermaid da agenda), nunca o host inteiro: um <script> injetado apontando para outro
    # arquivo do mesmo CDN não roda
    " ".join(["script-src 'self' https://cdn.jsdelivr.net/npm/mermaid@11.17.2/dist/mermaid.min.js"]
             + _inline_script_hashes()),
    "style-src 'self' 'unsafe-inline'",
    "img-src 'self' data: blob:",
    "font-src 'self' data:",
    "connect-src 'self'",
    # o player do prontuário busca o áudio guardado da consulta (fetch, mesmo site) e toca por blob:; nada de fora
    "media-src 'self' blob:",
    "frame-ancestors 'none'",
    "base-uri 'self'",
    "form-action 'self'",
    "object-src 'none'",
))
_SECURITY_HEADERS = {
    "Strict-Transport-Security": "max-age=31536000",          # só HTTPS por 1 ano
    "Content-Security-Policy": _CSP,                           # de onde a página pode carregar código
    "X-Frame-Options": "DENY",                                 # ninguém embute o app num iframe (clickjacking)
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "strict-origin-when-cross-origin",       # links externos não recebem o endereço completo
    # microfone só para o próprio site (gravação da consulta, com autorização do paciente); o resto, para ninguém
    "Permissions-Policy": "camera=(), microphone=(self), geolocation=(), payment=(), usb=()",
    "Cross-Origin-Opener-Policy": "same-origin",
}


# ===== quem acessa o quê: FECHADO POR PADRÃO =====
# Todo endereço exige login, menos os listados aqui. Rota ou página nova nasce privada; para abrir uma,
# inclua aqui com o motivo — o teste tests/test_security.py exige que a lista bata com a dele, então
# abrir algo é sempre uma decisão consciente (veja CLAUDE.md).
PUBLIC_PATHS = {
    "/": "site de apresentação da OpenDoctor (web/site.html)",
    "/health": "verificação de saúde do Render",
    "/me": "diz se há sessão (a tela de login e o aviso de sessão expirada perguntam)",
    "/opendoctor-login.html": "tela de entrar / criar conta",
    "/privacy": "Política de Privacidade (exigida pelo Google)", "/privacy.html": "idem",
    "/terms": "Termos de Serviço (exigidos pelo Google)", "/terms.html": "idem",
}
PUBLIC_PREFIXES = {
    "/auth/": "entrar, criar conta, nova senha, sair e o retorno do Google/Microsoft",
    "/assets/": "fontes, ícones e imagens da tela de login e do logo dos e-mails",
}


def _norm(path):
    # "/" + lstrip: o normpath mantém "//" no começo (regra POSIX)
    return posixpath.normpath("/" + path.lstrip("/"))


def is_public(path):
    """O caminho é normalizado (//, /./, /../, maiúsculas): não há outro jeito de pedir o mesmo endereço."""
    p = _norm(path).lower()
    return p in PUBLIC_PATHS or p.startswith(tuple(PUBLIC_PREFIXES))


@app.middleware("http")
async def _no_cache_html(request: Request, call_next):
    """Exige login em tudo que não é público; impede o navegador de servir HTML velho do cache após
    um deploy, e de guardar respostas com dados de pacientes. Também põe os cabeçalhos de segurança."""
    path = request.url.path
    private = not is_public(path)
    page = _norm(path).lower().endswith(".html")
    user = await run_in_threadpool(auth.current_user, request) if private else None
    # conta que ainda não pode usar o app (CRM pendente, recusado ou a confirmar): entra, mas só chega ao que é público
    # (/me, /auth/*, a tela de login, sair e /assets/); o resto volta para a tela de login, que mostra a espera
    bloqueio = _crm_bloqueio(user)
    if private and (not user or bloqueio):
        navegando = request.method == "GET" and "text/html" in (request.headers.get("accept") or "")
        if page or navegando:   # página ou link clicado: vai para o login e volta depois
            resp = RedirectResponse("/opendoctor-login.html?next=" + urllib.parse.quote(_norm(path), safe=""),
                                    status_code=302)
        elif bloqueio:
            resp = JSONResponse({"error": bloqueio}, status_code=403)
        else:
            resp = JSONResponse({"error": "não autenticado"}, status_code=401)
    elif path.lower().endswith(".md"):
        resp = JSONResponse({"error": "não encontrado"}, status_code=404)   # notas internas da pasta web
    else:
        resp = await call_next(request)
    for k, v in _SECURITY_HEADERS.items():
        resp.headers.setdefault(k, v)
    if private and page:
        # páginas com dados: nada em cache (nem para o botão Voltar depois de sair)
        resp.headers["Cache-Control"] = "no-store"
    elif path.endswith(".html") or path == "/":
        resp.headers["Cache-Control"] = "no-cache, must-revalidate"
    elif path.startswith(_NO_STORE):
        if "no-store" not in (resp.headers.get("Cache-Control") or ""):   # a rota pode ter posto "private, no-store"
            resp.headers["Cache-Control"] = "no-store"
    elif path.startswith("/assets/icons/"):
        # ícones mudam com o design: o navegador sempre confere (304 se igual), nunca usa cópia velha
        resp.headers["Cache-Control"] = "no-cache"
    return resp


# o site de apresentação (web/site.html) usa fotos e vídeos de bancos de imagem (Unsplash/Pexels) enquanto não tem os
# próprios: só a raiz libera esses domínios, como imagem e vídeo; o resto do app segue com a política fechada
_CSP_SITE = _CSP.replace("img-src 'self' data: blob:",
                         "img-src 'self' data: blob: https://images.unsplash.com https://images.pexels.com") \
    .replace("media-src 'self' blob:", "media-src 'self' https://videos.pexels.com")   # troca: uma diretiva media-src só


@app.get("/")
def root(request: Request):
    # raiz: o site de apresentação da OpenDoctor, para todos (Entrar e Criar conta levam ao login)
    resp = FileResponse(os.path.join(WEB_DIR, "site.html"), media_type="text/html")
    resp.headers["Content-Security-Policy"] = _CSP_SITE
    return resp


@app.get("/health")
def health():
    return {"ok": True, "model": llm.config.OPENAI_MODEL}


@app.get("/privacy")
def privacy():
    return FileResponse(os.path.join(WEB_DIR, "privacy.html"))


@app.get("/terms")
def terms():
    return FileResponse(os.path.join(WEB_DIR, "terms.html"))


def _log(*a):
    print("[ask]", *a, flush=True)


# ===== planejamento: 1 chamada barata decide escopo, pergunta autônoma e termos =====
# JSON mínimo e nesta ordem (o essencial primeiro: se o modelo for cortado, terms_en já veio). Sem histórico a pergunta
# já é autônoma: o modelo não a repete (uma pergunta de caso clínico de ~1.200 caracteres estourava o limite).
_PLAN_RULES = (
    "medical: true para QUALQUER tema de saúde, medicina, farmacologia, fisiologia, exames, "
    "condutas, epidemiologia, nutrição clínica ou gestão clínica; false só para temas "
    "claramente alheios (culinária, esporte, política, programação, entretenimento). "
    "Na dúvida, true. "
    "terms_en: consulta CURTA em INGLÊS para o PubMed — 2 a 4 termos específicos (a "
    "condição + a intervenção/tema central), sem palavras genéricas como management, "
    "treatment, therapy, clinical, patients; sem vírgulas, operadores ou aspas. "
    "Ex.: 'Wilson disease chelation zinc', 'cystitis pregnancy antibiotics'. "
    "question_en: a pergunta em INGLÊS, CURTA (até 300 caracteres), só o essencial clínico (o corpus é em inglês). "
)
_PLAN_SYS = (
    "Você prepara a busca de um assistente clínico para MÉDICOS. Responda APENAS um JSON: "
    '{"medical": true|false, "terms_en": "...", "question_en": "..."}. ' + _PLAN_RULES
)
_PLAN_SYS_HIST = (
    "Você prepara a busca de um assistente clínico para MÉDICOS. Responda APENAS um JSON: "
    '{"medical": true|false, "terms_en": "...", "question_en": "...", "standalone": "..."}. ' + _PLAN_RULES +
    "question_en vem da pergunta 'standalone'. "
    "standalone: a pergunta reescrita em português de forma autônoma, incorporando o "
    "contexto da conversa SE for um follow-up (ex.: 'e na gestante?' → pergunta completa); "
    "se a pergunta já for autônoma ou mudar de assunto, repita-a sem misturar o tema anterior."
)
_PLAN_MAX_TOKENS = 700


def _short_terms(terms, n):
    """Primeiros n termos significativos (p/ alargar a busca quando volta vazia)."""
    words = [w for w in re.findall(r"[A-Za-z0-9][A-Za-z0-9\-]+", terms or "")
             if w.lower() not in search.GENERIC_TERMS]
    return " ".join(words[:n])


def _plan_fields(out):
    """JSON do planejamento; se veio cortado, aproveita os campos que chegaram inteiros (sem inventar nada).
    Devolve (campos, motivo_da_falha ou None)."""
    try:
        d = json.loads(out)
        return (d, None) if isinstance(d, dict) else ({}, "json não é objeto")
    except ValueError:
        pass
    d = {}
    m = re.search(r'"medical"\s*:\s*(true|false)', out or "")
    if m:
        d["medical"] = m.group(1) == "true"
    for key in ("terms_en", "question_en", "standalone"):
        m = re.search(rf'"{key}"\s*:\s*"((?:[^"\\]|\\.)*)"', out or "")
        if m:
            try:
                d[key] = json.loads('"' + m.group(1) + '"')
            except ValueError:
                pass
    return d, f"json cortado (len={len(out or '')}), campos aproveitados={sorted(d)}"


def _plan(query, history):
    """Devolve {medical, standalone, question_en, terms_en}. Em falha, assume médico (não bloqueia).
    Sem termos em inglês confiáveis, terms_en fica VAZIO: o chamador não manda português cru ao PubMed nem ao
    full-text (que é em inglês); a busca vetorial usa a pergunta (o embedding é multilíngue)."""
    ctx = ""
    if history:
        last = [m for m in history[-4:] if (m.get("content") or "").strip()]
        ctx = "\n".join(f"{m['role']}: {m['content'][:600]}" for m in last)
    user = (f"Conversa anterior:\n{ctx}\n\n" if ctx else "") + f"Pergunta atual: {query}"
    try:
        out = llm.chat([{"role": "system", "content": _PLAN_SYS_HIST if ctx else _PLAN_SYS},
                        {"role": "user", "content": user}],
                       temperature=0, max_tokens=_PLAN_MAX_TOKENS,
                       model=config.OPENAI_FAST_MODEL, json_mode=True)
    except Exception as e:
        # só o tipo do erro: a mensagem pode trazer pedaço da pergunta
        _log("plan falhou:", type(e).__name__)
        return {"medical": True, "standalone": query, "question_en": query, "terms_en": ""}
    d, why = _plan_fields(out)
    if why:
        _log("plan:", why)        # nunca o texto da pergunta/resposta
    med = d.get("medical")
    standalone = (str(d.get("standalone") or "").strip()[:600] if ctx else "") or query
    q_en = str(d.get("question_en") or "").strip()[:600]
    terms = _short_terms(str(d.get("terms_en") or ""), 5) or _short_terms(q_en, 5)
    if not terms:
        _log("plan: sem termos em inglês; sem PubMed/full-text nesta pergunta")
    return {"medical": True if med is None else bool(med),
            "standalone": standalone, "question_en": q_en or terms or standalone, "terms_en": terms}


def _rank_fresh(qvec, per, vecs, k):
    """Ranqueia em memória os chunks recém-buscados (cosseno), sem tocar no banco.
    Embeddings da OpenAI são normalizados → produto escalar == cosseno."""
    meta = []
    for a, ch in per:
        for section, text in ch:
            meta.append((a, section, text))
    scored = []
    for i, v in enumerate(vecs):
        dot = 0.0
        for x, y in zip(qvec, v):
            dot += x * y
        scored.append((dot, i))
    scored.sort(reverse=True)
    hits = []
    for sim, i in scored[:k]:
        a, section, text = meta[i]
        yr = a.get("year")
        st = search.source_type_from_pubtypes(a.get("pub_types"))
        lbl, w = search.evidence_level(a.get("title"), st)
        hits.append({
            "chunk_id": -(i + 1), "document_id": None, "section_title": section,
            "text": text, "title": a["title"], "url": a["url"], "source_type": st,
            "publication_date": datetime.date(yr, 1, 1) if yr else None,
            "evidence": lbl, "evidence_w": w,
            "score": sim, "cosine_sim": sim,
        })
    return hits


def _doc_key(h):
    """Identidade do documento: título normalizado (a mesma diretriz sai em várias
    revistas com PMIDs/DOIs diferentes); URL só se não houver título."""
    def norm(x):
        return re.sub(r"[^a-z0-9]+", " ", x).strip()
    title = (h.get("title") or "").lower()
    main = norm(title.split(":")[0])
    # título principal (antes dos ":") só quando é específico o bastante p/ não
    # fundir artigos distintos de título genérico ("Heart failure: a review")
    if len(main.split()) >= 6:
        return main[:90]
    return norm(title)[:90] or (h.get("url") or "")


BR_DOCS = 2          # vagas das diretrizes brasileiras entre os k trechos que vão ao modelo
BR_TIMEOUT = 8       # segundos (a busca principal já levou mais que isso; é só a garantia de não travar)
_BR_POOL = concurrent.futures.ThreadPoolExecutor(max_workers=4)


def _com_diretrizes(br, docs, k):
    """Até BR_DOCS diretrizes brasileiras (já do tema: search.br_guidelines) nas primeiras vagas, e o resto com os
    documentos da busca principal, sem repetir documento."""
    br_docs = _merge_by_doc(br, BR_DOCS)
    chaves = {_doc_key(h) for h in br_docs}
    resto = [d for d in docs if _doc_key(d) not in chaves]
    return (br_docs + resto)[:k]


def _merge_by_doc(hits, k):
    """Junta trechos do MESMO documento num único item [n] (sem fontes duplicadas)."""
    merged, order = {}, []
    for h in hits:
        key = _doc_key(h)
        if key in merged:
            m = merged[key]
            if len(m["text"] or "") < 3500:
                m["text"] = (m["text"] or "") + "\n…\n" + (h.get("text") or "")
            continue
        merged[key] = dict(h)
        order.append(key)
    return [merged[x] for x in order][:k]


REC_MAX = 5            # artigos em "Leitura recomendada"
REC_MIN_COS = 0.52     # mais exigente que o corte de relevância (alta precisão)


def _recommend(docs):
    """Melhores artigos para LER: relevância + força da evidência + recência.
    docs: documentos relevantes já agrupados (_merge_by_doc)."""
    this_year = datetime.date.today().year
    scored = []
    for h in docs:
        cos = h.get("cosine_sim") or 0
        if cos < REC_MIN_COS:
            continue
        d = h.get("publication_date")
        yr = d.year if d is not None and hasattr(d, "year") else None
        score = cos + 0.02 * (h.get("evidence_w") or 1) + (0.01 if yr and yr >= this_year - 5 else 0)
        scored.append((score, h, yr))
    scored.sort(key=lambda x: x[0], reverse=True)
    return [{"title": h.get("title"), "url": h.get("url"), "year": yr,
             "evidence": h.get("evidence")} for _, h, yr in scored[:REC_MAX]]


def _bg_enrich(terms):
    """Busca evidência forte no PubMed e grava no corpus, sem bloquear a resposta."""
    try:
        per, vecs = ingest.fetch_and_embed(terms + _EVID_FILTER, FETCH_RETMAX, FETCH_MINDATE)
        if per:
            ingest.persist(per, vecs)
            _log("enriquecimento em 2º plano: +", len(per), "artigos")
    except Exception as e:
        _log("enriquecimento falhou:", str(e)[:150])


def _safe_persist(per, vecs):
    try:
        ingest.persist(per, vecs)
    except Exception as e:
        print("[ask] persist em background falhou:", str(e)[:200], flush=True)


# ===== histórico assinado: o cliente não consegue forjar turnos do assistente =====
def _answer_sig(text):
    return auth.sign({"h": hashlib.sha256(text.encode("utf-8")).hexdigest()})


def _clean_history(raw):
    """Aceita turnos do usuário e SÓ turnos do assistente com assinatura válida."""
    out = []
    if not isinstance(raw, list):
        return out
    for m in raw[-(synthesize.HISTORY_TURNS * 2):]:
        if not isinstance(m, dict):
            continue
        role, content = m.get("role"), m.get("content")
        if not isinstance(content, str) or not content.strip():
            continue
        if role == "user":
            out.append({"role": "user", "content": content.strip()[:synthesize.HISTORY_CHARS]})
        elif role == "assistant":
            p = auth.unsign(m.get("sig") or "", 60 * 60 * 24)
            if p and p.get("h") == hashlib.sha256(content.encode("utf-8")).hexdigest():
                out.append({"role": "assistant", "content": content[:synthesize.HISTORY_CHARS]})
    return out[-synthesize.HISTORY_TURNS:]


# ===== limite de uso por IP (além do login) =====
RATE_LIMITS = {"ask": (20, 600), "followups": (40, 600),   # (pedidos, janela em s)
               "login_check": (30, 600), "login_pw": (20, 600), "login_code": (10, 600), "login_verify": (30, 600),
               "transcribe": (240, 600), "scribe": (30, 600), "prescricao": (30, 600),      # trecho a cada 15–30 s; depois de cair a internet, vários de uma vez
               "audio": (480, 600),
               "rec_patient": (60, 600),   # por conta: ligar o paciente à gravação feita sem ele (Nova consulta)
               "fala": (120, 600),    # por conta: trocas do rótulo de uma fala à mão (quem fala) e correções do texto, com folga   # por conta: pedaço do áudio guardado a cada 5 s (120 em 10 min), com folga para a fila depois da internet cair
               "cfm": (10, 3600),     # conferências do CRM no CFM (cadastro): o Validar responde se um CPF é de um CRM
               "codigo_email": (5, 3600),
               "excluir_conta": (5, 3600),   # e-mails digitados para excluir a conta (por conta)
               "login_dev": (5, 900),      # senhas do aparelho conhecido durante o bloqueio (as erradas não contam na conta)
               # o aparelho conhecido na nova senha, fora dos tetos do e-mail, tem os seus (por conta + aparelho)
               "reset_dev": (25, 3600), "reset_dev_dia": (50, 86400), "codigo_dev": (10, 3600)}   # códigos (nova senha e cadastro) para um e-mail, por IP; o teto do e-mail é db
MAX_QUERY_CHARS = 2000
MAX_ASK_BODY = 21 * 1024 * 1024   # /ask: 15 MB de anexos viram ~20 MB em base64, mais a pergunta e o histórico
# anexos: no máximo 2 pedidos sendo preparados ao mesmo tempo (cada um segura até ~70 MB entre corpo, bytes e a
# leitura do PDF); o 3º espera até ANEXO_ESPERA segundos e, sem vaga, recebe 429 {"error": "ocupado"}
_ANEXO_VAGAS = threading.BoundedSemaphore(2)
ANEXO_ESPERA = 10
_RL = {}
_RL_LOCK = threading.Lock()


def _client_ip(request):
    """IP do visitante. O site fica atrás do Cloudflare, que põe o IP real em CF-Connecting-IP e recusa
    quem tenta forjar esse cabeçalho. O X-Forwarded-For não serve: o primeiro item é o que o próprio
    visitante mandar (trocar a cada pedido escaparia do limite) — dele só vale o último, do proxy."""
    h = request.headers
    ip = (h.get("cf-connecting-ip") or "").strip()
    if not ip:
        hops = [x.strip() for x in (h.get("x-forwarded-for") or "").split(",") if x.strip()]
        ip = hops[-1] if hops else ""
    return ip or (request.client.host if request.client else "?")


def _rl_ip(ip):
    """IP para o limite: IPv6 conta pelo prefixo /64 (uma casa ou um provedor dá o /64 inteiro a um aparelho — trocar de
    endereço dentro dele não ganha um limite novo); IPv4 (e IPv4 dentro de IPv6) pelo endereço."""
    try:
        a = ipaddress.ip_address(str(ip).strip().strip("[]"))
    except ValueError:
        return str(ip)
    if a.version == 6 and a.ipv4_mapped:
        return str(a.ipv4_mapped)
    if a.version == 6:
        return str(ipaddress.ip_network(f"{a}/64", strict=False))
    return str(a)


def _rate_limited(request, bucket, key=None):
    """Passou do limite do balde? Conta por IP (IPv6 pelo /64); `key` conta por outra coisa (ex.: a conta)."""
    n, win = RATE_LIMITS[bucket]
    now = time.time()
    key = (bucket, key if key is not None else _rl_ip(_client_ip(request)))
    with _RL_LOCK:
        q = _RL.setdefault(key, collections.deque())
        while q and now - q[0] > win:
            q.popleft()
        if len(q) >= n:
            return True
        q.append(now)
        if len(_RL) > 5000:   # limpeza de IPs inativos, cada um pela janela do seu balde (a do "cfm" é 1 h)
            for kk in [kk for kk, dq in _RL.items() if not dq or now - dq[-1] > RATE_LIMITS.get(kk[0], (0, win))[1]]:
                _RL.pop(kk, None)
    return False


def _rl_undo(bucket, key):
    """O pedido que o limite contou não enviou nada (o código anterior ainda vale, a conferência recusou): não conta."""
    with _RL_LOCK:
        q = _RL.get((bucket, key))
        if q:
            q.pop()


def _codigo_email(request, email):
    """Balde dos códigos para um e-mail a partir deste IP (nova senha e cadastro). Devolve a chave, ou None se passou."""
    chave = (email, _rl_ip(_client_ip(request)))
    return None if _rate_limited(request, "codigo_email", key=chave) else chave


def _too_many():
    return JSONResponse({"error": "Muitas perguntas em pouco tempo. Aguarde alguns minutos."},
                        status_code=429)


# o paciente escolhido no Novo chat (o perfil sem nome): toda resposta da conversa é dirigida a ele (pedido do usuário,
# 16/11) — a regra 2h do prompt diz como; o bloco abre com o mesmo título que ela cita
PACIENTE_DA_CONVERSA = ("PACIENTE DESTA CONVERSA (escolhido pelo médico; sem identificação). Toda a resposta é para este "
                        "paciente (regra 2h):\n")


def _ask_stream(query, k, history=None, contexto=None, anexos=None, so_anexo=False):
    """contexto: o perfil sem nome do paciente escolhido no New chat (vai ao modelo junto dos trechos; nunca à busca nem
    ao PubMed — o planejamento e os termos saem só da pergunta, já mascarada).
    anexos: o que app/anexos.prepara devolveu (imagens inteiras + texto mascarado dos PDFs). Vão SÓ ao modelo: nunca à
    busca, ao PubMed nem ao planejamento; o log leva só contagens e tamanhos.
    so_anexo: o médico não escreveu pergunta ("Analise o anexo."): sem planejamento, busca local, PubMed nem corpus — a
    frase-padrão traria artigo aleatório; o modelo responde só com o anexo e o conhecimento dele."""
    history = history or []
    anexos = anexos or {}
    imagens, pdfs = anexos.get("imagens") or [], anexos.get("pdfs") or []
    _log("start len=", len(query), "hist=", len(history))
    if imagens or pdfs:
        _log("anexos img=", len(imagens), "pdf=", len(pdfs), "kb_img=", anexos.get("kb_img", 0),
             "kb_pdf=", anexos.get("kb_pdf", 0))

    if so_anexo:
        yield from _ask_resposta(query, k, history, contexto, imagens, pdfs, [], [], query)
        return

    # 0) planejamento: escopo + pergunta autônoma + termos em inglês
    plan = _plan(query, history)
    _log("plan medical=", plan["medical"], "terms=", plan["terms_en"][:100])
    if not plan["medical"] and not (imagens or pdfs):   # com anexo segue como pergunta médica
        # fora de escopo: não busca, não grava no corpus e não chama o modelo grande
        yield _sse("insufficient", {"text": synthesize.OUT_OF_SCOPE})
        yield _sse("done", {"insufficient": True, "out_of_scope": True})
        return
    sq, terms = plan.get("standalone") or query, plan.get("terms_en") or ""
    q_en = plan.get("question_en") or sq   # busca vetorial em INGLÊS (mesmo idioma do corpus)
    pool_k = k * 2   # busca mais trechos; depois agrupa por documento

    # 1a) diretrizes brasileiras, em paralelo: a pergunta EM PORTUGUÊS (já mascarada; nunca o perfil do paciente) busca
    #     só nelas. Na busca principal, em inglês, elas quase nunca venciam. Falhou? Segue sem elas.
    fut_br = _BR_POOL.submit(search.br_guidelines, sq)

    # 1) busca local (vetorial com a pergunta, full-text com termos em inglês). Sem termos em inglês (planejamento
    #    falhou): só a vetorial — " " desliga o full-text em search.search, que senão usaria a pergunta em português.
    try:
        res = search.search(q_en, k=pool_k, fts_query=terms or " ")
    except Exception as e:
        _log("search falhou:", str(e)[:200])
        yield _sse("failed", {"message": "Falha ao consultar o servidor. Tente novamente."})
        yield _sse("done", {"insufficient": True})
        return
    _log("searched best_sim=", round(res["best_sim"], 3), "hits=", len(res.get("hits") or []))
    yield _sse("status", {"stage": "searched", "best_sim": round(res["best_sim"], 3)})

    # 2) evidência local fraca → PubMed ao vivo. Só o resultado FILTRADO por
    #    evidência (revisões/diretrizes/metanálises) é gravado no corpus.
    if not terms:
        pass   # sem termos em inglês confiáveis: não vai ao PubMed (português cru traz artigo errado e o grava no corpus)
    elif res["hits"] and FETCH_BLOCK_SIM <= res["best_sim"] < FETCH_SIM:
        _log("evidência local razoável; enriquecendo o corpus em 2º plano")
        threading.Thread(target=_bg_enrich, args=(terms,), daemon=True).start()
    elif res["best_sim"] < FETCH_BLOCK_SIM or not res["hits"]:
        yield _sse("status", {"stage": "fetching"})
        per, vecs, cacheable = [], [], False
        try:
            # 1º termos completos c/ filtro de evidência; se vazio, alarga para os
            # 2 termos centrais; só a busca SEM filtro de evidência não é cacheada
            short = _short_terms(terms, 2)
            per, vecs = ingest.fetch_and_embed(terms + _EVID_FILTER, FETCH_RETMAX, FETCH_MINDATE)
            _log("fetch1 artigos=", len(per))
            if not per and short and short != terms:
                per, vecs = ingest.fetch_and_embed(short + _EVID_FILTER, FETCH_RETMAX, FETCH_MINDATE)
                _log("fetch1b (alargada) artigos=", len(per))
            cacheable = bool(per)
            if not per:
                per, vecs = ingest.fetch_and_embed((short or terms) + _NOT_RETRACTED, FETCH_RETMAX, FETCH_MINDATE)
                _log("fetch2 (não cacheado) artigos=", len(per))
        except Exception as e:
            _log("fetch on-demand falhou:", str(e)[:200])
        if per:
            fresh = _rank_fresh(res.get("qvec"), per, vecs, pool_k)
            if cacheable:
                threading.Thread(target=_safe_persist, args=(per, vecs), daemon=True).start()
            best = max((h["score"] for h in fresh), default=0.0)
            res = {"insufficient": best < search.SIM_THRESHOLD, "best_sim": best,
                   "hits": fresh, "qvec": res.get("qvec")}
        yield _sse("status", {"stage": "refetched", "best_sim": round(res["best_sim"], 3)})

    # NÃO recusamos pergunta clínica por falta de evidência: o modelo usa os
    # trechos quando há e complementa com conhecimento consolidado, sinalizado.
    # corte de relevância: trecho com cosseno abaixo do mínimo não vai ao modelo
    # (nem aparece como fonte). Sem trecho relevante, o modelo responde com
    # conhecimento consolidado e sem citar.
    relevant = [h for h in (res.get("hits") or [])
                if (h.get("cosine_sim") or 0) >= search.REL_FLOOR]
    if len(relevant) < len(res.get("hits") or []):
        _log("descartados por relevância:", len(res.get("hits") or []) - len(relevant))
    docs = _merge_by_doc(relevant, 50)      # todos os documentos relevantes
    recommended = _recommend(docs)
    try:
        br = fut_br.result(timeout=BR_TIMEOUT)
    except Exception as e:
        _log("diretrizes BR falharam:", type(e).__name__)
        br = []
    hits = _com_diretrizes(br, docs, k)      # as diretrizes brasileiras do tema primeiro, depois os k melhores
    _log("diretrizes BR:", sum(1 for h in hits if h.get("br")))
    yield from _ask_resposta(query, k, history, contexto, imagens, pdfs, hits, recommended, sq)


def _ask_resposta(query, k, history, contexto, imagens, pdfs, hits, recommended, sq):
    """Cálculos, montagem da mensagem e streaming validado (com ou sem trechos da busca)."""

    # cálculos determinísticos (ex.: eGFR) — o código calcula, o modelo explica
    try:
        extra = tools.renal_note(sq)
    except Exception as e:
        _log("tools falhou:", str(e)[:150])
        extra = None
    try:
        # IMC e classe, categoria KDIGO, da pergunta e do perfil escolhido: o código classifica, o modelo usa
        fatos = tools.clinical_facts(query + "\n" + (contexto or ""))
    except Exception as e:
        _log("clinical_facts falhou:", type(e).__name__)
        fatos = None
    extra = "\n\n".join(x for x in (fatos, extra) if x) or None
    calculo = extra                                   # só o cálculo do sistema vale como "próprio" nas citações (abaixo)
    if contexto:
        extra = "\n\n".join(x for x in (PACIENTE_DA_CONVERSA + contexto, extra) if x)
    texto_pdfs = "\n\n".join(pdfs)
    if imagens or pdfs:
        partes = ["Anexos do médico nesta pergunta (o texto dos PDFs foi extraído e está sem identificação):"]
        partes += [f"PDF {i}:\n{t}" for i, t in enumerate(pdfs, 1)]
        if imagens:
            partes.append(f"{len(imagens)} imagem(ns) anexada(s) pelo médico (abaixo)")
        extra = "\n\n".join(x for x in (extra, "\n".join(partes)) if x)

    messages, sources = synthesize.build(query, hits, history, extra, imagens=imagens)
    yield _sse("sources", {"sources": sources, "recommended": recommended})

    allowed_ns = set(range(1, len(hits) + 1))
    text_by_n = {i + 1: (h.get("text") or "") for i, h in enumerate(hits)}
    # números que o próprio médico informou / o sistema calculou também valem; os do perfil do paciente NÃO sustentam a
    # citação de um artigo (o "6,9 [1]" perde o [1] se o artigo não diz 6,9)
    own_text = " ".join([query, calculo or "", texto_pdfs] +   # o texto dos PDFs: dados do próprio médico
                        [m["content"] for m in history if m.get("role") == "user"])

    # 3) streaming validado por frase
    buf = validate.SentenceBuffer()
    emitted, cited = [], set()
    st = {"first": False, "sentinel": False, "skipped": 0, "ungrounded": 0, "uncited": 0}

    def _handle(sentence):
        """Valida/ajusta a frase; devolve (evento_sse ou None, parar?)."""
        if not st["first"]:
            st["first"] = True
            if sentence.lstrip().upper().startswith(synthesize.SENTINEL):
                st["sentinel"] = True
                return None, True
        # citação a trecho que não foi enviado: sai só o [n], o texto fica (o pedaço pode ser uma tabela inteira)
        sentence, bad = validate.strip_invalid(sentence, allowed_ns)
        if bad:
            st["skipped"] += len(bad)
        sentence, removed = validate.ground_citations(sentence, text_by_n, own_text)
        if removed:
            st["uncited"] += len(removed)
        # repetir os dados/remédios do próprio paciente (pergunta, histórico, perfil escolhido) não é "sem fonte";
        # contado ANTES de enxugar as citações (a linha da tabela que perde o [n] repetido continua com fonte)
        st["ungrounded"] += validate.ungrounded_lines(sentence, own_text + " " + (contexto or ""))
        sentence, tiradas = validate.thin_citations(sentence)   # sem "[1][2]" em toda célula da tabela
        st["thinned"] = st.get("thinned", 0) + tiradas
        sentence = validate.sem_bastidor(sentence)
        cited.update(validate.citations(sentence))
        emitted.append(sentence)
        return _sse("sentence", {"text": sentence}), False

    fim_llm = {}
    try:
        stop = False
        for delta in llm.stream_chat(messages, max_tokens=config.ASK_MAX_TOKENS,
                                     reasoning=config.ASK_REASONING_EFFORT, verbosity=config.ASK_VERBOSITY,
                                     estado=fim_llm):
            for sentence in buf.feed(delta):
                ev, stop = _handle(sentence)
                if ev:
                    yield ev
                if stop:
                    break
            if stop:
                break
        if not stop:
            tail = buf.flush()
            if tail:
                ev, _ = _handle(tail)
                if ev:
                    yield ev
    except Exception as e:
        _log("stream falhou:", str(e)[:200])
        yield _sse("failed", {"message": "Falha ao gerar a resposta. Tente novamente."})
        yield _sse("done", {"insufficient": True})
        return

    if not emitted:
        msg = synthesize.OUT_OF_SCOPE if st["sentinel"] else synthesize.EMPTY_ANSWER
        yield _sse("insufficient", {"text": msg})
        yield _sse("done", {"insufficient": True})
        return
    if st["uncited"]:
        _log("citações sem respaldo removidas:", st["uncited"])
    if fim_llm.get("fim") == "length":      # cortada pelo limite: não pode passar em silêncio
        _log("resposta cortada pelo limite de tokens (ASK_MAX_TOKENS)")
    yield _sse("done", {"insufficient": False, "cited": sorted(cited),
                        "skipped": st["skipped"], "ungrounded": st["ungrounded"],
                        "citations_removed": st["uncited"],
                        "sig": _answer_sig("".join(emitted))})


@app.post("/ask")
async def ask_post(request: Request):
    """Body: {query, k?, history?[{role,content,sig?}], patient_id?, anexos?[{tipo, dados(base64)}]} → SSE. Só com login."""
    u, err = _auth_or_401(request)
    if err:
        return err
    if _rate_limited(request, "ask"):
        return _too_many()
    # anexos (até 15 MB, em base64): o corpo é lido com teto, para não segurar na memória um envio sem fim
    cl = request.headers.get("content-length") or ""
    if cl.isdigit() and int(cl) > MAX_ASK_BODY:
        return JSONResponse({"error": "anexo_grande"}, status_code=400)
    raw = bytearray()
    async for chunk in request.stream():
        raw.extend(chunk)
        if len(raw) > MAX_ASK_BODY:
            return JSONResponse({"error": "anexo_grande"}, status_code=400)
    try:
        body = json.loads(bytes(raw))
    except Exception:
        body = {}
    del raw
    if not isinstance(body, dict):
        body = {}
    query = str(body.get("query") or "").strip()
    lista = body.pop("anexos", None) or []    # o base64 só fica nesta lista (anexos.prepara o solta ao decodificar)
    if not query and not lista:
        return JSONResponse({"error": "query vazia"}, status_code=400)
    if len(query) > MAX_QUERY_CHARS:
        return JSONResponse({"error": "pergunta muito longa"}, status_code=400)
    try:
        k = max(1, min(int(body.get("k") or 6), 8))
    except (TypeError, ValueError):
        k = 6
    history = _clean_history(body.get("history"))
    # New chat com um paciente escolhido (o seletor "All"): o modelo recebe o perfil SEM nome (o das Possíveis
    # prescrições: sexo, idade, problemas, remédios, alergias, últimos sinais e exames, já por scribe.mask), e a pergunta e
    # o histórico passam por scribe.mask (o médico pode escrever o nome). Só o paciente deste médico e só nas contas
    # liberadas para dado de paciente na IA (as da gravação, como as Possíveis prescrições — RIPD pendente).
    contexto, nome = None, ""
    pid = body.get("patient_id")
    if pid is not None:
        if not scribe_on(u):
            return JSONResponse({"error": "sem acesso"}, status_code=403)
        p = await run_in_threadpool(db.get_patient, u["id"], int(pid)) if _id_ok(pid) else None
        if not p:
            return JSONResponse({"error": "paciente inválido"}, status_code=400)
        contexto = await run_in_threadpool(_ask_perfil, u, p)
        nome = p.get("name") or ""
        query = scribe.mask(query, nome)
        history = [dict(m, content=scribe.mask(m["content"], nome)) for m in history]
    # anexos do "+" (decisão do usuário 16/11/2026): imagem inteira ao modelo; PDF só como texto mascarado (o nome do
    # paciente escolhido + campos "Nome/Paciente"). Nada é guardado nem vai ao log.
    prep, so_anexo = None, False
    if lista:
        n_anexos = len(lista) if isinstance(lista, list) else 0
        vagas = _ANEXO_VAGAS
        # espera a vaga sem prender uma thread: se o médico desistir no meio, nenhuma vaga fica presa
        limite = time.monotonic() + ANEXO_ESPERA
        while not vagas.acquire(blocking=False):
            if time.monotonic() >= limite:
                return JSONResponse({"error": "ocupado"}, status_code=429)
            await asyncio.sleep(0.05)

        estado, trava = {"comecou": False, "solta": False}, threading.Lock()

        def _solta():                                        # a vaga volta uma vez só
            with trava:
                if not estado["solta"]:
                    estado["solta"] = True
                    vagas.release()

        def _prepara(lst):
            with trava:
                if estado["solta"]:                          # o pedido já foi cancelado: não lê sem vaga
                    return None
                estado["comecou"] = True
            try:
                return anexos.prepara(lst, nome)
            finally:
                _solta()                                     # sempre, com erro ou não, quando a leitura acaba de fato
        try:
            prep = await run_in_threadpool(_prepara, lista)
        except anexos.ErroAnexo as e:
            return JSONResponse({"error": e.codigo}, status_code=400)
        finally:
            with trava:
                nao_comecou = not estado["comecou"]
            if nao_comecou:                                  # cancelado antes de a thread começar
                _solta()
            lista = body = None
        if not query:
            # só o anexo: a frase-padrão vai ao modelo, mas não à busca, ao PubMed nem ao corpus (veja _ask_stream)
            query = "Analise o anexo." if n_anexos == 1 else "Analise os anexos."
            so_anexo = True
    return StreamingResponse(_ask_stream(query, k, history, contexto, anexos=prep, so_anexo=so_anexo),
                             media_type="text/event-stream")


def _id_ok(v):
    """Id de paciente vindo da página: só dígitos ASCII, até 9 (str.isdigit aceita "²", que o int() recusa → 500)."""
    return isinstance(v, (int, str)) and not isinstance(v, bool) and bool(re.fullmatch(r"[0-9]{1,9}", str(v)))


def _ask_perfil(u, p):
    """O perfil sem nome do paciente para o assistente (o mesmo das Possíveis prescrições) e o registro do acesso."""
    notes = db.list_notes(u["id"], p["id"], p.get("key"))
    rxs = db.list_receitas(u["id"], p["id"])
    usados = [x.get("nome") or "" for r in rxs if r["status"] == "emitida" for x in r["itens"]]
    texto, _ = prescricao.perfil(p, notes, usados)
    db.log_access(u["id"], "ask_paciente", p["id"], dedupe_minutes=10)
    return texto


@app.post("/followups")
async def followups(request: Request):
    """Sugere 3 perguntas de acompanhamento curtas a partir da última resposta. Só com login."""
    u, err = _auth_or_401(request)
    if err:
        return err
    if _rate_limited(request, "followups"):
        return _too_many()
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}
    query = str(body.get("query") or "").strip()[:MAX_QUERY_CHARS]
    answer = str(body.get("answer") or "").strip()
    if not answer:
        return {"suggestions": []}
    pid = body.get("patient_id")                       # conversa com paciente escolhido: o nome não vai ao modelo
    if pid is not None:
        p = await run_in_threadpool(db.get_patient, u["id"], int(pid)) if _id_ok(pid) else None
        if not p:
            return {"suggestions": []}
        query, answer = scribe.mask(query, p.get("name") or ""), scribe.mask(answer, p.get("name") or "")
    try:
        # a chamada à OpenAI roda fora do laço de eventos: o servidor tem um processo só
        out = (await run_in_threadpool(llm.chat, [
            {"role": "system", "content": "Você gera perguntas de acompanhamento para um "
             "MÉDICO, a partir de uma resposta clínica. Devolva EXATAMENTE 3 perguntas curtas "
             "(máx. 8 palavras cada), clínicas e úteis para aprofundar (ex.: subgrupo, dose, "
             "alternativa, monitorização). Uma por linha, sem numeração, sem aspas."},
            {"role": "user", "content": f"Pergunta: {query}\n\nResposta:\n{answer[:3000]}"}],
            temperature=0.4, max_tokens=80, model=config.OPENAI_FAST_MODEL)).strip()
        sugg = [s.strip(" -•\t").strip() for s in out.splitlines() if s.strip()]
        sugg = [s for s in sugg if 3 <= len(s) <= 90][:3]
        return {"suggestions": sugg}
    except Exception as e:
        print("[followups] falhou:", str(e)[:150], flush=True)
        return {"suggestions": []}


# ===== login do app (Google, escopos básicos) =====
@app.get("/auth/google/login")
def google_login(next: str = ""):
    if not integrations.configured("google"):
        return JSONResponse({"error": "google não configurado"}, status_code=400)
    url, nonce = auth.google_login_start("", next)
    resp = RedirectResponse(url)
    auth.set_oauth_cookie(resp, nonce)
    return resp


def _login_page(erro, nxt=""):
    """Volta para a tela de login com o motivo (e a página de origem, se houver)."""
    q = {"erro": erro}
    nxt = auth.safe_next(nxt)
    if nxt != auth.HOME:
        q["next"] = nxt
    return "/opendoctor-login.html?" + urllib.parse.urlencode(q)


_EMAIL = re.compile(r"[^@\s]{1,64}@[^@\s]{1,255}\.[^@\s.]{2,63}")


@app.post("/auth/google/start")
async def google_start(request: Request):
    """Tela de login: recebe o e-mail no corpo (fora da URL e dos logs) e devolve a URL do Google
    com `login_hint`, para abrir direto nessa conta."""
    if not integrations.configured("google"):
        return JSONResponse({"error": "google não configurado"}, status_code=400)
    try:
        body = await request.json()
        email, nxt = str(body.get("email") or "").strip(), str(body.get("next") or "")
    except Exception:
        email, nxt = "", ""
    if email and not _EMAIL.fullmatch(email):
        return JSONResponse({"error": "e-mail inválido"}, status_code=400)
    url, nonce = auth.google_login_start(email, nxt)
    resp = JSONResponse({"url": url})
    auth.set_oauth_cookie(resp, nonce)
    return resp


# ----- login por e-mail e senha -----
# Tela inicial: e-mail → (tem conta com senha) senha | (conta só Google) Google | (sem conta) cadastro.
# O cadastro e a redefinição de senha exigem um código de 6 dígitos enviado ao e-mail: ninguém cria
# conta (nem troca a senha) de um e-mail que não é seu.
# Cada rota só lê o corpo no laço de eventos; o resto (banco, hash da senha de 600 mil voltas, envio do e-mail,
# paciente de exemplo) roda no threadpool: o servidor tem um processo só e um login não trava os outros médicos.
# No threadpool os pedidos correm juntos, e a trava de 5 senhas erradas, os 30 s entre códigos, as tentativas do
# código e o tíquete de uso único só valem com um pedido por conta de cada vez: _na_vez (por e-mail ou conta).
_CONTA_LOCKS = [threading.RLock() for _ in range(1024)]
_CONTA_SAL = secrets.token_bytes(16)       # de cada processo: ninguém escolhe um e-mail que caia na trava de outra conta
_CONTA_ESPERA_S = 1.0          # quem espera mais que isso desiste: uma rajada numa conta não faz fila no threadpool


def _conta_lock(key):
    """A trava desta conta: pedidos da mesma conta esperam um o outro; os de outras contas, quase nunca."""
    h = hashlib.blake2b(str(key).encode(), key=_CONTA_SAL, digest_size=8).digest()
    return _CONTA_LOCKS[int.from_bytes(h, "big") % len(_CONTA_LOCKS)]


@contextlib.contextmanager
def _na_vez(key):
    """Um pedido desta conta de cada vez. False: outro pedido dela segura a vez há mais de _CONTA_ESPERA_S — a rota
    responde limite_ip (a tela diz para aguardar), sem conferir nada (o botão da tela já evita o clique duplo)."""
    lk = _conta_lock(key)
    ok = lk.acquire(timeout=_CONTA_ESPERA_S)
    try:
        yield ok
    finally:
        if ok:
            lk.release()


async def _body(request):
    """Corpo JSON. Exige Content-Type application/json: um formulário de outro site só consegue mandar
    text/plain/form — sem isso, ele poderia logar a vítima na conta do atacante (login CSRF)."""
    if not (request.headers.get("content-type") or "").lower().startswith("application/json"):
        return {}
    try:
        b = await request.json()
        return b if isinstance(b, dict) else {}
    except Exception:
        return {}


def _err(code, status=400, **extra):
    return JSONResponse(dict({"error": code}, **extra), status_code=status)


def _email_of(b):
    email = str(b.get("email") or "").strip().lower()
    return email if _EMAIL.fullmatch(email) else None


_AUDIT = concurrent.futures.ThreadPoolExecutor(max_workers=2)


def _audit(request, user_id, event, method, dev=None):
    """Registra o acesso (login_events) em segundo plano, sem atrasar o login. Numa entrada por um
    aparelho novo, avisa o dono da conta por e-mail. Falhas só vão para o log."""
    ip, ua = _client_ip(request), request.headers.get("user-agent") or ""
    dev = dev or auth.device_id(request)

    def run():
        try:
            novo = db.record_login(user_id, event, method, ip, ua, auth.device_hash(dev))
            if novo and method in ("senha", "google") and mailer.configured():
                u = db.get_user(user_id)
                if u:
                    mailer.send_new_device(u["email"], u.get("name") or "", auth.device_label(ua), method)
        except Exception as e:
            print("[login] registro de acesso falhou:", str(e)[:200], flush=True)
    _AUDIT.submit(run)


def _device(request, resp):
    """Aparelho deste navegador: o cookie que já tinha ou um novo (renovado a cada entrada)."""
    dev = auth.device_id(request) or secrets.token_urlsafe(24)
    auth.set_device(resp, dev)
    return dev


def _logged(request, user, nxt, method, welcome=False, agenda=False):
    """Resposta de login concluído: cookie de sessão + para onde ir. Registra a entrada. `welcome`: conta que acabou de
    nascer — a sessão leva a marca das boas-vindas (auth.set_session bv), que a agenda mostra quando a conta já usa o app.
    `agenda`: conta nova pelo Google, que segue direto para a permissão do Google Agenda (`agenda` na resposta)."""
    dest = auth.safe_next(nxt)
    out = {"ok": True, "redirect": dest}
    cc = _cc_ao_entrar(user)
    bloqueio = _crm_bloqueio(dict(user, crm_cc=cc))
    if bloqueio:
        out["bloqueio"] = bloqueio                  # a tela de login mostra a espera em vez de abrir o app
    nonce = None
    if agenda and integrations.configured("google"):
        out["agenda"], nonce = _agenda_pede(user, dest)
    resp = JSONResponse(out)
    auth.set_session(resp, user["id"], user.get("sv", 0), cc=cc, bv=welcome)
    if nonce:
        auth.set_oauth_cookie(resp, nonce, auth.CAL_COOKIE)
    _audit(request, user["id"], "entrou", method, _device(request, resp))
    return resp


# ----- conta nova pelo Google: a permissão do Google Agenda logo depois do Registro -----
def _agenda_pede(user, dest):
    """URL do Google para conectar a agenda da conta que acabou de nascer, já aberta na conta dela (login_hint). Vale a
    mesma conferência da conexão em Integrações (nonce neste navegador + a conta logada); `ap` faz o retorno seguir para
    `dest`, como o cadastro seguiria (`_agenda_volta`). Também na conta pendente: a agenda fica pronta para a aprovação."""
    nonce = secrets.token_urlsafe(16)
    state = auth.sign({"k": "cal", "prov": "google", "uid": user["id"], "n": nonce, "ap": 1, "nx": dest})
    return integrations.connect_url("google", state, str(user.get("email") or "")), nonce


def _agenda_volta(payload, u):
    """Fim da permissão da agenda pedida no cadastro: conectada ou não (desmarcou a caixa, cancelou, deu erro), a conta já
    existe e segue para onde o cadastro ia (as boas-vindas vão na sessão e dizem se a agenda está conectada). Conta que
    ainda não usa o app vai à espera do CRM, que leva o destino junto para quando liberar. Sem dizer o motivo: a agenda
    se conecta depois em Integrações."""
    dest = auth.safe_next(payload.get("nx"))
    if u and _crm_bloqueio(u):
        dest = "/opendoctor-login.html?next=" + urllib.parse.quote(dest, safe="")
    return RedirectResponse(dest)


def _send_code(email, purpose, name="", teto=True, modelo=None):
    """Cria e envia um código. Devolve (resposta de erro ou None, segundos até poder reenviar —
    negativo quando não enviou agora porque o código de menos de 30s atrás continua valendo). `teto`: db.new_login_code.
    `modelo`: o texto do e-mail, quando não é o do `purpose` (a conta só Google que cria a 1ª senha)."""
    with _na_vez(email) as vez:                    # dois pedidos juntos não passam ambos pelos 30 s nem pelo limite
        return _send_code_now(email, purpose, name, teto, modelo) if vez else (_err("limite_ip", 429), 0)


def _send_code_now(email, purpose, name, teto=True, modelo=None):
    code = auth.new_code()
    try:
        status, wait = db.new_login_code(email, auth.code_hash(email, code, purpose), teto=teto)
    except Exception as e:
        print("[login] código falhou:", str(e)[:200], flush=True)
        return _err("erro", 500), 0
    if status == "aguarde":
        return None, -wait                         # negativo = não enviou agora (o anterior ainda vale)
    if status == "limite":
        return _err("limite", 429), 0
    try:
        mailer.send_code(email, code, modelo or purpose, name)
    except Exception as e:
        print("[login] envio falhou:", str(e)[:200], flush=True)
        try:
            db.discard_login_code(email)          # sem e-mail enviado, não conta reenvio nem limite
        except Exception:
            pass
        return _err("envio_falhou", 502), 0
    return None, db.CODE_RESEND_S


def _check_code(email, code, purpose, soma=True):
    """None se o código confere; senão a resposta de erro (incorreto / expirado / tentativas). `soma=False`: o aparelho
    conhecido da conta não esbarra no teto de erradas do e-mail (as de outra pessoa não trancam a nova senha do dono)."""
    code = re.sub(r"\D", "", str(code or ""))
    if len(code) != 6:
        return _err("codigo_invalido")
    with _na_vez(email) as vez:                    # as tentativas contam uma de cada vez
        if not vez:
            return _err("limite_ip", 429)
        status, left = db.check_login_code(email, auth.code_hash(email, code, purpose), soma=soma)
    if status == "ok":
        return None
    if status == "bloqueado_email":                # erradas demais somando os códigos do e-mail: um código novo não ajuda
        return _err("tentativas_email", 429)
    return _err({"errado": "codigo_incorreto", "expirado": "codigo_expirado", "bloqueado": "muitas_tentativas"}[status],
                429 if status == "bloqueado" else 400, left=left)


@app.post("/auth/email/check")
async def email_check(request: Request):
    return await run_in_threadpool(_email_check, request, await _body(request))


def _email_check(request, b):
    email = _email_of(b)
    if not email:
        return _err("email_invalido")
    if _rate_limited(request, "login_check"):
        return _err("limite_ip", 429)
    try:
        acc = db.account(email)
    except Exception as e:
        print("[login] check falhou:", str(e)[:200], flush=True)
        return _err("erro", 500)
    return {"exists": acc is not None, "password": bool(acc and acc["password"]), "email_ok": mailer.configured()}


@app.post("/auth/password/login")
async def password_login(request: Request):
    return await run_in_threadpool(_password_login, request, await _body(request))


def _password_login(request, b):
    email, pw = _email_of(b), b.get("password")
    if not email:
        return _err("email_invalido")
    if not isinstance(pw, str) or not pw:
        return _err("senha_vazia")
    if _rate_limited(request, "login_pw"):
        return _err("limite_ip", 429)
    try:
        with _na_vez(email) as vez:                         # a senha seguinte só é conferida depois do erro desta contar
            if not vez:
                return _err("limite_ip", 429)
            info = db.password_login_info(email)
            if not info:
                return _err("sem_conta", 404)
            if not info["hash"]:
                return _err("sem_senha")                    # conta criada pelo Google
            dev = auth.device_id(request)
            if info["locked_s"] > 0 and not (dev and db.device_known(info["id"], auth.device_hash(dev))
                                             and not _rate_limited(request, "login_dev", key=(info["id"], auth.device_hash(dev)))
                                             and auth.check_password(pw, info["hash"])):
                # bloqueada pelos erros: só o aparelho de onde esta conta já entrou passa, com a senha certa (quem sabe só
                # o e-mail não tranca o médico); de outro aparelho, ou com a senha errada, a mesma resposta de sempre
                _audit(request, info["id"], "bloqueado", "senha")
                return _err("bloqueado", 429, minutes=-(-info["locked_s"] // 60))
            if info["locked_s"] <= 0 and not auth.check_password(pw, info["hash"]):
                left, locked = db.login_failed(info["id"])
                _audit(request, info["id"], "bloqueado" if locked else "senha_incorreta", "senha")
                if locked:
                    return _err("bloqueado", 429, minutes=locked // 60)
                return _err("senha_incorreta", 401, left=left)
            if info["locked_s"] <= 0:
                db.login_succeeded(info["id"])          # o aparelho conhecido entra, mas o bloqueio dos outros continua
    except Exception as e:
        print("[login] senha falhou:", str(e)[:200], flush=True)
        return _err("erro", 500)
    return _logged(request, {"id": info["id"], "sv": info["sv"], "crm_status": info.get("crm_status"),
                             "crm_fonte": info.get("crm_fonte"), "crm_dispensado": info.get("crm_dispensado")},
                   b.get("next"), "senha")


# ----- Registro profissional: só médicos criam conta (docs/cadastro-crm.md) -----
# O cadastro (e-mail e senha, ou Google com conta nova) pede nome completo, CPF, nascimento, CRM e UF. Com a chave do
# CFM (CFM_CHAVE), o web service oficial confere tudo ANTES de a conta existir: Consultar (situação regular e o nome) e
# Validar (CPF + nascimento são do médico daquele CRM). Sem a chave, ou com o CFM fora do ar, a conta nasce pendente e um
# administrador aprova à mão. O CPF e a data de nascimento vão só ao CFM: não entram em banco, log, tíquete nem e-mail.

def _crm_a_confirmar(user):
    """Conta aprovada à mão (crm_fonte 'manual') que confirma o CPF e o nascimento no CFM agora que há a chave. É pedido
    ao entrar (marca na sessão, _logged), não no meio de uma sessão aberta. A que um administrador liberou sem confirmar
    (crm_dispensado, página de cadastros) nunca é pedida, e a marca das sessões abertas dela deixa de valer."""
    return (bool(user) and user.get("crm_status") == "verificado" and user.get("crm_fonte") == "manual"
            and not user.get("crm_dispensado") and cfm.configured())


def _cc_ao_entrar(user):
    """A sessão que nasce agora leva a marca de confirmar ("cc")? A da conta aprovada à mão, se já há a chave do CFM; e a
    da conta pendente com a chave no ar: aprovada à mão no meio desta sessão, ela confirma o CPF e o nascimento antes de
    abrir o app (senão o cadastro que não passou no Validar e ficou pendente entraria só com a aprovação do nome e do CRM)."""
    return _crm_a_confirmar(user) or (bool(user) and user.get("crm_status") == "pendente" and cfm.configured())


def _crm_bloqueio(user):
    """Por que esta conta ainda não usa o app (None = liberada). Conta sem crm_status é anterior a esta regra e segue
    como sempre. A aprovada à mão só é barrada ('crm_confirmar') na sessão que nasceu pedindo a confirmação (auth: "cc");
    se o CFM não responder, a sessão segue sem a marca e o pedido volta no próximo login (_crm_confirmar)."""
    if not user:
        return None
    st = user.get("crm_status")
    if st is None:
        return None
    if st == "verificado":
        return "crm_confirmar" if user.get("crm_cc") and _crm_a_confirmar(user) else None
    return "crm_recusado" if st == "recusado" else "crm_pendente"     # pendente (ou qualquer outro valor): fechado


def _valid_name(raw):
    name = " ".join(str(raw or "").split())
    return name if 2 <= len(name) <= 120 else None


def _nome_completo(raw):
    """Nome completo (pelo menos 2 palavras, sem contar 'de', 'da'… nem 'Dr.'), só com letras, espaço, ' . e -.
    Em NFC: o nome colado com o acento separado da letra (PDF, macOS) vale como o digitado."""
    name = _valid_name(unicodedata.normalize("NFC", str(raw or "")))
    if not name or not all(c.isalpha() or c in " '’‘`´.-" for c in name) or len(cfm.palavras(name)) < 2:
        return None
    return name


def _nascimento(raw):
    """'DD/MM/AAAA' (ou AAAA-MM-DD) de uma data real e de quem tem entre 20 e 100 anos → 'DD/MM/AAAA', senão None."""
    v = str(raw or "").strip()
    m = re.fullmatch(r"(\d{2})/(\d{2})/(\d{4})", v) or re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})", v)
    if not m:
        return None
    d, mo, y = (m.group(1), m.group(2), m.group(3)) if "/" in v else (m.group(3), m.group(2), m.group(1))
    try:
        dt = datetime.date(int(y), int(mo), int(d))
    except ValueError:
        return None
    hoje = datetime.date.today()
    idade = hoje.year - dt.year - ((hoje.month, hoje.day) < (dt.month, dt.day))
    return dt.strftime("%d/%m/%Y") if 20 <= idade <= 100 else None


def _registro(b):
    """Campos do Registro profissional: ({nome, cpf, nascimento, crm, uf}, None) ou (None, resposta de erro do campo)."""
    nome = _nome_completo(b.get("nome") or b.get("name"))
    if not nome:
        return None, _err("nome")
    cpf = re.sub(r"\D", "", str(b.get("cpf") or ""))
    if not _cpf_ok(cpf):
        return None, _err("cpf")
    nasc = _nascimento(b.get("nascimento"))
    if not nasc:
        return None, _err("nascimento")
    digitos, uf = cfm.separa_crm(b.get("crm"), b.get("uf"))
    crm = cfm.crm_numero(digitos)
    if not crm:
        return None, _err("crm")
    if uf not in cfm.UFS:
        return None, _err("uf")
    return {"nome": nome, "cpf": cpf, "nascimento": nasc, "crm": crm, "uf": uf}, None


CRM_TENTATIVAS = (5, 24 * 3600)     # conferências no CFM por CRM/UF, de qualquer IP (contador no banco: vários processos)
CONF_FALHAS = (5, 24 * 3600)        # CPF/nascimento que não bateram na confirmação de uma conta aprovada à mão


def _crm_decide(r):
    """Confere o registro no CFM. Devolve ({crm, uf, status, fonte, situacao}, None) para criar a conta, ou
    (None, resposta) para recusar o cadastro com o motivo. Recusa só o que é claro (CRM não encontrado, situação
    irregular, nome diferente, CPF/nascimento que não batem); CFM sem chave, fora do ar ou com erro passageiro → pendente.
    Cada CRM/UF tem poucas conferências por dia, valendo para qualquer IP (CRM_TENTATIVAS): passou disso, a conta fica
    pendente sem chamar o CFM — o cadastro não vira um jeito de testar datas de nascimento até achar a certa.
    CRM que outra conta já usa também fica pendente: alguém com os dados de um médico não abre uma 2ª conta sozinho
    (conferido aqui e, de novo e sem corrida, na hora de criar a conta: db._crm_decisao)."""
    dec = {"crm": r["crm"], "uf": r["uf"], "status": "pendente", "fonte": None, "situacao": None}
    if cfm.configured():
        if not db.cfm_tentativa_usa(f"crm:{r['uf']}:{r['crm']}", *CRM_TENTATIVAS):
            print("[cadastro] limite de conferências deste CRM: fica pendente", flush=True)
            return dec, None
        c = cfm.consultar(r["crm"], r["uf"])
        if c["status"] == "nao_encontrado":
            return None, _err("crm_nao_encontrado")
        _cfm_alerta(c)
        if c["status"] == "ok":
            med = c["medico"]
            dec["situacao"] = med["situacao"]
            if med["situacao"] != cfm.REGULAR:
                return None, _err("crm_irregular")
            if not cfm.nome_confere(r["nome"], med["nome"]):
                return None, _err("crm_nome")
            v = cfm.validar(r["crm"], r["uf"], r["cpf"], r["nascimento"])
            if v["status"] == "ok" and not v["valido"]:
                return None, _err("crm_dados")
            _cfm_alerta(v)
            if v["status"] == "ok":
                dec.update(status="verificado", fonte="cfm")
    if dec["status"] == "verificado" and db.crm_in_use(r["crm"], r["uf"]):
        dec.update(status="pendente", fonte=None)
    return dec, None


_CFM_ALERTA = {"t": 0.0}
_CFM_ALERTA_LOCK = threading.Lock()
CFM_ALERTA_S = 12 * 3600            # um e-mail a cada 12 h, no máximo, enquanto a chave continuar recusada


def _cfm_alerta(r):
    """Chave do CFM recusada (3010: inválida ou vencida — o contrato é anual): vai para o log e, no máximo a cada 12 h,
    avisa os administradores por e-mail. Enquanto isso o cadastro fica pendente e a confirmação é adiada."""
    if (r or {}).get("codigo") != "3010":
        return
    print("[cfm] chave recusada (3010): confira CFM_CHAVE no Render", flush=True)
    admins = auth.admin_emails()
    with _CFM_ALERTA_LOCK:
        if time.time() - _CFM_ALERTA["t"] < CFM_ALERTA_S or not admins or not mailer.configured():
            return
        _CFM_ALERTA["t"] = time.time()

    def run():
        try:
            mailer.send_cfm_alerta(admins)
        except Exception as e:
            print("[cfm] aviso da chave falhou:", str(e)[:200], flush=True)
            with _CFM_ALERTA_LOCK:
                _CFM_ALERTA["t"] = 0.0          # nenhum administrador recebeu: o próximo 3010 tenta de novo
    _AUDIT.submit(run)


def _avisa_pendente(user, nome, crm, uf):
    """Conta criada pendente (pela decisão do cadastro ou pelo CRM repetido na hora de criar): avisa os administradores
    por e-mail (em segundo plano; falha só vai para o log)."""
    admins = auth.admin_emails()
    if (user or {}).get("crm_status") != "pendente" or not mailer.configured() or not admins:
        return

    def run():
        try:
            mailer.send_crm_pending(admins, nome, crm, uf)
        except Exception as e:
            print("[cadastro] aviso de pendente falhou:", str(e)[:200], flush=True)
    _AUDIT.submit(run)


@app.post("/auth/signup/start")
async def signup_start(request: Request):
    """Senha + Registro profissional → confere o CRM e envia o código de confirmação. A conta só é criada no /verify."""
    return await run_in_threadpool(_signup_start, request, await _body(request))


def _signup_start(request, b):
    email, pw = _email_of(b), b.get("password")
    if not email:
        return _err("email_invalido")
    if auth.password_problems(pw):
        return _err("senha_fraca", rules=auth.password_problems(pw))
    reg, bad = _registro(b)
    if bad:
        return bad
    if not mailer.configured():
        return _err("email_indisponivel", 503)
    if _rate_limited(request, "login_code"):
        return _err("limite_ip", 429)
    try:
        if db.account(email) is not None:
            return _err("conta_existe", 409)
    except Exception as e:
        print("[login] cadastro falhou:", str(e)[:200], flush=True)
        return _err("erro", 500)
    chave = _codigo_email(request, email)
    if chave is None:
        return _err("limite", 429)
    if _rate_limited(request, "cfm"):
        _rl_undo("codigo_email", chave)
        return _err("limite_ip", 429)
    try:
        dec, recusa = _crm_decide(reg)
    except Exception as e:
        print("[cadastro] conferência do CRM falhou:", type(e).__name__, flush=True)
        _rl_undo("codigo_email", chave)
        return _err("erro", 500)
    if recusa:
        _rl_undo("codigo_email", chave)
        return recusa
    fail, wait = _send_code(email, "signup", reg["nome"])
    if fail or wait <= 0:
        _rl_undo("codigo_email", chave)               # não enviou (o código de agora há pouco ainda vale)
    if fail:
        return fail
    # os dados esperam a confirmação num tíquete assinado (30 min), não no banco; o CPF e o nascimento não vão nele
    ticket = auth.sign({"k": "signup", "email": email, "name": reg["nome"], "ph": auth.hash_password(pw), "crm": dec})
    return {"ok": True, "ticket": ticket, "resend_in": abs(wait), "sent": wait > 0}


def _signup_ticket(b):
    t = auth.unsign(str(b.get("ticket") or ""), 30 * 60)
    return t if t and t.get("k") == "signup" and t.get("email") and t.get("ph") else None


@app.post("/auth/signup/resend")
async def signup_resend(request: Request):
    return await run_in_threadpool(_signup_resend, request, await _body(request))


def _signup_resend(request, b):
    t = _signup_ticket(b)
    if not t:
        return _err("sessao_expirada")
    if _rate_limited(request, "login_code"):
        return _err("limite_ip", 429)
    chave = _codigo_email(request, t["email"])
    if chave is None:
        return _err("limite", 429)
    fail, wait = _send_code(t["email"], "signup", t.get("name", ""))
    if fail or wait <= 0:
        _rl_undo("codigo_email", chave)
    return fail or {"ok": True, "resend_in": abs(wait), "sent": wait > 0}


@app.post("/auth/signup/verify")
async def signup_verify(request: Request):
    return await run_in_threadpool(_signup_verify, request, await _body(request))


def _signup_verify(request, b):
    t = _signup_ticket(b)
    dec = (t or {}).get("crm")
    if not t or not isinstance(dec, dict) or dec.get("status") not in ("pendente", "verificado"):
        return _err("sessao_expirada")         # tíquete de antes do Registro profissional: refaz o cadastro
    if _rate_limited(request, "login_verify"):
        return _err("limite_ip", 429)
    try:
        with _na_vez(t["email"]) as vez:            # "novo" vale para um só dos pedidos juntos
            if not vez:
                return _err("limite_ip", 429)
            bad = _check_code(t["email"], b.get("code"), "signup")
            if bad:
                return bad
            novo = db.user_by_email(t["email"]) is None
            user = db.create_email_user(t["email"], t.get("name"), t["ph"], crm=dec if novo else None,
                                        so_existente=not novo)
            if not user:
                return _err("sessao_expirada")      # a conta foi excluída no meio do caminho: refaz o cadastro
    except Exception as e:
        print("[login] confirmação falhou:", str(e)[:200], flush=True)
        return _err("erro", 500)
    if novo:
        exemplo.seed_safe(user["id"])                   # conta nova: paciente de exemplo (fictícia)
        _avisa_pendente(user, t.get("name"), dec.get("crm"), dec.get("uf"))
    return _logged(request, user, b.get("next"), "cadastro", welcome=True)


# ----- conta nova pelo Google: o Registro profissional antes de a conta existir -----
GREG_COOKIE = "od_greg"
GREG_MAX_AGE = 15 * 60


def _google_registro(request):
    """Perfil Google guardado no retorno do login de um e-mail sem conta (cookie assinado deste navegador, 15 min).
    Só vale o que leva a marca de e-mail confirmado pelo Google (`ev`): o retorno recusa os outros, e um cookie de antes
    dessa conferência não cria conta (refaz-se o login pelo Google)."""
    t = auth.unsign(request.cookies.get(GREG_COOKIE) or "", GREG_MAX_AGE)
    return t if t and t.get("k") == "greg" and t.get("email") and t.get("ev") == 1 else None


@app.post("/auth/google/registro")
async def google_registro(request: Request):
    """Registro profissional de quem entrou pelo Google sem conta: confere o CRM e só então cria a conta. O e-mail já foi
    confirmado pelo Google (sem código). Devolve só ok/erro e para onde ir."""
    return await run_in_threadpool(_google_registro_cria, request, await _body(request))


@app.post("/auth/google/registro/cancelar")
async def google_registro_cancelar(request: Request):
    """A seta que desiste do cadastro pelo Google: o perfil guardado sai do navegador (ninguém cria a conta deste e-mail
    depois, nem num F5 da entrada antiga do histórico). Não lê nem devolve dado."""
    b = await _body(request)                             # só JSON, como os outros POST de /auth/
    t = _google_registro(request)
    resp = JSONResponse({"ok": True})
    if t is not None and _mesmo_r(b.get("r"), t.get("r")):   # o perfil de outra aba (ou de um pedido sem ele) fica
        resp.delete_cookie(GREG_COOKIE, path="/auth/")
    return resp


def _mesmo_r(a, b):
    return hmac.compare_digest(str(a or "").encode(), str(b or "").encode())


def _google_registro_cria(request, b):
    t = _google_registro(request)
    if not t:
        return _err("sessao_expirada")
    if not _mesmo_r(b.get("r"), t.get("r")):
        return _err("google_outra_aba")                  # o Registro desta aba é de outra volta do Google (outra aba)
    reg, bad = _registro(b)
    if bad:
        return bad
    if _rate_limited(request, "cfm"):
        return _err("limite_ip", 429)
    email = str(t["email"]).strip().lower()
    try:
        with _na_vez(email) as vez:
            if not vez:
                return _err("limite_ip", 429)
            if db.user_by_email(email) is not None or db.user_by_google_sub(t.get("sub")) is not None:
                # a conta passou a existir no meio do caminho (o e-mail, ou esta conta Google com outro e-mail): o tíquete
                # só cria conta, nunca entra numa que já existe (uma cópia dele valeria como login por 15 min). Entra-se
                # de novo pelo Google, como conta existente
                resp = _err("sessao_expirada")
                resp.delete_cookie(GREG_COOKIE, path="/auth/")
                return resp
            dec, recusa = _crm_decide(reg)
            if recusa:
                return recusa
            user = db.upsert_user(email, reg["nome"], t.get("pic"), t.get("sub"), crm=dec)
    except Exception as e:
        print("[auth] registro Google falhou:", type(e).__name__, flush=True)
        return _err("erro", 500)
    exemplo.seed_safe(user["id"])                        # conta nova: paciente de exemplo (fictícia)
    _avisa_pendente(user, reg["nome"], dec.get("crm"), dec.get("uf"))
    resp = _logged(request, user, t.get("nx"), "cadastro", welcome=True, agenda=True)
    resp.delete_cookie(GREG_COOKIE, path="/auth/")
    return resp


# ----- conta aprovada à mão: confirma o CPF e o nascimento no CFM quando a chave existir -----
@app.post("/auth/crm/confirmar")
async def crm_confirmar(request: Request):
    """Uma vez só, para a conta aprovada à mão (crm_fonte 'manual') quando há a chave do CFM: Validar com o CPF e o
    nascimento. Exige a sessão; devolve só ok/erro e para onde ir."""
    return await run_in_threadpool(_crm_confirmar, request, await _body(request))


def _crm_confirmar(request, b):
    u, err = _auth_or_401(request)
    if err:
        return err
    if _crm_bloqueio(u) != "crm_confirmar":
        return {"ok": True, "redirect": auth.safe_next(b.get("next"))}        # nada a confirmar
    cpf = re.sub(r"\D", "", str(b.get("cpf") or ""))
    if not _cpf_ok(cpf):
        return _err("cpf")
    nasc = _nascimento(b.get("nascimento"))
    if not nasc:
        return _err("nascimento")
    falhas = "conf:" + u["id"]
    try:
        with _na_vez(falhas) as vez:           # duas tentativas juntas não passam ambas pelo limite de CPFs errados
            if not vez:
                return _err("limite_ip", 429)
            # limite por conta (não por IP: os colegas da mesma clínica não gastam o dela), só dos que não bateram
            if db.cfm_tentativas(falhas, CONF_FALHAS[1]) >= CONF_FALHAS[0]:
                return _err("limite_conta", 429)
            m = db.get_medico(u["id"]) or {}
            v = cfm.validar(m.get("crm") or "", m.get("crm_uf") or "", cpf, nasc)
            if v["status"] == "ok" and not v["valido"]:
                # o "false" vem também com a chave errada ou vencida (sem código, manual do CFM): o Consultar, com a mesma
                # chave, separa. Respondeu (médico achado ou CRM que não existe): é "não bateu"; senão, o CFM não respondeu
                c = cfm.consultar(m.get("crm") or "", m.get("crm_uf") or "")
                if c["status"] != "indisponivel":
                    db.cfm_tentativa_registra(falhas)
                    return _err("crm_dados")              # não bateu: a confirmação continua pedida
                v = c
            if v["status"] == "ok":
                db.crm_confirmed(u["id"])
                out = {"ok": True, "redirect": auth.safe_next(b.get("next"))}
            else:
                # o CFM não respondeu (fora do ar, erro passageiro repetido, chave errada ou vencida): a conta já foi
                # aprovada por um administrador, então esta sessão segue; a confirmação volta a ser pedida no próximo login
                _cfm_alerta(v)
                print("[cadastro] confirmação adiada: CFM", v.get("codigo"), flush=True)
                out = {"ok": True, "redirect": auth.safe_next(b.get("next")), "adiado": True}
    except Exception as e:
        print("[cadastro] confirmação do CRM falhou:", type(e).__name__, flush=True)
        return _err("erro", 500)
    resp = JSONResponse(out)
    auth.set_session(resp, u["id"], u.get("sv", 0), bv=bool(u.get("boas_vindas")))   # a mesma sessão, sem a marca de confirmar
    return resp


@app.post("/auth/password/forgot")
async def password_forgot(request: Request):
    """Envia o código para criar uma nova senha (também serve para conta só Google criar uma senha)."""
    return await run_in_threadpool(_password_forgot, request, await _body(request))


def _password_forgot(request, b):
    email = _email_of(b)
    if not email:
        return _err("email_invalido")
    if not mailer.configured():
        return _err("email_indisponivel", 503)
    if _rate_limited(request, "login_code"):
        return _err("limite_ip", 429)
    try:
        acc = db.user_by_email(email)
    except Exception as e:
        print("[login] esqueci falhou:", str(e)[:200], flush=True)
        return _err("erro", 500)
    wait = db.CODE_RESEND_S
    if acc:
        # o aparelho de onde a conta já entrou fica fora dos limites do e-mail: quem sabe só o e-mail não gasta os códigos
        # do dono. Os outros: 5 por hora deste IP para este e-mail, e o teto do e-mail (db)
        dev = auth.device_id(request)
        try:
            conhecido = bool(dev) and db.device_known(acc["id"], auth.device_hash(dev))
        except Exception:
            conhecido = False
        k = (acc["id"], auth.device_hash(dev)) if conhecido else None
        if k and _rate_limited(request, "codigo_dev", key=k):
            conhecido, k = False, None                    # passou dos códigos dele: valem os limites do e-mail
        chave = None if conhecido else _codigo_email(request, email)
        if not conhecido and chave is None:
            return _err("limite", 429)
        try:
            tem_senha = bool((db.account(email) or {}).get("password"))
        except Exception:
            tem_senha = True                              # na dúvida, o texto de sempre
        fail, wait = _send_code(email, "reset", acc.get("name") or "", teto=not conhecido,
                                modelo=None if tem_senha else "reset_criar")
        if chave and (fail or wait <= 0):
            _rl_undo("codigo_email", chave)           # não enviou: não conta
        if k and (fail or wait <= 0):
            _rl_undo("codigo_dev", k)
        if fail:
            return fail
    return {"ok": True, "resend_in": abs(wait), "sent": wait > 0}


@app.post("/auth/password/reset/verify")
async def password_reset_verify(request: Request):
    """Etapa 1 da nova senha: confere o código e devolve um tíquete (15 min) para escolher a senha."""
    return await run_in_threadpool(_password_reset_verify, request, await _body(request))


def _password_reset_verify(request, b):
    email = _email_of(b)
    if not email:
        return _err("email_invalido")
    if _rate_limited(request, "login_verify"):
        return _err("limite_ip", 429)
    try:
        acc = db.user_by_email(email)
        dev = auth.device_id(request)
        conhecido = bool(acc and dev) and db.device_known(acc["id"], auth.device_hash(dev))
        k = (acc["id"], auth.device_hash(dev)) if conhecido else None
        if k:
            hora, dia = _rate_limited(request, "reset_dev", key=k), _rate_limited(request, "reset_dev_dia", key=k)
            conhecido = not (hora or dia)                 # passou do orçamento dele: vale o teto do e-mail
        bad = _check_code(email, b.get("code"), "reset", soma=not conhecido)
        if k and conhecido and not bad:
            _rl_undo("reset_dev", k); _rl_undo("reset_dev_dia", k)   # só as erradas contam
        if bad:
            return bad
        tinha = bool((db.account(email) or {}).get("password")) if acc else False
    except Exception as e:
        print("[login] código de redefinição falhou:", str(e)[:200], flush=True)
        return _err("erro", 500)
    if not acc:
        return _err("codigo_expirado")
    # a versão da sessão vai no tíquete: depois que a senha muda, ele não serve mais (uso único). `pw`: a conta já tinha
    # senha (o aviso diz "alterada"; a conta só Google que cria a primeira ganha o "criada")
    return {"ok": True, "ticket": auth.sign({"k": "reset", "uid": acc["id"], "sv": acc.get("sv", 0), "pw": int(tinha)})}


@app.post("/auth/password/reset")
async def password_reset(request: Request):
    """Etapa 2: nova senha com o tíquete da etapa 1."""
    return await run_in_threadpool(_password_reset, request, await _body(request))


def _password_reset(request, b):
    pw = b.get("password")
    t = auth.unsign(str(b.get("ticket") or ""), 15 * 60)
    if not t or t.get("k") != "reset" or not t.get("uid"):
        return _err("sessao_expirada")
    if auth.password_problems(pw):
        return _err("senha_fraca", rules=auth.password_problems(pw))
    try:
        usado = lambda c: not c or int(c.get("sv") or 0) != int(t.get("sv") or 0)   # noqa: E731
        if usado(db.get_user(t["uid"])):
            return _err("sessao_expirada")                   # tíquete já usado (a senha já mudou): nem calcula o hash
        with _na_vez(f"uid:{t['uid']}") as vez:             # pedidos juntos com o mesmo tíquete: um só calcula e troca
            if not vez:
                return _err("limite_ip", 429)
            if usado(db.get_user(t["uid"])):
                return _err("sessao_expirada")
            user = db.set_password(t["uid"], auth.hash_password(pw), int(t.get("sv") or 0))
            if not user:
                return _err("sessao_expirada")               # outro processo usou o tíquete antes (o banco conferiu)
    except Exception as e:
        print("[login] redefinição falhou:", str(e)[:200], flush=True)
        return _err("erro", 500)
    try:
        mailer.send_password_changed(user["email"], user.get("name") or "",
                                     criada=t.get("pw") == 0)            # aviso; falha não desfaz a troca
    except Exception as e:
        print("[login] aviso de senha alterada falhou:", str(e)[:200], flush=True)
    return _logged(request, user, b.get("next"), "nova_senha")


@app.get("/auth/logout")
def logout(request: Request):
    resp = RedirectResponse("/opendoctor-login.html")
    if (request.headers.get("sec-fetch-site") or "same-origin") not in ("same-origin", "none"):
        # link, imagem ou redirecionamento vindo de outro site: não desloga nem apaga os rascunhos deste navegador
        return resp
    auth.clear_session(resp)
    # o cadastro pelo Google que ficou no meio e as conexões começadas não servem a quem entrar depois neste navegador
    for c in (GREG_COOKIE, auth.OAUTH_COOKIE, auth.CAL_COOKIE):
        resp.delete_cookie(c, path="/auth/")
    # apaga o que o app guardou neste navegador (rascunhos do prontuário, conversas) — LGPD
    resp.headers["Clear-Site-Data"] = '"storage"'
    return resp


def scribe_on(user):
    """A conta tem a gravação real da consulta? (SCRIBE_OFF desliga para todos na hora.)"""
    if not user or config.SCRIBE_OFF:
        return False
    return config.SCRIBE_ALL or str(user.get("email") or "").lower() in config.SCRIBE_EMAILS


@app.get("/me")
def me(request: Request):
    u = auth.current_user(request)
    if getattr(request.state, "od_user_erro", False):
        # a sessão não pôde ser lida (banco fora do ar): nem "logado" nem "saiu" — a tela de espera confere de novo
        return JSONResponse({"error": "indisponivel"}, status_code=503)
    on = scribe_on(u)
    bloqueio = _crm_bloqueio(u)
    bv = bool(u and u.get("boas_vindas")) and not bloqueio     # conta nova que já usa o app e ainda não viu as boas-vindas
    if u:
        u = {k: v for k, v in u.items() if k not in ("sv", "crm_cc", "crm_dispensado", "boas_vindas")}
    return {"logged_in": bool(u), "user": u, "scribe": on, "bloqueio": bloqueio, "boas_vindas": bv}


@app.post("/me/boas-vindas")
def me_boas_vindas(request: Request):
    """A agenda mostrou as boas-vindas: a mesma sessão, sem a marca (elas não voltam ao recarregar). Sem dado nenhum."""
    u, err = _auth_or_401(request)
    if err:
        return err
    resp = JSONResponse({"ok": True})
    if u.get("boas_vindas"):
        auth.set_session(resp, u["id"], u.get("sv", 0), cc=bool(u.get("crm_cc")))
    return resp


@app.post("/me/excluir")
async def me_excluir(request: Request):
    """Excluir a conta (Perfil), com o e-mail da conta digitado como confirmação (db.excluir_conta: a conta é encerrada e
    o prontuário fica pelo prazo legal; o áudio guardado das gravações sai). Só a conta da sessão; pedido de outro site não passa (JSON e Sec-Fetch-Site)."""
    u, err = _auth_or_401(request)
    if err:
        return err
    if (request.headers.get("sec-fetch-site") or "same-origin") != "same-origin":
        return _err("origem", 403)
    return await run_in_threadpool(_me_excluir, request, u, await _body(request))


def _me_excluir(request, u, b):
    if _rate_limited(request, "excluir_conta", key=u["id"]):
        return _err("limite_ip", 429)
    email = str(u.get("email") or "").strip().lower()
    digitado = str(b.get("email") or "").strip().lower()
    if not email or not hmac.compare_digest(digitado.encode(), email.encode()):
        return _err("email_nao_confere")
    try:
        # um pedido de cada vez com o login, o código e a nova senha desta conta (as chaves deles)
        with _na_vez(email) as vez, _na_vez("uid:" + u["id"]) as vez_uid:
            if not (vez and vez_uid):
                return _err("limite_ip", 429)
            r = db.excluir_conta(u["id"], email)
    except db.MigracaoPendente:
        print("[conta] exclusão sem a migração 0020", flush=True)
        return _err("indisponivel", 503)
    except Exception as e:
        print("[conta] exclusão falhou:", type(e).__name__, flush=True)
        return _err("erro", 500)
    if not r:
        return _err("email_nao_confere")              # já excluída (outro pedido) ou o e-mail não é mais o da conta
    print("[conta] excluída", flush=True)
    if mailer.configured():
        try:
            mailer.send_account_deleted(r["email"], r.get("name") or "")   # aviso; a falha não desfaz a exclusão
        except Exception as e:
            print("[conta] aviso da exclusão falhou:", type(e).__name__, flush=True)
    # este navegador sai como no Sair (a página ainda passa por /auth/logout, que repete isto)
    resp = JSONResponse({"ok": True})
    auth.clear_session(resp)
    for c in (GREG_COOKIE, auth.OAUTH_COOKIE, auth.CAL_COOKIE):
        resp.delete_cookie(c, path="/auth/")
    resp.headers["Clear-Site-Data"] = '"storage"'
    return resp


# ===== integrações de calendário (OAuth, por usuário) =====
@app.get("/integrations/status")
def integrations_status(request: Request):
    u = auth.current_user(request)
    out = integrations.status(u["id"] if u else None)
    return {"logged_in": bool(u), "providers": out}


@app.get("/integrations/{provider}/connect")
def integrations_connect(provider: str, request: Request):
    if provider not in integrations.PROVIDERS:
        return JSONResponse({"error": "provedor inválido"}, status_code=404)
    if not integrations.configured(provider):
        return JSONResponse({"error": f"{provider} não configurado"}, status_code=400)
    u = auth.current_user(request)
    if not u:
        # precisa estar logado para conectar um calendário a uma conta
        return RedirectResponse("/opendoctor-login.html?next=" + urllib.parse.quote("/opendoctor-integracao.html", safe=""))
    # o retorno só vale neste navegador (nonce no cookie) e para quem está logado nele — senão um link de
    # conexão gerado por outra pessoa gravaria a agenda da vítima na conta dela
    nonce = secrets.token_urlsafe(16)
    state = auth.sign({"k": "cal", "prov": provider, "uid": u["id"], "n": nonce})
    resp = RedirectResponse(integrations.connect_url(provider, state))
    auth.set_oauth_cookie(resp, nonce, auth.CAL_COOKIE)
    return resp


@app.get("/auth/{provider}/callback")
def auth_callback(provider: str, request: Request, code: str = "", state: str = "", error: str = ""):
    """Callback único por provedor: distingue login x conexão de calendário pelo `state`."""
    payload = auth.unsign(state, auth.STATE_MAX_AGE) if state else None
    velho = auth.unsign(state) if state and not payload else None
    if (velho or {}).get("k") == "cal" and velho.get("ap") == 1:
        # passou mais de 15 min na tela do Google da agenda do cadastro: nada é gravado (o prazo vale), mas a conta já
        # existe e segue para onde ia, como quem não deu a agenda — o state vencido só escolhe o destino
        resp = _agenda_volta(velho, auth.current_user(request))
        resp.delete_cookie(auth.CAL_COOKIE, path="/auth/")
        return resp
    if error or not code or not payload:
        if (payload or {}).get("k") == "cal":
            if payload.get("ap") == 1:                 # não quis dar a agenda no cadastro: a conta segue sem ela
                resp = _agenda_volta(payload, auth.current_user(request))
                resp.delete_cookie(auth.CAL_COOKIE, path="/auth/")
                return resp
            return RedirectResponse("/opendoctor-integracao.html?erro=" + urllib.parse.quote(error or "sem_code"))
        # cancelou na tela do Google → aviso simples; o resto é erro de conexão
        return RedirectResponse(_login_page("cancelado" if error == "access_denied" else "conexao",
                                            (payload or {}).get("nx", "")))

    # --- login do app (só Google) ---
    if payload.get("k") == "login":
        if not auth.login_nonce_ok(request, payload):
            # retorno que não começou neste navegador (ou começou em outra aba): não loga
            resp = RedirectResponse(_login_page("conexao", payload.get("nx", "")))
            resp.delete_cookie(auth.OAUTH_COOKIE, path="/auth/")
            return resp
        try:
            info = auth.exchange_login(code)
            email = str(info["email"]).strip().lower()
            if info.get("email_verified") is not True:
                # o Google não confirmou que o e-mail é do dono da conta Google (conta criada com um e-mail de fora que
                # nunca foi confirmado): não entra numa conta com esse e-mail nem cria uma — senão bastaria abrir uma
                # conta Google com o e-mail de um médico para entrar na conta dele. O e-mail não vai para o log
                print("[auth] login Google recusado: e-mail não verificado pelo Google", flush=True)
                resp = RedirectResponse(_login_page("google_nao_verificado", payload.get("nx", "")))
                resp.delete_cookie(auth.OAUTH_COOKIE, path="/auth/")
                return resp
            conta = db.user_by_email(email)
            sem_conta = conta is None
            pelo_sub = db.user_by_google_sub(info.get("sub"))
            if pelo_sub is not None and (sem_conta or pelo_sub["id"] != conta["id"]):
                # esta conta Google já é de uma conta do OpenDoctor, com o e-mail de antes (o e-mail mudou no Google): nem
                # o Registro de uma conta nova (o CPF iria ao CFM e a conta não seria criada: google_sub é único), nem
                # entrar sozinho na outra — entra-se com o e-mail da conta. Também quando o e-mail novo já tem conta
                # própria: pôr nela um sub que é de outra daria erro (único) a cada tentativa
                resp = RedirectResponse(_login_page("google_outro_email", payload.get("nx", "")))
                resp.delete_cookie(auth.OAUTH_COOKIE, path="/auth/")
                return resp
            if sem_conta:
                # e-mail sem conta: antes de a conta existir, o Registro profissional (só médicos criam conta). O perfil
                # do Google espera num cookie assinado deste navegador (15 min), fora da URL
                # registro=google e a página de origem ficam na URL até a conta existir (recarregar não perde a etapa)
                # `r` liga o Registro à aba que voltou do Google: o cookie é um por navegador (a última volta vale), e o
                # Registro de outra aba não cria a conta deste e-mail com os dados digitados lá
                rid = secrets.token_urlsafe(9)
                q = {"registro": "google", "r": rid}
                if auth.safe_next(payload.get("nx")) != auth.HOME:
                    q["next"] = auth.safe_next(payload.get("nx"))
                resp = RedirectResponse("/opendoctor-login.html?" + urllib.parse.urlencode(q))
                resp.set_cookie(GREG_COOKIE, auth.sign({
                    "k": "greg", "email": email, "ev": 1, "pic": info.get("picture"), "r": rid,
                    "sub": info.get("sub"), "nx": auth.safe_next(payload.get("nx"))}),
                    max_age=GREG_MAX_AGE, httponly=True, samesite="lax",
                    secure=integrations.REDIRECT_BASE.startswith("https://"), path="/auth/")
                resp.delete_cookie(auth.OAUTH_COOKIE, path="/auth/")
                return resp
            # conta que já existia: só atualiza — excluída no meio do caminho, não nasce outra sem o Registro profissional
            user = db.upsert_user(email, info.get("name"), info.get("picture"), info.get("sub"), so_existente=True)
            if not user:
                resp = RedirectResponse(_login_page("conexao", payload.get("nx", "")))
                resp.delete_cookie(auth.OAUTH_COOKIE, path="/auth/")
                return resp
            dest = auth.safe_next(payload.get("nx"))
            resp = RedirectResponse(dest)
            auth.set_session(resp, user["id"], user.get("sv", 0), cc=_cc_ao_entrar(user))
            _audit(request, user["id"], "entrou", "google", _device(request, resp))
            resp.delete_cookie(auth.OAUTH_COOKIE, path="/auth/")
            return resp
        except Exception as e:
            # o erro do banco traz o valor (o id da conta Google): no log só o tipo; o texto só nos erros da troca com o Google
            print("[auth] login falhou:", type(e).__name__, str(e)[:200] if isinstance(e, RuntimeError) else "", flush=True)
            return RedirectResponse(_login_page("conexao", payload.get("nx", "")))

    # --- conexão de calendário ---
    if payload.get("k") == "cal":
        dest = "/opendoctor-integracao.html"
        ap = payload.get("ap") == 1                    # pedida logo depois do cadastro: volta para onde ele ia
        u = auth.current_user(request)
        if (payload.get("prov") != provider or not auth.login_nonce_ok(request, payload, auth.CAL_COOKIE)
                or not u or u["id"] != payload.get("uid") or _crm_bloqueio(u) == "crm_recusado"):
            # começou em outro navegador, em outra conta ou noutro provedor: não grava a agenda em ninguém. Nem na conta
            # recusada enquanto o médico estava na tela do Google (a recusa já apagou o que havia)
            resp = _agenda_volta(payload, u) if ap else RedirectResponse(dest + "?erro=sessao")
            resp.delete_cookie(auth.CAL_COOKIE, path="/auth/")
            return resp
        pendente = u.get("crm_status") == "pendente"
        try:
            integrations.exchange_and_store(provider, code, u["id"])
            try:
                atual = db.get_user(u["id"])                # excluída durante a troca: None (get_user não a acha)
            except Exception:
                atual = u                                    # sem conferir agora: a limpeza diária cobre a excluída
            if atual is None or (pendente and atual.get("crm_status") == "recusado"):
                # recusada (só a pendente pode ser) ou excluída durante a troca: a recusa e a exclusão gravam a decisão
                # antes de apagar a agenda, e o token gravado aqui espera a exclusão terminar (a linha da conta fica
                # travada) — então ou ela apagou o que foi gravado aqui, ou esta releitura já a vê
                integrations.disconnect(u["id"], provider)
                resp = _agenda_volta(payload, u) if ap else RedirectResponse(dest + "?erro=sessao")
            else:
                resp = _agenda_volta(payload, u) if ap else RedirectResponse(dest + "?conectado=" + provider)
        except integrations.MissingScope:              # desmarcou a caixa da agenda no Google: nada foi gravado
            print(f"[oauth] conexão sem a permissão da agenda: {provider}", flush=True)
            resp = _agenda_volta(payload, u) if ap else RedirectResponse(dest + "?erro=permissao")
        except Exception as e:
            print("[oauth] callback falhou:", str(e)[:200])
            resp = _agenda_volta(payload, u) if ap else RedirectResponse(dest + "?erro=" + provider)
        resp.delete_cookie(auth.CAL_COOKIE, path="/auth/")
        return resp

    return RedirectResponse("/opendoctor-agenda.html?erro=state")


@app.post("/integrations/{provider}/disconnect")
def integrations_disconnect(provider: str, request: Request):
    u = auth.current_user(request)
    if not u:
        return JSONResponse({"error": "não autenticado"}, status_code=401)
    integrations.disconnect(u["id"], provider)
    return {"ok": True}


@app.get("/integrations/{provider}/events")
def integrations_events(provider: str, request: Request, limit: int = 50,
                        start: str = "", end: str = ""):
    if provider not in integrations.PROVIDERS:
        return JSONResponse({"error": "provedor inválido"}, status_code=404)
    u = auth.current_user(request)
    if not u:
        return JSONResponse({"error": "não autenticado"}, status_code=401)
    try:
        return {"events": integrations.events(u["id"], provider, limit, start or None, end or None)}
    except integrations.NeedsReconnect as e:
        return {"events": [], "needs_reconnect": True, "reason": e.reason}


@app.get("/calendar/events")
def calendar_events(request: Request, start: str = "", end: str = "", limit: int = 250):
    """Eventos do provedor conectado do usuário (o que a agenda consome).
    `limit` maior (até integrations.EVENTS_MAX) é usado pela semana e pela busca, que filtra no navegador."""
    u = auth.current_user(request)
    if not u:
        return {"logged_in": False, "connected": None, "events": []}
    connected = db.connected_providers(u["id"])
    if not connected:
        return {"logged_in": True, "connected": None, "events": []}
    prov = "google" if "google" in connected else next(iter(connected))
    try:
        evs = integrations.events(u["id"], prov, max(1, min(limit, integrations.EVENTS_MAX)), start or None, end or None)
    except integrations.NeedsReconnect as e:         # a agenda mostra "Reconectar" em vez de um dia vazio
        return {"logged_in": True, "connected": prov, "events": [], "needs_reconnect": True, "reason": e.reason}
    return {"logged_in": True, "connected": prov, "events": evs}


@app.post("/calendar/events")
async def create_calendar_event(request: Request):
    """Cria um evento no calendário conectado do usuário."""
    # banco e Google fora do laço de eventos: o servidor tem um processo só e um Google lento não trava os outros médicos
    return await run_in_threadpool(_create_calendar_event, request, await _json(request))


def _create_calendar_event(request, payload):
    u = auth.current_user(request)
    if not u:
        return JSONResponse({"error": "não autenticado"}, status_code=401)
    connected = db.connected_providers(u["id"])
    if not connected:
        return JSONResponse({"error": "sem calendário conectado"}, status_code=400)
    start = payload.get("start"); end = payload.get("end")
    if not start or not end:
        return JSONResponse({"error": "início e fim são obrigatórios"}, status_code=400)
    prov = "google" if "google" in connected else next(iter(connected))
    try:
        ev = integrations.create_event(u["id"], prov,
                                       (payload.get("title") or "").strip(),
                                       start, end, payload.get("description"),
                                       location=(payload.get("location") or "").strip() or None,
                                       all_day=bool(payload.get("all_day")),
                                       patient_id=_own_patient_id(u, payload))
        return {"ok": True, "event": ev}
    except Exception as e:
        return _cal_error(e)                          # conexão morta ou só leitura → reconectar


def _own_patient_id(u, payload):
    """patient_id do payload, só se o paciente for deste médico (senão None).
    Marca o paciente como usado agora (lista de recentes)."""
    pid = payload.get("patient_id")
    if not str(pid or "").isdigit():
        return None
    p = db.get_patient(u["id"], int(pid))
    if not p:
        return None
    db.touch_patient(u["id"], p["id"])
    return p["id"]


def _cal_error(e):
    """Erro do calendário para a tela. Conexão morta (o Google recusou a renovação) ou token sem a permissão da
    agenda pedem reconectar (`reason` diz qual). Outra recusa do Google (pedidos demais, evento de outra pessoa)
    não pede reconectar: `error` diz o porquê (reason limite/proibido). Falha passageira ao renovar vira 503."""
    if isinstance(e, integrations.NeedsReconnect) and e.reason != "permissao":
        return JSONResponse({"error": "A conexão com o Google Agenda expirou.", "needs_reconnect": True,
                             "reason": "expirada"}, status_code=403)
    msg = str(e)
    if msg == "sem token":
        return JSONResponse({"error": "Não foi possível falar com o Google agora. Tente de novo.", "needs_reconnect": False,
                             "reason": "indisponivel"}, status_code=503)    # reason: a tela mostra este texto
    kind = "permissao" if isinstance(e, integrations.NeedsReconnect) else ""   # gravada sem a permissão da agenda
    if isinstance(e, integrations.CalendarError):
        kind = e.kind
        print(f"[agenda] o provedor recusou: {e.status} {e.reason}", flush=True)   # só o status e o motivo
    if kind == "permissao":
        return JSONResponse({"error": "Sem permissão para alterar a agenda.", "needs_reconnect": True,
                             "reason": "permissao"}, status_code=403)
    if kind == "limite":
        return JSONResponse({"error": "O Google Agenda recebeu pedidos demais. Tente de novo em instantes.",
                             "needs_reconnect": False, "reason": "limite"}, status_code=429)
    if kind == "proibido":
        return JSONResponse({"error": "O Google Agenda não permitiu esta alteração.", "needs_reconnect": False,
                             "reason": "proibido"}, status_code=403)
    return JSONResponse({"error": msg[:200], "needs_reconnect": False}, status_code=400)


def _cal_user(request):
    """(usuário, provedor conectado) ou JSONResponse de erro."""
    u = auth.current_user(request)
    if not u:
        return None, JSONResponse({"error": "não autenticado"}, status_code=401)
    connected = db.connected_providers(u["id"])
    if not connected:
        return None, JSONResponse({"error": "sem calendário conectado"}, status_code=400)
    return (u, "google" if "google" in connected else next(iter(connected))), None


@app.patch("/calendar/events/{event_id}")
async def update_calendar_event(event_id: str, request: Request):
    """Edita um evento (salvo ao fechar a janela do evento)."""
    return await run_in_threadpool(_update_calendar_event, request, event_id, await _json(request))


def _update_calendar_event(request, event_id, payload):
    ctx, err = _cal_user(request)
    if err:
        return err
    u, prov = ctx
    start = payload.get("start"); end = payload.get("end")
    if not start or not end:
        return JSONResponse({"error": "início e fim são obrigatórios"}, status_code=400)
    try:
        ev = integrations.update_event(u["id"], prov, event_id,
                                       (payload.get("title") or "").strip(), start, end,
                                       payload.get("description"),
                                       location=(payload.get("location") or "").strip() or None,
                                       all_day=bool(payload.get("all_day")),
                                       patient_id=_own_patient_id(u, payload))
        return {"ok": True, "event": ev}
    except Exception as e:
        return _cal_error(e)


@app.delete("/calendar/events/{event_id}")
def delete_calendar_event(event_id: str, request: Request):
    """Exclui um evento do calendário conectado."""
    ctx, err = _cal_user(request)
    if err:
        return err
    u, prov = ctx
    try:
        integrations.delete_event(u["id"], prov, event_id)
        return {"ok": True}
    except Exception as e:
        return _cal_error(e)


# --- prontuário: anotações por paciente (POST p/ não levar o nome do paciente na URL) ---
MAX_NOTE_CHARS = 50000          # evolução maior é recusada (413) — nunca cortada em silêncio
MAX_DATA_CHARS = 60000
MAX_NOTAS_CHARS = 10000         # Anotações da consulta (o campo da página para nos mesmos 10 mil)
_SEX = {"F", "M", "O"}
_COVERAGE = {"particular", "convenio"}                   # o atendimento do paciente (0021)
_VITALS = ("pa_s", "pa_d", "fc", "fr", "temp", "spo2", "peso", "altura", "glicemia")
# exames laboratoriais registrados na evolução (a TFG é calculada na tela a partir da creatinina)
_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_LABS = ("hba1c", "ct", "ldl", "hdl", "tg", "creat", "rac", "pot", "sod", "au", "tsh", "hb", "alt")


def _iso_or_none(v):
    """Data/hora ISO 8601 válida ou None (evita erro 500 do Postgres com texto qualquer)."""
    import datetime as _dt
    if not isinstance(v, str) or not v:
        return None
    try:
        _dt.datetime.fromisoformat(v.replace("Z", "+00:00"))
        return v
    except ValueError:
        return None


def _date_or_none(v):
    """Data AAAA-MM-DD válida (não futura, após 1900) ou None."""
    import datetime as _dt
    if not isinstance(v, str) or not v:
        return None
    try:
        d = _dt.date.fromisoformat(v[:10])
    except ValueError:
        return None
    return v[:10] if _dt.date(1900, 1, 1) <= d <= _dt.date.today() else None


def _cpf_ok(v):
    """CPF com dígitos verificadores válidos (só números)."""
    d = "".join(c for c in str(v or "") if c.isdigit())
    if len(d) != 11 or d == d[0] * 11:
        return False
    for n in (9, 10):
        s = sum(int(d[i]) * (n + 1 - i) for i in range(n))
        if (s * 10 % 11) % 10 != int(d[n]):
            return False
    return True


def _clean_text(v, limit):
    return str(v or "").replace("\r\n", "\n")[:limit]


def _note_data(v):
    """Evolução estruturada (SOAP + sinais vitais + CID-10): só campos conhecidos e tamanhos limitados."""
    if not isinstance(v, dict):
        return None
    out = {"mode": "soap" if v.get("mode") == "soap" else "free"}
    if v.get("kind") == "labs":                         # registro só de exames (botão "Adicionar exames")
        out["kind"] = "labs"
    for k in ("s", "o", "a", "p"):
        if isinstance(v.get(k), str):
            out[k] = v[k][:MAX_NOTE_CHARS]
    vit = v.get("vitals") if isinstance(v.get("vitals"), dict) else {}
    out["vitals"] = {k: str(vit[k])[:12] for k in _VITALS if vit.get(k) not in (None, "")}
    labs = v.get("labs") if isinstance(v.get("labs"), dict) else {}
    lv = labs.get("v") if isinstance(labs.get("v"), dict) else {}
    lv = {k: str(lv[k])[:12] for k in _LABS if lv.get(k) not in (None, "")}
    if lv:
        out["labs"] = {"date": _date_or_none(labs.get("date")), "v": lv}
    cid = v.get("cid") if isinstance(v.get("cid"), list) else []
    out["cid"] = [{"code": str(c.get("code") or "")[:10], "desc": str(c.get("desc") or "")[:200]}
                  for c in cid[:20] if isinstance(c, dict) and (c.get("code") or c.get("desc"))]
    if isinstance(v.get("notas"), str) and v["notas"].strip():   # Anotações do médico (17/12): fora do texto da evolução, nunca a modelo
        if len(v["notas"]) > MAX_NOTAS_CHARS:          # maior é recusada (413), nunca cortada em silêncio
            return None
        out["notas"] = v["notas"]
    if isinstance(v.get("scribe"), dict):              # evolução gerada pela gravação: rastreio, sem texto
        out["scribe"] = _scribe_rastreio(v["scribe"])
    return out if len(json.dumps(out)) <= MAX_DATA_CHARS else None


def _scribe_rastreio(sc):
    """O rastreio da evolução gerada pela gravação (data.scribe e recordings.scribe), sem texto. A ÚNICA definição dos
    campos: o servidor monta com ela ao gerar, e ela filtra o que a página manda ao salvar (a página só acrescenta
    conferidos e conf_idx — os pontos que o médico marcou)."""
    def inteiro(k, top):
        x = sc.get(k)
        return x if isinstance(x, int) and not isinstance(x, bool) and 0 <= x <= top else 0
    pts = sc.get("pontos") if isinstance(sc.get("pontos"), dict) else {}
    return {"rec_ids": [str(x).lower() for x in (sc.get("rec_ids") or [])[:20] if _UUID.fullmatch(str(x).lower())],
            "prompt": str(sc.get("prompt") or "")[:40], "model": str(sc.get("model") or "")[:40],
            "consent_at": _iso_or_none(sc.get("consent_at")), "generated_at": _iso_or_none(sc.get("generated_at")),
            "pontos": {k: pts[k] for k in ("alto", "medio", "info") if isinstance(pts.get(k), int) and 0 <= pts[k] < 1000},
            "segundos": inteiro("segundos", 6 * 3600), "conferidos": inteiro("conferidos", 999),
            "gen_s": inteiro("gen_s", 3600),                  # do "Encerrar" à evolução pronta (critério 5)
            "conf_idx": sorted({i for i in (sc.get("conf_idx") or [])[:300] if isinstance(i, int) and not isinstance(i, bool) and 0 <= i < 1000})}


def _patient_fields(payload, partial=True):
    """Campos do cadastro vindos da tela, validados. Devolve (campos, erro)."""
    f = {}
    if "name" in payload or not partial:
        name = " ".join(str(payload.get("name") or "").split())[:200]
        if not db.patient_key(name):
            return None, "nome obrigatório"
        f["name"] = name
    if "birth_date" in payload:
        bd = payload.get("birth_date")
        if bd and not _date_or_none(bd):
            return None, "data de nascimento inválida"
        f["birth_date"] = _date_or_none(bd)
    if "sex" in payload:
        sx = payload.get("sex") or None
        if sx and sx not in _SEX:
            return None, "sexo inválido"
        f["sex"] = sx
    if "cpf" in payload:
        cpf = "".join(c for c in str(payload.get("cpf") or "") if c.isdigit())
        if cpf and not _cpf_ok(cpf):
            return None, "CPF inválido"
        f["cpf"] = cpf or None
    if "phone" in payload:
        f["phone"] = " ".join(str(payload.get("phone") or "").split())[:40] or None
    if "email" in payload:
        em = str(payload.get("email") or "").strip().lower()
        if em and (len(em) > 254 or not _EMAIL.fullmatch(em)):   # longo demais: recusa (cortar daria outro endereço)
            return None, "e-mail inválido"
        f["email"] = em or None
    if "coverage" in payload:
        cv = payload.get("coverage") or None
        if cv is not None and (not isinstance(cv, str) or cv not in _COVERAGE):
            return None, "escolha particular ou convênio"
        f["coverage"] = cv
    if "health_plan" in payload:
        f["health_plan"] = " ".join(str(payload.get("health_plan") or "").split())[:120] or None
    if "coverage" in f:                                   # o plano é do convênio: particular (ou sem escolha) não tem plano
        if f["coverage"] != "convenio":
            f["health_plan"] = None
        elif not f.get("health_plan") and ("health_plan" in payload or not partial):
            return None, "informe o plano do convênio"
    for k in ("allergies", "problems", "medications"):
        if k in payload:
            f[k] = _clean_text(payload.get(k), 5000)
    return f, None


async def _json(request):
    try:
        v = await request.json()
        return v if isinstance(v, dict) else {}
    except Exception:
        return {}


def _note_patient(u, payload):
    """Paciente do prontuário: pelo id do cadastro; eventos antigos (só com o nome) são
    ligados ao cadastrado com esse nome (ou cadastrados na hora). Consulta ainda ligada a um paciente
    excluído: o id não existe mais e vale o nome, como num evento antigo. Devolve o paciente ou None."""
    pid = payload.get("patient_id")
    if str(pid or "").isdigit():
        p = db.get_patient(u["id"], int(pid))
        if p:
            return p
        if db.patient_id_exists(int(pid)):
            # o id é de outro médico (um prontuário que ficou aberto no navegador de outra conta): nem o nome serve,
            # senão o paciente do outro nasceria nesta conta
            return None
    name = " ".join((payload.get("patient") or "").split())[:200]
    if not db.patient_key(name):
        return None
    if str(pid or "").isdigit() and db.patient_key(name) == db.patient_key(db.EXAMPLE_NAME):
        # consulta da Maria de exemplo já excluída: o nome é de gente de verdade — não cai numa "Maria Silva"
        # real nem cria uma; o médico escolhe o paciente na consulta
        raise db.AmbiguousPatient()
    p, created = db.ensure_patient(u["id"], name)       # homônimos → db.AmbiguousPatient (quem chama trata)
    if created:
        db.log_access(u["id"], "patient_create", p["id"])
    return p


def _ambiguous():
    return JSONResponse({"error": "há mais de um paciente com esse nome: escolha qual na consulta",
                         "ambiguous": True}, status_code=409)


def _outro_paciente():
    """A consulta já tem evolução de outro paciente (o paciente do evento foi trocado): nem evolução nem gravação entram."""
    return JSONResponse({"error": "esta consulta já tem evolução de outro paciente", "other_patient": True},
                        status_code=409)


def _auth_or_401(request):
    u = auth.current_user(request)
    return u, (None if u else JSONResponse({"error": "não autenticado"}, status_code=401))


@app.post("/prontuario/list")
async def prontuario_list(request: Request):
    """Prontuário do paciente: cadastro completo + evoluções (com finalização e adendos)."""
    u, err = _auth_or_401(request)
    if err:
        return err
    # o banco roda fora do laço de eventos: o servidor tem um processo só e a gravação de outra consulta não espera
    return await run_in_threadpool(_prontuario_list, u, await _json(request))


def _prontuario_list(u, payload):
    try:
        p = _note_patient(u, payload)
    except db.AmbiguousPatient:
        return _ambiguous()
    if not p:
        return JSONResponse({"error": "paciente obrigatório"}, status_code=400)
    db.log_access(u["id"], "view", p["id"], dedupe_minutes=10)
    pub = {k: v for k, v in p.items() if k != "key"}
    # has_example: o cartão da gravação só sugere a paciente de exemplo se a conta tem uma (a que nunca a recebeu
    # ganha a sua aqui, como em GET /patients, e a sugestão já vale)
    if not p.get("example"):
        exemplo.garante(u["id"])
    return {"patient": pub, "notes": db.list_notes(u["id"], p["id"], p["key"]),
            "has_example": bool(p.get("example")) or db.has_example(u["id"])}


@app.post("/prontuario/notes")
async def prontuario_save(request: Request):
    """Salva a evolução da consulta (ou avulsa). Finalizada → 409; grande demais → 413."""
    u, err = _auth_or_401(request)
    if err:
        return err
    # salvamento automático a cada pausa na digitação: o banco roda fora do laço de eventos (um processo só)
    return await run_in_threadpool(_prontuario_save, u, await _json(request))


def _prontuario_save(u, payload):
    try:
        p = _note_patient(u, payload)
    except db.AmbiguousPatient:
        return _ambiguous()
    if not p:
        return JSONResponse({"error": "paciente obrigatório"}, status_code=400)
    content = str(payload.get("content") or "")
    if len(content) > MAX_NOTE_CHARS:
        return JSONResponse({"error": f"evolução maior que {MAX_NOTE_CHARS} caracteres"}, status_code=413)
    data = _note_data(payload.get("data")) if payload.get("data") is not None else None
    if payload.get("data") is not None and data is None:
        return JSONResponse({"error": "evolução estruturada grande demais"}, status_code=413)
    note_id = payload.get("note_id")
    rids = _rec_ids({"rec_ids": payload.get("rec_ids")})
    da_gravacao = list(rids) + [str(x) for x in ((data or {}).get("scribe") or {}).get("rec_ids") or []]
    with contextlib.ExitStack() as vez:
        if da_gravacao:                  # a vez da troca (_rec_troca): conferir e gravar sem a troca passar no meio
            lk = _rx_lock(u["id"], p["id"])
            if lk.acquire(timeout=30):
                vez.callback(lk.release)
            if db.rec_de_outro(u["id"], p["id"], da_gravacao):
                # o paciente da Nova consulta foi trocado (outra aba ou um envio atrasado): nada desta consulta fica neste
                return JSONResponse({"error": "o paciente desta consulta foi trocado", "trocado": True}, status_code=409)
        return _prontuario_grava(u, p, payload, content, data, note_id, rids)


def _prontuario_grava(u, p, payload, content, data, note_id, rids):
    try:
        nid = db.upsert_note(u["id"], p["id"], p["key"], p["name"],
                             (payload.get("event_id") or None), (payload.get("event_title") or "")[:300] or None,
                             _iso_or_none(payload.get("event_start")), content,
                             note_id=int(note_id) if str(note_id or "").isdigit() else None, data=data)
    except db.NoteOtherPatient:
        return _outro_paciente()
    except db.NoteLocked:
        return JSONResponse({"error": "evolução finalizada: use um adendo"}, status_code=409)
    db.touch_patient(u["id"], p["id"])
    if data and data.get("scribe") and data["scribe"]["rec_ids"]:
        db.rec_link_note(u["id"], p["id"], data["scribe"]["rec_ids"], nid)
    if rids:              # gravação desta consulta que ainda não tinha evolução (avulsa): fica ligada a ela desde já
        db.rec_link_orphans(u["id"], p["id"], rids, nid)
    out = {"ok": True, "id": nid}
    xids = _rec_ids({"rec_ids": payload.get("receita_ids")})    # mesmo formato (UUID, até 20)
    if xids:              # receita desta consulta avulsa feita antes da evolução: passa a ser dela (card e PDF)
        out["receitas"] = db.rx_link_orphans(u["id"], p["id"], xids, nid)
    db.log_access(u["id"], "note_edit", p["id"], nid, dedupe_minutes=10)
    return out


@app.patch("/prontuario/notes/{note_id}")
async def prontuario_note_update(note_id: int, request: Request):
    """Edita uma evolução anterior ainda não finalizada."""
    u, err = _auth_or_401(request)
    if err:
        return err
    return await run_in_threadpool(_prontuario_note_update, u, note_id, await _json(request))


def _prontuario_note_update(u, note_id, payload):
    content = str(payload.get("content") or "")
    if len(content) > MAX_NOTE_CHARS:
        return JSONResponse({"error": f"evolução maior que {MAX_NOTE_CHARS} caracteres"}, status_code=413)
    data = _note_data(payload.get("data")) if payload.get("data") is not None else None
    n = db.get_note(u["id"], note_id)
    if not n:
        return JSONResponse({"error": "evolução não encontrada"}, status_code=404)
    if db.update_note(u["id"], note_id, content, data) is False:
        return JSONResponse({"error": "evolução finalizada: use um adendo"}, status_code=409)
    db.log_access(u["id"], "note_edit", n["patient_id"], note_id, dedupe_minutes=10)
    return {"ok": True, "id": note_id}


@app.delete("/prontuario/notes/{note_id}")
async def prontuario_note_delete(note_id: int, request: Request):
    """Apaga uma evolução ainda não finalizada (o rascunho), pelo menu da linha nas Consultas (28/12). A finalizada: 409."""
    u, err = _auth_or_401(request)
    if err:
        return err
    return await run_in_threadpool(_prontuario_note_delete, u, note_id)


def _prontuario_note_delete(u, note_id):
    r = db.delete_draft_note(u["id"], note_id)
    if r is None:
        return JSONResponse({"error": "evolução não encontrada"}, status_code=404)
    if r is False:
        return JSONResponse({"error": "evolução finalizada não pode ser apagada"}, status_code=409)
    db.log_access(u["id"], "note_delete", r or None, None)
    return {"ok": True}


def _timing(v):
    """Tempo de documentação da evolução (linha de base da gravação): só números, limitados. None se vazio."""
    if not isinstance(v, dict):
        return None
    def nums(d, lim):
        out = {}
        for k, top in lim.items():
            x = d.get(k)
            if isinstance(x, (int, float)) and not isinstance(x, bool) and 0 <= x <= top:
                out[k] = int(x)
        return out
    out = nums(v, {"active_s": 86400, "wall_s": 30 * 86400, "edits": 100000})
    if isinstance(v.get("scribe"), dict):              # evolução gerada pela gravação: critérios 5 e 6 do plano
        sc = nums(v["scribe"], {"rec_s": 6 * 3600, "gen_s": 3600, "review_s": 30 * 86400, "fim_s": 30 * 86400,
                                "mantido_pct": 100, "alto": 1000, "medio": 1000, "info": 1000, "conferidos": 1000, "pendentes": 1000})
        if sc:
            out["scribe"] = sc
    return out or None


@app.post("/prontuario/notes/{note_id}/finalize")
async def prontuario_note_finalize(note_id: int, request: Request):
    """Finaliza a evolução (registro imutável; correções só por adendo)."""
    u, err = _auth_or_401(request)
    if err:
        return err
    timing = _timing((await _json(request)).get("timing"))
    n = await run_in_threadpool(db.get_note, u["id"], note_id)
    if not n:
        return JSONResponse({"error": "evolução não encontrada"}, status_code=404)
    signed = await run_in_threadpool(db.finalize_note, u["id"], note_id, timing)
    if not signed:
        return JSONResponse({"error": "evolução vazia não pode ser finalizada"}, status_code=400)
    await run_in_threadpool(db.log_access, u["id"], "note_finalize", n["patient_id"], note_id)
    return {"ok": True, "signed_at": signed}


@app.post("/prontuario/notes/{note_id}/addenda")
async def prontuario_note_addendum(note_id: int, request: Request):
    u, err = _auth_or_401(request)
    if err:
        return err
    return await run_in_threadpool(_prontuario_note_addendum, u, note_id, await _json(request))


def _prontuario_note_addendum(u, note_id, payload):
    content = str(payload.get("content") or "").strip()
    if not content:
        return JSONResponse({"error": "adendo vazio"}, status_code=400)
    if len(content) > MAX_NOTE_CHARS:
        return JSONResponse({"error": "adendo grande demais"}, status_code=413)
    n = db.get_note(u["id"], note_id)
    a = db.add_addendum(u["id"], note_id, content) if n else None
    if not a:
        return JSONResponse({"error": "só evoluções finalizadas recebem adendo"}, status_code=400)
    db.log_access(u["id"], "addendum", n["patient_id"], note_id)
    return {"ok": True, "addendum": a}


@app.post("/prontuario/visits")
async def prontuario_visits(request: Request):
    """Consultas do paciente no calendário (anteriores e próximas) com a situação da evolução."""
    u, err = _auth_or_401(request)
    if err:
        return err
    # o Google (até 25–30 s se lento) e o banco rodam fora do laço de eventos: a gravação de outra consulta não espera
    return await run_in_threadpool(_prontuario_visits, u, await _json(request))


def _prontuario_visits(u, payload):
    pid = payload.get("patient_id")
    p = db.get_patient(u["id"], int(pid)) if str(pid or "").isdigit() else None
    if not p:
        return JSONResponse({"error": "paciente obrigatório"}, status_code=400)
    connected = db.connected_providers(u["id"])
    if not connected:
        return {"connected": False, "visits": []}
    prov = "google" if "google" in connected else next(iter(connected))
    # eventos antigos (só com o nome) só entram se ninguém mais tem esse nome; na de exemplo, nunca (o nome
    # dela é de gente de verdade)
    legacy_name = None if p.get("example") else p["name"] if len(db.find_patients(u["id"], p["name"])) == 1 else None
    try:
        visits = integrations.patient_events(u["id"], prov, p["id"], legacy_name)
    except integrations.NeedsReconnect as e:
        return {"connected": True, "visits": [], "needs_reconnect": True, "reason": e.reason}
    notes = db.notes_by_event(u["id"], [v["id"] for v in visits])
    for v in visits:
        v["note"] = notes.get(v["id"])
    return {"connected": True, "visits": visits}


@app.post("/prontuario/audit")
async def prontuario_audit(request: Request):
    """Ações feitas só na tela que precisam constar no registro (ex.: exportar/imprimir)."""
    u, err = _auth_or_401(request)
    if err:
        return err
    return await run_in_threadpool(_prontuario_audit, u, await _json(request))


def _prontuario_audit(u, payload):
    action = payload.get("action")
    pid = payload.get("patient_id")
    if action not in ("export",) or not str(pid or "").isdigit() or not db.get_patient(u["id"], int(pid)):
        return JSONResponse({"error": "inválido"}, status_code=400)
    db.log_access(u["id"], action, int(pid))
    return {"ok": True}


@app.post("/prontuario/renovacao")
async def prontuario_renovacao(request: Request):
    """Aba Prescrições: as medicações em uso do cadastro como itens de receita, com os avisos de alergia e de
    dose (mesmas tabelas da gravação, sem IA). Lê só o cadastro deste médico; nada é gravado."""
    u, err = _auth_or_401(request)
    if err:
        return err
    pid = (await _json(request)).get("patient_id")
    p = await run_in_threadpool(db.get_patient, u["id"], int(pid)) if str(pid or "").isdigit() else None
    if not p:
        return JSONResponse({"error": "inválido"}, status_code=400)
    return {"itens": scribe.renovacao(p.get("medications"), p.get("allergies"))}


@app.post("/prontuario/prescricao/sugerir")
async def prontuario_prescricao_sugerir(request: Request):
    """Possíveis prescrições pela IA (aba Prescrições): o perfil da paciente (sem nome) + trechos da base do assistente
    → o modelo propõe até 2 remédios NOVOS (nem em uso, nem já receitados), e app/prescricao.finish confere (fonte, remédio conhecido,
    alergia, dose). Só contas liberadas (as mesmas da gravação). Nada é gravado: o resultado fica em memória enquanto o
    perfil não muda (abrir a aba de novo não gasta crédito; "novo": true gera de novo). NDJSON: passos e o resultado."""
    u, err = _auth_or_401(request)
    if err:
        return err
    if not scribe_on(u):
        return JSONResponse({"error": "sem acesso"}, status_code=403)
    if not config.OPENAI_API_KEY:
        return JSONResponse({"error": "IA indisponível"}, status_code=503)
    b = await _json(request)
    pid = b.get("patient_id")
    p = await run_in_threadpool(db.get_patient, u["id"], int(pid)) if str(pid or "").isdigit() else None
    if not p:
        return JSONResponse({"error": "inválido"}, status_code=400)
    notes = await run_in_threadpool(db.list_notes, u["id"], p["id"], p.get("key"))
    rxs = await run_in_threadpool(db.list_receitas, u["id"], p["id"])
    usados = [x.get("nome") or "" for r in rxs if r["status"] == "emitida" for x in r["itens"]]     # o que já usou
    texto, nums = prescricao.perfil(p, notes, usados)
    chave = prescricao.chave(u["id"], p["id"], texto)
    pronto = None if b.get("novo") else prescricao.guardado(chave)
    if not pronto and _rate_limited(request, "prescricao"):
        return _too_many()

    async def run():
        if pronto:
            yield _line(dict(pronto, ok=True, guardado=True))
            return
        t0 = time.monotonic()
        yield _line({"step": "buscando"})
        try:
            fts = await asyncio.to_thread(prescricao.fontes, p, nums["tfg"])
            yield _line({"step": "escrevendo", "fontes": len(fts)})
            task = asyncio.ensure_future(asyncio.to_thread(prescricao.ask_model, prescricao.build_messages(texto, fts)))
            while True:
                done, _ = await asyncio.wait({task}, timeout=8)
                if done:
                    break
                yield _line({"step": "escrevendo"})
            raw = task.result()
        except Exception as e:                              # o log nunca leva conteúdo
            print("[prescricao] falhou:", type(e).__name__, flush=True)
            yield _line({"error": "o serviço de IA não respondeu"})
            return
        res = prescricao.finish(raw, p, fts, nums["tfg"], usados)
        prescricao.guardar(chave, res)
        print("[prescricao] itens=", len(res["itens"]), "descartados=", res["descartados"], "fontes=", len(fts),
              "s=", round(time.monotonic() - t0), flush=True)
        yield _line(dict(res, ok=True))
    return StreamingResponse(run(), media_type="application/x-ndjson", headers={"X-Accel-Buffering": "no"})


# --- receitas (aba Prescrições; app/prescricao.py confere e separa; app/db.py guarda) ---
_UFS = ("AC", "AL", "AP", "AM", "BA", "CE", "DF", "ES", "GO", "MA", "MT", "MS", "MG", "PA", "PB", "PR", "PE", "PI", "RJ", "RN",
        "RS", "RO", "RR", "SC", "SP", "SE", "TO")


def _receita_do_medico(u, rid):
    """A receita deste médico (id em UUID) ou None."""
    return db.get_receita(u["id"], rid.lower()) if _UUID.fullmatch(rid.lower()) else None


def _mesmo_paciente(r, b):
    """O patient_id mandado é o da receita? A página manda o paciente da hora em que mexeu: trocou de paciente no meio,
    a receita de um não recebe o que era do outro."""
    return str(b.get("patient_id")) == str(r["patient_id"])


def _faltam_medico(m):
    """O que falta para identificar o médico na receita (nome, CRM e UF)."""
    return [rot for k, rot in (("name", "nome"), ("crm", "CRM"), ("crm_uf", "UF do CRM")) if not (m or {}).get(k)]


@app.get("/prontuario/receitas")
async def prontuario_receitas(request: Request, patient_id: str = ""):
    """Receitas do paciente (rascunhos, emitidas e canceladas), da mais nova para a mais velha."""
    u, err = _auth_or_401(request)
    if err:
        return err
    p = await run_in_threadpool(db.get_patient, u["id"], int(patient_id)) if patient_id.isdigit() else None
    if not p:
        return JSONResponse({"error": "inválido"}, status_code=400)
    return {"receitas": await run_in_threadpool(db.list_receitas, u["id"], p["id"])}


@app.post("/prontuario/receitas")
async def prontuario_receita_nova(request: Request):
    """Novo rascunho: da consulta aberta (note_id/event_id) ou sem consulta (renovação)."""
    u, err = _auth_or_401(request)
    if err:
        return err
    b = await _json(request)
    pid, nid = b.get("patient_id"), b.get("note_id")
    p = await run_in_threadpool(db.get_patient, u["id"], int(pid)) if str(pid or "").isdigit() else None
    if not p:
        return JSONResponse({"error": "inválido"}, status_code=400)
    if nid is not None:
        n = await run_in_threadpool(db.get_note, u["id"], int(nid)) if str(nid).isdigit() else None
        if not n or n.get("patient_id") != p["id"]:
            return JSONResponse({"error": "evolução inválida"}, status_code=400)
    erro = prescricao.erro_itens(b.get("itens"))
    if erro:
        return JSONResponse({"error": erro}, status_code=400)
    eid = str(b.get("event_id") or "")[:200] or None
    r = await run_in_threadpool(db.create_receita, u["id"], p["id"], prescricao.itens_limpos(b.get("itens")), "simples",
                                int(nid) if nid is not None else None, eid, prescricao.orientacoes_limpas(b.get("orientacoes")))
    return {"receita": r}


@app.patch("/prontuario/receitas/{rid}")
async def prontuario_receita_muda(rid: str, request: Request):
    """Itens e orientações do rascunho. Emitida não muda (409). Exige o patient_id da receita (o paciente na tela)."""
    u, err = _auth_or_401(request)
    if err:
        return err
    r = await run_in_threadpool(_receita_do_medico, u, rid)
    if not r:
        return JSONResponse({"error": "receita não encontrada"}, status_code=404)
    b = await _json(request)
    if not _mesmo_paciente(r, b):
        return JSONResponse({"error": "receita de outro paciente"}, status_code=409)
    erro = prescricao.erro_itens(b.get("itens"))
    if erro:
        return JSONResponse({"error": erro}, status_code=400)
    ori = prescricao.orientacoes_limpas(b["orientacoes"]) if "orientacoes" in b else None
    novo = await run_in_threadpool(db.update_receita, u["id"], r["id"], prescricao.itens_limpos(b.get("itens")), ori)
    if not novo:
        return JSONResponse({"error": "receita já emitida"}, status_code=409)
    return {"receita": novo}


@app.delete("/prontuario/receitas/{rid}")
async def prontuario_receita_apaga(rid: str, request: Request):
    """Só rascunho sai; emitida se cancela."""
    u, err = _auth_or_401(request)
    if err:
        return err
    r = await run_in_threadpool(_receita_do_medico, u, rid)
    if not r:
        return JSONResponse({"error": "receita não encontrada"}, status_code=404)
    if not await run_in_threadpool(db.delete_receita, u["id"], r["id"]):
        return JSONResponse({"error": "receita já emitida: cancele em vez de apagar"}, status_code=409)
    return {"ok": True}


async def _conferencia(u, p, itens):
    """Avisos de cada item, com a TFG das evoluções (como as possíveis prescrições)."""
    notes = await run_in_threadpool(db.list_notes, u["id"], p["id"], p.get("key"))
    _, nums = prescricao.perfil(p, notes)
    return prescricao.conferir(itens, p.get("allergies") or "", nums["tfg"])


@app.post("/prontuario/receitas/conferir")
async def prontuario_receitas_conferir(request: Request):
    """Avisos de cada item (alergia, dose, função renal, repetido, nome, controle especial, antimicrobiano, talão).
    Nada é gravado."""
    u, err = _auth_or_401(request)
    if err:
        return err
    b = await _json(request)
    pid = b.get("patient_id")
    p = await run_in_threadpool(db.get_patient, u["id"], int(pid)) if str(pid or "").isdigit() else None
    if not p:
        return JSONResponse({"error": "inválido"}, status_code=400)
    return {"avisos": await _conferencia(u, p, prescricao.itens_limpos(b.get("itens")))}


RX_BUSCA, RX_RECENTES = 30, 20        # busca da aba Receitas: até 30 achadas; sem termo, as 20 mais recentes


@app.post("/prontuario/receitas/busca")
async def prontuario_receitas_busca(request: Request):
    """Busca global (aba Receitas): as receitas do médico com o termo no nome do paciente ou de um remédio, sem acento
    nem maiúscula; sem termo, as mais recentes. O termo pode ser o nome do paciente: vai no corpo, nunca na URL nem no log."""
    u, err = _auth_or_401(request)
    if err:
        return err
    q = str((await _json(request)).get("q") or "")[:200]
    limite = RX_BUSCA if db.patient_key(q) else RX_RECENTES
    return {"receitas": await run_in_threadpool(db.search_receitas, u["id"], q, limite)}


@app.post("/prontuario/receitas/{rid}/emitir")
async def prontuario_receita_emite(rid: str, request: Request):
    """Emite o rascunho (com os itens mandados, conferidos de novo aqui). Exige o patient_id da receita, e nome, CRM e
    UF do médico. O que pede Notificação de Receita (talão) não sai pelo app. Controle especial e antimicrobiano viram
    receitas próprias. note_id: a evolução avulsa já escrita, para o rascunho feito antes dela (sem consulta).
    resto (18/12): os itens da outra aba (Simples | Controlada), que não saem agora e continuam num rascunho novo da
    mesma consulta, na mesma transação."""
    u, err = _auth_or_401(request)
    if err:
        return err
    r = await run_in_threadpool(_receita_do_medico, u, rid)
    if not r:
        return JSONResponse({"error": "receita não encontrada"}, status_code=404)
    if r["status"] != "rascunho":
        return JSONResponse({"error": "receita já emitida"}, status_code=409)
    b = await _json(request)
    if not _mesmo_paciente(r, b):
        return JSONResponse({"error": "receita de outro paciente"}, status_code=409)
    nid = b.get("note_id") if not r["note_id"] and not r["event_id"] else None    # a consulta que já tem fica
    if nid is not None:
        n = await run_in_threadpool(db.get_note, u["id"], int(nid)) if str(nid).isdigit() else None
        if not n or n.get("patient_id") != r["patient_id"]:
            return JSONResponse({"error": "evolução inválida"}, status_code=400)
    erro = prescricao.erro_itens(b.get("itens")) or prescricao.erro_itens(b.get("resto"))
    if erro:
        return JSONResponse({"error": erro}, status_code=400)
    itens = prescricao.itens_limpos(b["itens"]) if isinstance(b.get("itens"), list) else r["itens"]
    resto = prescricao.itens_limpos(b["resto"]) if isinstance(b.get("resto"), list) else []
    if resto and not isinstance(b.get("itens"), list):              # sem os itens, sairia o rascunho inteiro: o resto repetiria
        return JSONResponse({"error": "resto só junto com os itens"}, status_code=400)
    if not itens:
        return JSONResponse({"error": "receita sem itens"}, status_code=400)
    faltam = _faltam_medico(await run_in_threadpool(db.get_medico, u["id"]))
    if faltam:
        return JSONResponse({"error": "faltam dados do médico", "faltam": faltam}, status_code=409)
    p = await run_in_threadpool(db.get_patient, u["id"], r["patient_id"])
    conf = await _conferencia(u, p, itens)
    talao = [f"{it['nome']}: {c['talao']}" for it, c in zip(itens, conf) if c["talao"]]
    if talao:
        return JSONResponse({"error": "exige Notificação de Receita (talão)", "talao": talao}, status_code=409)
    ori = prescricao.orientacoes_limpas(b["orientacoes"]) if "orientacoes" in b else None
    out = await run_in_threadpool(db.emit_receita, u["id"], r["id"], prescricao.grupos(itens, conf), ori,
                                  int(nid) if nid is not None else None, resto)
    if not out:
        return JSONResponse({"error": "receita já emitida"}, status_code=409)
    await run_in_threadpool(db.log_access, u["id"], "receita_emitida", p["id"], out[0]["note_id"])
    fica = [x for x in out if x["status"] == "rascunho"]                # o resto (a outra aba), num rascunho novo
    return {"receitas": [x for x in out if x["status"] != "rascunho"], **({"rascunho": fica[0]} if fica else {})}


@app.post("/prontuario/receitas/{rid}/cancelar")
async def prontuario_receita_cancela(rid: str, request: Request):
    """Cancela uma emitida (fica no prontuário com o motivo). Motivo obrigatório."""
    u, err = _auth_or_401(request)
    if err:
        return err
    r = await run_in_threadpool(_receita_do_medico, u, rid)
    if not r:
        return JSONResponse({"error": "receita não encontrada"}, status_code=404)
    motivo = re.sub(r"\s+", " ", str((await _json(request)).get("motivo") or "")).strip()[:300]
    if not motivo:
        return JSONResponse({"error": "diga o motivo do cancelamento"}, status_code=400)
    out = await run_in_threadpool(db.cancel_receita, u["id"], r["id"], motivo)
    if not out:
        return JSONResponse({"error": "só uma receita emitida pode ser cancelada"}, status_code=409)
    await run_in_threadpool(db.log_access, u["id"], "receita_cancelada", r["patient_id"], r["note_id"])
    return {"receita": out}


def _meds_gerados(recs):
    """Os nomes dos remédios que as gerações anteriores destas gravações já levaram à receita: a soma de todas
    (recordings.scribe.receita_meds), não só a última; na gravação gerada antes desse campo, a saída guardada (o
    suspenso não vai, como em prescricao.da_gravacao)."""
    out = []
    for r in recs:
        sc = r.get("scribe") or {}
        if "receita_meds" in sc:                  # a soma do que a receita de fato tratou
            out += [str(x) for x in sc["receita_meds"] or [] if isinstance(x, str) and x]
            continue
        res = ((sc.get("saida") or {}).get("result")) or {}       # gerada antes do campo: a saída da última geração
        out += [str(m["nome"]) for m in res.get("meds") or [] if isinstance(m, dict) and m.get("nome") and m.get("acao") != "suspenso"]
    return out


LEMBRADOS_MAX = 200            # remédios lembrados por consulta (recordings.scribe.receita_meds); cheio, saem os mais antigos


def _mesmo(a, b):
    """O mesmo remédio, para a gravação não repor nem repetir: o mesmo texto ("D3") ou prescricao.mesmo_remedio. Na
    dúvida conta como o mesmo — no pior caso a gravação deixa de sugerir (o médico vê no SOAP e põe à mão), nunca
    repete nem traz de volta o que ele tirou."""
    return scribe.norm(a) == scribe.norm(b) or prescricao.mesmo_remedio(a, b)


def _lembrados(nomes):
    """Cada remédio uma vez só (_mesmo), os LEMBRADOS_MAX mais recentes: a mesma lista vai para todas as gravações da
    consulta e, com repetidos, dobraria a cada geração."""
    out = []
    for n in nomes:
        if not any(_mesmo(n, y) for y in out):
            out.append(n)
    return out[-LEMBRADOS_MAX:]


_RX_LOCKS = [threading.Lock() for _ in range(256)]


def _rx_lock(user_id, patient_id):
    """Uma geração de cada vez mexe na receita e na memória deste paciente: duas juntas (clique duplo, duas abas) não
    criam dois rascunhos nem apagam o que a outra lembrou."""
    h = hashlib.blake2b(f"{user_id}:{patient_id}".encode(), key=_CONTA_SAL, digest_size=8).digest()
    return _RX_LOCKS[int.from_bytes(h, "big") % len(_RX_LOCKS)]


_RX_VAGAS = threading.BoundedSemaphore(2)      # gerações segurando uma conexão do pool (de 5) pela trava do banco


@contextlib.contextmanager
def _trava_rx(user_id, patient_id):
    """A mesma vez entre processos (os dois servidores no ar numa publicação): a trava do banco por paciente. Sem vaga
    ou sem banco, segue só com a vez deste processo (_rx_lock)."""
    if not _RX_VAGAS.acquire(timeout=30):
        yield False
        return
    try:
        with db.trava(f"rx:{user_id}:{patient_id}") as ok:
            yield ok
    finally:
        _RX_VAGAS.release()


def _receitas_ligadas(recs):
    """As receitas que estas gravações já alimentaram (recordings.scribe.receita_id)."""
    return {str((r.get("scribe") or {}).get("receita_id")) for r in recs if (r.get("scribe") or {}).get("receita_id")}


def _receita_da_gravacao(u, p, eid, nid, meds, recs=()):
    """Os remédios que a gravação extraiu entram no rascunho da receita desta consulta (o mesmo que a aba Prescrições
    abre), marcados "Da gravação" para o médico revisar; o que já está lá não repete. Gerar de novo não desfaz o que o
    médico fez: o remédio que alguma geração anterior destas gravações (recs) já levou não volta, e consulta com receita
    já emitida não ganha rascunho novo (a da agenda pelo evento, a com evolução por ela, e qualquer uma pela receita que
    a própria gravação alimentou). Devolve (quantos entraram, o que fica lembrado — os de antes mais os que a receita
    tratou agora: entraram, já estavam ou foram barrados pela emitida —, a receita alimentada). Nunca derruba a geração
    da evolução: falhou, devolve 0 e só os de antes, e gerar de novo tenta outra vez (o log só leva o tipo do erro)."""
    foram, ligadas = _lembrados(_meds_gerados(recs)), _receitas_ligadas(recs)
    rid = next(iter(ligadas), None)
    try:
        novos, peso = [], []                            # nem o que já foi, nem o mesmo duas vezes nesta geração
        for m in (meds if isinstance(meds, list) else []):
            for x in prescricao.da_gravacao([m]):
                if any(_mesmo(x["nome"], y) for y in foram):
                    continue
                w = {"ajustado": 2, "iniciado": 1}.get(str(m.get("acao") if isinstance(m, dict) else ""), 0)
                js = [i for i, y in enumerate(novos) if _mesmo(x["nome"], y["nome"])]
                if not js and len(novos) < prescricao.MAX_ITENS:
                    novos.append(x)
                    peso.append(w)
                elif len(js) == 1 and w >= peso[js[0]]:  # dito duas vezes: vale o ajuste, depois o início, e o mais recente
                    novos[js[0]], peso[js[0]] = x, w
                # igual a dois da lista (a associação e os remédios dela, separados): ficam os que já estavam
        if not novos:
            return 0, foram, rid
        levou = _lembrados(foram + [x["nome"] for x in novos])

        def desta(r):
            if r["status"] != "rascunho":
                return False
            if eid:
                return r["event_id"] == eid
            return (nid and r["note_id"] == nid) or (not r["note_id"] and not r["event_id"])

        def ja_emitida(r):
            if r["status"] == "rascunho":
                return False
            return r["id"] in ligadas or (r["event_id"] == eid if eid else bool(nid) and r["note_id"] == nid)
        rs = db.list_receitas(u["id"], p["id"])
        d = next((r for r in rs if desta(r)), None)
        if not d and any(ja_emitida(r) for r in rs):
            return 0, levou, rid
        ja = d["itens"] if d else []
        add = [x for x in novos if not any(_mesmo(x["nome"], y["nome"]) for y in ja)]
        if add:
            if d:
                db.update_receita(u["id"], d["id"], ja + add)
            else:
                d = db.create_receita(u["id"], p["id"], add, "simples", nid, eid)
        return len(add), levou, (d["id"] if d else rid)
    except Exception as e:
        print("[gravacao] receita da gravação falhou:", type(e).__name__, flush=True)
        return 0, foram, rid


@app.get("/prontuario/remedios")
async def prontuario_remedios(request: Request):
    """Nomes de remédios para sugerir enquanto o médico digita a receita (app/data/remedios.txt)."""
    u, err = _auth_or_401(request)
    if err:
        return err
    return {"nomes": await run_in_threadpool(prescricao.nomes_remedios)}      # lê o arquivo fora do laço de eventos


@app.get("/prontuario/remedios/busca")
async def prontuario_remedios_busca(request: Request, q: str = "", patient_id: str = ""):
    """Substâncias e marcas da base de medicamentos (CMED/Anvisa, app/medicamentos.py) para a barra "Adicionar
    medicamento", cada uma com as apresentações (dose, forma e quantidades de embalagem). Com o paciente (só o id), cada
    resultado traz as alergias do cadastro que batem com ele, para avisar antes de entrar na receita."""
    u, err = _auth_or_401(request)
    if err:
        return err
    itens = await run_in_threadpool(medicamentos.buscar, q[:80])
    if patient_id.isdigit() and itens:
        p = await run_in_threadpool(db.get_patient, u["id"], int(patient_id))
        alergias = (p or {}).get("allergies") or ""
        for it in itens:
            it["alergias"] = scribe.allergy_hits(it["nome"] + " " + it["substancia"], alergias) if alergias else []
    return {"itens": itens}


@app.get("/me/medico")
async def me_medico(request: Request):
    """Dados do médico para a receita (Configurações)."""
    u, err = _auth_or_401(request)
    if err:
        return err
    m = await run_in_threadpool(db.get_medico, u["id"])
    return {"medico": m, "faltam": _faltam_medico(m), "crm_conferido": _crm_travado(u)}


def _crm_travado(u):
    """O CRM/UF desta conta foi conferido no cadastro (CFM ou à mão): não muda em Configurações (vai na receita).
    Contas anteriores à conferência (crm_status vazio) seguem editando."""
    return (u or {}).get("crm_status") == "verificado"


@app.patch("/me/medico")
async def me_medico_muda(request: Request):
    """Nome, CRM/UF, especialidade, endereço e telefone do consultório."""
    u, err = _auth_or_401(request)
    if err:
        return err
    b = await _json(request)
    limpo = lambda k, n: re.sub(r"\s+", " ", str(b.get(k) or "")).strip()[:n]  # noqa: E731
    campos = {k: limpo(k, n) for k, n in (("name", 120), ("especialidade", 80), ("consultorio_endereco", 200),
                                          ("consultorio_telefone", 40)) if k in b}
    if "crm" in b:
        crm = re.sub(r"\D", "", str(b.get("crm") or ""))[:10]
        campos["crm"] = cfm.crm_numero(crm) or crm      # sem zeros à esquerda, como no cadastro (o CRM repetido é achado)
    if "crm_uf" in b:
        uf = str(b.get("crm_uf") or "").strip().upper()
        if uf and uf not in _UFS:
            return JSONResponse({"error": "UF inválida"}, status_code=400)
        campos["crm_uf"] = uf
    if _crm_travado(u) and ("crm" in campos or "crm_uf" in campos or "name" in campos):
        atual = await run_in_threadpool(db.get_medico, u["id"]) or {}
        if any(k in campos and campos[k] != (atual.get(k) or "") for k in ("crm", "crm_uf")):
            return JSONResponse({"error": "O CRM foi conferido no cadastro e não pode ser trocado aqui."}, status_code=400)
        if "name" in campos and campos["name"] != " ".join(str(atual.get("name") or "").split()):
            # o nome foi conferido junto com o CRM (vai com ele na receita): trocá-lo aqui poria o de outra pessoa
            return JSONResponse({"error": "O nome foi conferido no cadastro e não pode ser trocado aqui."}, status_code=400)
    if "receita_papel" in b:
        papel = str(b.get("receita_papel") or "").strip().upper()
        if papel and papel not in ("A4", "A5"):
            return JSONResponse({"error": "papel inválido"}, status_code=400)
        campos["receita_papel"] = papel or None
    if "name" in campos and not campos["name"]:
        return JSONResponse({"error": "o nome não pode ficar vazio"}, status_code=400)
    m = await run_in_threadpool(db.update_medico, u["id"], campos)
    return {"medico": m, "faltam": _faltam_medico(m)}


# ===== cadastros de médicos à espera da conferência do CRM (só administradores: ADMIN_EMAILS) =====
def _admin_or_err(request):
    u, err = _auth_or_401(request)
    if err:
        return None, err
    if not auth.is_admin(u):
        return None, JSONResponse({"error": "sem_permissao"}, status_code=403)
    return u, None


@app.get("/admin/cadastros")
async def admin_cadastros(request: Request):
    """Cadastros pendentes (nome, e-mail, CRM/UF, quando pediu, se outra conta tem o mesmo CRM): o administrador confere
    na busca pública do CFM e aprova ou recusa. E as contas aprovadas à mão que ainda não confirmaram no CFM (nome,
    e-mail, CRM/UF, quando foi aprovada, confirmações que não bateram nas últimas 24 h), para liberar a que ficou presa.
    `dispensa`: a migração 0019 já foi aplicada (sem ela, nenhuma conta pode ser liberada sem confirmar)."""
    u, err = _admin_or_err(request)
    if err:
        return err
    return await run_in_threadpool(_admin_lista)


ADMIN_LISTA = 200          # contas por lista na página de cadastros (as mais antigas primeiro)


def _admin_lista():
    """As duas listas da página de cadastros; `*_mais`: há mais contas do que as ADMIN_LISTA mostradas."""
    pend = db.pending_doctors(limit=ADMIN_LISTA + 1)
    manuais, dispensa = db.manual_doctors(CONF_FALHAS[1], limit=ADMIN_LISTA + 1)
    return {"pendentes": pend[:ADMIN_LISTA], "pendentes_mais": len(pend) > ADMIN_LISTA,
            "manuais": manuais[:ADMIN_LISTA], "manuais_mais": len(manuais) > ADMIN_LISTA, "dispensa": dispensa,
            "cfm": cfm.configured(), "limite_falhas": CONF_FALHAS[0]}


@app.post("/admin/cadastros/aprovar")
async def admin_cadastro_aprova(request: Request):
    return await _admin_decide(request, True)


@app.post("/admin/cadastros/recusar")
async def admin_cadastro_recusa(request: Request):
    return await _admin_decide(request, False)


async def _admin_decide(request, aprovado):
    u, err = _admin_or_err(request)
    if err:
        return err
    return await run_in_threadpool(_admin_decide_now, await _body(request), aprovado)


def _admin_decide_now(b, aprovado):
    """Aprova (conta liberada) ou recusa um cadastro pendente e avisa o médico por e-mail (a falha do e-mail não desfaz)."""
    uid = str(b.get("id") or "").strip().lower()
    if not _UUID.fullmatch(uid):
        return _err("id_invalido")
    try:
        r = db.decide_crm(uid, aprovado)
    except Exception as e:
        print("[cadastro] decisão falhou:", type(e).__name__, flush=True)
        return _err("erro", 500)
    if not r:
        return _err("nao_pendente", 409)                  # já decidido (outro clique, outro administrador)
    print("[cadastro] aprovado" if aprovado else "[cadastro] recusado", flush=True)
    if not aprovado:
        # a agenda conectada no cadastro (_agenda_pede) não fica guardada para quem não vai usar o app
        for prov in integrations.PROVIDERS:
            try:
                integrations.disconnect(uid, prov)
            except Exception as e:
                print("[cadastro] desconectar a agenda falhou:", type(e).__name__, flush=True)
    enviado = False
    if mailer.configured():
        try:
            mailer.send_crm_decision(r["email"], r.get("name") or "", aprovado, confirmar=aprovado and cfm.configured())
            enviado = True
        except Exception as e:
            print("[cadastro] e-mail da decisão falhou:", str(e)[:200], flush=True)
    return {"ok": True, "email_enviado": enviado}


@app.post("/admin/cadastros/liberar")
async def admin_cadastro_libera(request: Request):
    """Conta aprovada à mão presa na confirmação do CPF e do nascimento (o Validar do CFM insiste em "false": dado
    digitado errado na aprovação, cadastro do CFM divergente): o administrador libera sem confirmar. A conta nunca mais é
    pedida a confirmar e as sessões abertas dela deixam de ser barradas. {"id"} em JSON; liberar de novo não muda nada."""
    u, err = _admin_or_err(request)
    if err:
        return err
    return await run_in_threadpool(_admin_libera, await _body(request))


def _admin_libera(b):
    uid = str(b.get("id") or "").strip().lower()
    if not _UUID.fullmatch(uid):
        return _err("id_invalido")
    try:
        r = db.crm_dispensa(uid)
    except db.MigracaoPendente:
        print("[cadastro] liberar sem confirmar: falta a migração 0019 no banco", flush=True)
        return _err("migracao_pendente", 503)
    except Exception as e:
        print("[cadastro] liberação falhou:", type(e).__name__, flush=True)
        return _err("erro", 500)
    if not r:
        return _err("nao_manual", 409)               # não é (mais) conta aprovada à mão: confirmou no CFM, recusada…
    print("[cadastro] liberado sem a confirmação no CFM", flush=True)
    return {"ok": True}


@app.post("/prontuario/access")
async def prontuario_access(request: Request):
    """Registro de acessos do paciente (quem viu/alterou e quando)."""
    u, err = _auth_or_401(request)
    if err:
        return err
    return await run_in_threadpool(_prontuario_access, u, (await _json(request)).get("patient_id"))


def _prontuario_access(u, pid):
    if not str(pid or "").isdigit() or not db.get_patient(u["id"], int(pid)):
        return JSONResponse({"error": "paciente obrigatório"}, status_code=400)
    return {"access": db.list_access(u["id"], int(pid))}


# --- exames anexados (PDF/imagem do laudo) ---
MAX_FILE_BYTES = 10 * 1024 * 1024
_FILE_MAGIC = (("application/pdf", b"%PDF-"), ("image/jpeg", b"\xff\xd8\xff"), ("image/png", b"\x89PNG\r\n\x1a\n"))


def _sniff(b):
    """Tipo pelo conteúdo (nunca pelo que o navegador diz): PDF, JPG, PNG ou WEBP. SVG/HTML não entram."""
    for mime, magic in _FILE_MAGIC:
        if b.startswith(magic):
            return mime
    return "image/webp" if b[:4] == b"RIFF" and b[8:12] == b"WEBP" else None


def _file_name(v):
    n = urllib.parse.unquote(str(v or ""))[:200]
    return re.sub(r"[\x00-\x1f\x7f/\\]+", " ", n).strip() or "exame"


def _file_id_ok(file_id):
    return 0 < file_id < 2 ** 62


@app.post("/prontuario/files")
async def prontuario_file_add(request: Request):
    """Anexa um exame. O corpo é o próprio arquivo; o paciente vai pelo id no cabeçalho (nunca o nome
    na URL). Cabeçalho próprio + tipo não-JSON obrigam o pre-flight: outro site não consegue enviar."""
    u, err = _auth_or_401(request)
    if err:
        return err
    pid = str(request.headers.get("x-patient-id") or "")
    # o banco (até 10 MB por anexo) roda fora do laço de eventos: o servidor tem um processo só
    if not pid.isdigit() or not await run_in_threadpool(db.get_patient, u["id"], int(pid)):
        return JSONResponse({"error": "paciente obrigatório"}, status_code=400)
    cl = request.headers.get("content-length") or ""
    if cl.isdigit() and int(cl) > MAX_FILE_BYTES:
        return JSONResponse({"error": "arquivo maior que 10 MB"}, status_code=413)
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > MAX_FILE_BYTES:
            return JSONResponse({"error": "arquivo maior que 10 MB"}, status_code=413)
    mime = _sniff(bytes(body[:16]))
    if not mime:
        return JSONResponse({"error": "formato não aceito: envie PDF, JPG, PNG ou WEBP"}, status_code=415)
    name = _file_name(request.headers.get("x-file-name"))

    def save():
        f = db.add_file(u["id"], int(pid), name, mime, bytes(body))
        db.log_access(u["id"], "file_add", int(pid))
        return f
    return {"ok": True, "file": await run_in_threadpool(save)}


@app.post("/prontuario/files/list")
async def prontuario_file_list(request: Request):
    u, err = _auth_or_401(request)
    if err:
        return err
    return await run_in_threadpool(_prontuario_file_list, u, (await _json(request)).get("patient_id"))


def _prontuario_file_list(u, pid):
    if not str(pid or "").isdigit() or not db.get_patient(u["id"], int(pid)):
        return JSONResponse({"error": "paciente obrigatório"}, status_code=400)
    return {"files": db.list_files(u["id"], int(pid))}


@app.get("/prontuario/files/{file_id}")
def prontuario_file_get(file_id: int, request: Request):
    """Abre o anexo (só o médico dono). Fica registrado no histórico de acessos."""
    u, err = _auth_or_401(request)
    if err:
        return err
    f = db.get_file(u["id"], file_id) if _file_id_ok(file_id) else None
    if not f:
        return JSONResponse({"error": "anexo não encontrado"}, status_code=404)
    db.log_access(u["id"], "file_view", f["patient_id"], dedupe_minutes=10)
    return Response(f["data"], media_type=f["mime"], headers={
        "Content-Disposition": "inline; filename*=UTF-8''" + urllib.parse.quote(f["name"]),
        "Cache-Control": "private, no-store"})


@app.delete("/prontuario/files/{file_id}")
def prontuario_file_delete(file_id: int, request: Request):
    """Remove um anexo (arquivo errado ou de outro paciente). Fica registrado no histórico de acessos."""
    u, err = _auth_or_401(request)
    if err:
        return err
    pid = db.delete_file(u["id"], file_id) if _file_id_ok(file_id) else None
    if pid is None:
        return JSONResponse({"error": "anexo não encontrado"}, status_code=404)
    db.log_access(u["id"], "file_delete", pid)
    return {"ok": True}


# --- gravação da consulta (só contas liberadas: SCRIBE_EMAILS / SCRIBE_ALL; SCRIBE_OFF desliga) ---
# Para a transcrição, o áudio vem em trechos WAV, fica só na memória durante ela e some; guarda-se o texto (prontuário).
# O áudio original vem à parte (POST /prontuario/recordings/audio, opus em pedaços de 5 s) e fica 1 ano (db.RETENTION)
# para o player do prontuário (decisão de 13/11/2026; docs/audio-contrato.md).
MAX_SEG_BYTES = 5 * 1024 * 1024
MAX_AUDIO_BYTES = 512 * 1024            # um pedaço do áudio guardado (5 s de opus a 24 kbps são ~15 KB)
AUDIO_DAY_BYTES = 300 * 1024 * 1024     # teto de áudio guardado por médico em 24 h
MAX_PART_BYTES = 32 * 1024 * 1024       # teto de uma parte (o GET junta a parte inteira na memória; a página troca a cada 30 min)
_SESS = re.compile(r"[A-Za-z0-9-]{8,64}")  # id da sessão do MediaRecorder (X-Sess), gerado pela página
_AUDIO_MIMES = ("audio/webm", "audio/ogg", "audio/mp4")
_EM_ANDAMENTO = {}                      # (médico, gravação, trecho) → transcrição em curso (um processo só no Render)
MAX_SEG_S = 60                          # trecho normal: 15–30 s
FALANTE_TETO_S = 8                      # teto do rotulador de quem fala (app/falante.py): passou, o trecho fica sem rótulo
SCRIBE_DAY_S = 6 * 3600                 # teto por médico em 24 h


def _scribe_gate(u, chave=True):
    """None se a conta pode gravar; senão a resposta. Desligado (SCRIBE_OFF) ou sem chave → 503: a página
    guarda os trechos e tenta de novo depois. Conta sem a gravação → 403. chave=False: o que não vai à OpenAI (guardar
    o áudio) não depende da chave."""
    if config.SCRIBE_OFF:
        return JSONResponse({"error": "gravação desligada no momento"}, status_code=503)
    if not scribe_on(u):
        return JSONResponse({"error": "gravação não liberada para esta conta"}, status_code=403)
    if chave and not config.OPENAI_API_KEY:
        return JSONResponse({"error": "transcrição indisponível no momento"}, status_code=503)
    return None


def _audio_mime(b):
    """Tipo do áudio guardado pelos bytes do começo do pedaço n = 0 (nunca pelo Content-Type do navegador) ou None."""
    if b[:4] == b"\x1a\x45\xdf\xa3":
        return "audio/webm"
    if b[:4] == b"OggS":
        return "audio/ogg"
    if b[4:8] == b"ftyp":
        return "audio/mp4"
    return None


def _wav_seconds(b):
    """Duração de um WAV PCM 16 bits mono 16 kHz (o formato da página) ou None se for outra coisa."""
    if len(b) < 46 or b[:4] != b"RIFF" or b[8:12] != b"WAVE" or b[12:16] != b"fmt " or b[36:40] != b"data":
        return None
    fmt, ch, rate = struct.unpack("<HHI", b[20:28])
    bits, n = struct.unpack("<H", b[34:36])[0], struct.unpack("<I", b[40:44])[0]
    if fmt != 1 or ch != 1 or rate != 16000 or bits != 16 or not 0 < n <= len(b) - 44:
        return None
    return n / 32000


def _num_or_none(v, lo, hi):
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if lo <= x <= hi else None


def _rec_ids(b):
    ids = [b.get("rec_id")] + (b.get("rec_ids") if isinstance(b.get("rec_ids"), list) else [])
    return [str(x).lower() for x in ids[:20] if _UUID.fullmatch(str(x or "").lower())]


def _years(bd):
    d = _date_or_none(bd)
    if not d:
        return ""
    b, t = datetime.date.fromisoformat(d), datetime.date.today()
    return f"{t.year - b.year - ((t.month, t.day) < (b.month, b.day))} anos"


@app.post("/prontuario/transcribe")
async def prontuario_transcribe(request: Request):
    """Transcreve um trecho da gravação. O corpo é o WAV; paciente, gravação e ordem vão em cabeçalhos (nunca
    o nome). Reenvio do mesmo rec_id + seq devolve o texto já guardado, sem transcrever (nem cobrar) de novo.
    Cabeçalho próprio + tipo não-JSON obrigam o pre-flight: outro site não consegue enviar.
    Sem X-Patient-Id (tela Nova consulta, docs/gravacao.md): a gravação fica sem paciente até o médico ligar um
    (/prontuario/recordings/patient); sem consulta da agenda nem evolução. Gravação que começou sem paciente nunca tem
    rótulo de quem fala (sem o nome o texto não pode ser mascarado), nem depois de ligar."""
    u, err = _auth_or_401(request)
    if err:
        return err
    gate = _scribe_gate(u)
    if gate:
        return gate
    h = request.headers
    pid, rid, seq = str(h.get("x-patient-id") or ""), str(h.get("x-rec-id") or "").lower(), str(h.get("x-seq") or "")
    if not ((pid == "" or re.fullmatch(r"[0-9]{1,18}", pid)) and _UUID.fullmatch(rid) and seq.isdigit() and 0 < int(seq) <= 2000):
        return JSONResponse({"error": "trecho sem identificação"}, status_code=400)
    consent = _iso_or_none(h.get("x-consent"))
    if not consent:
        return JSONResponse({"error": "autorização do paciente obrigatória"}, status_code=400)
    # o servidor tem um processo só: o banco (no Canadá) roda fora do laço de eventos, para um trecho não segurar os outros
    seq, eid = int(seq), str(h.get("x-event-id") or "")[:300] or None
    nid = str(h.get("x-note-id") or "")
    sem_pac = pid == ""                      # Nova consulta: ainda sem paciente (nem consulta da agenda, nem evolução)
    if sem_pac and (eid or nid):
        return JSONResponse({"error": "trecho sem paciente não leva consulta nem evolução"}, status_code=400)

    def paciente_e_trecho():                 # o paciente do médico, se a consulta é dele e, se este trecho já subiu, o texto
        if sem_pac:
            if not db.sem_paciente_pronto():
                return "migracao", None, None, None
            info = db.rec_info(u["id"], rid)  # a gravação deste médico (None: ainda não existe ou é de outro)
            if info and not (info["patient_id"] is None or info["sem_paciente"]):
                return "outra", None, None, None     # gravação feita com paciente: o trecho sem ele não entra
            return None, None, info, info and db.rec_segment(u["id"], rid, seq)
        pt = db.get_patient(u["id"], int(pid))
        outro = bool(pt) and db.event_note_other_patient(u["id"], eid, pt["id"], pt["key"])
        return None, (pt, outro), None, pt and not outro and db.rec_segment(u["id"], rid, seq)
    why, po, _, done = await run_in_threadpool(paciente_e_trecho)
    if why == "migracao":
        return JSONResponse({"error": "gravação sem paciente indisponível no momento"}, status_code=503)
    if why == "outra":
        return JSONResponse({"error": "gravação não encontrada"}, status_code=404)
    p = None
    if not sem_pac:
        p, outro = po
        if not p:
            return JSONResponse({"error": "paciente obrigatório"}, status_code=400)
        if outro:                            # o paciente do evento foi trocado: a gravação não vai para a consulta do outro
            return _outro_paciente()
    if done:
        return {"ok": True, "text": done["text"], "duvidas": done["duvidas"], "falas": done.get("falas") or [], "repetido": True}
    if _rate_limited(request, "transcribe"):
        return JSONResponse({"error": "muitos trechos em pouco tempo"}, status_code=429)
    cl = h.get("content-length") or ""
    if cl.isdigit() and int(cl) > MAX_SEG_BYTES:
        return JSONResponse({"error": "trecho grande demais"}, status_code=413)
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > MAX_SEG_BYTES:
            return JSONResponse({"error": "trecho grande demais"}, status_code=413)
    dur = _wav_seconds(bytes(body))
    if dur is None:
        return JSONResponse({"error": "formato não aceito: WAV 16 kHz mono"}, status_code=415)
    if dur > MAX_SEG_S:
        return JSONResponse({"error": "trecho longo demais"}, status_code=413)

    def prepare():
        if db.rec_seconds_today(u["id"]) + dur > SCRIBE_DAY_S:
            return "teto", None, None
        try:
            info = db.rec_open(u["id"], p["id"] if p else None, rid, eid, int(nid) if nid.isdigit() else None, consent)
        except db.MigracaoPendente:
            return "migracao", None, None
        if not info:
            return "outra", None, None
        return None, db.rec_prev_segment(u["id"], rid, seq), info
    why, prev, info = await run_in_threadpool(prepare)
    if why == "teto":
        return JSONResponse({"error": "limite de 6 horas de gravação em 24 horas"}, status_code=429)
    if why == "migracao":
        return JSONResponse({"error": "gravação sem paciente indisponível no momento"}, status_code=503)
    if why == "outra":
        return JSONResponse({"error": "gravação não encontrada"}, status_code=404)
    # começou sem paciente (mesmo já ligada): nada de rótulo; o paciente do registro de acesso é o ligado, se já há
    # fechado por padrão: só rotula com o que rec_open acabou de ler dizendo, explicitamente, que não começou sem paciente
    rotula = bool(p) and isinstance(info, dict) and info.get("sem_paciente") is False
    log_pid = p["id"] if p else (info.get("patient_id") if isinstance(info, dict) else None)
    key = (u["id"], rid, seq)
    if key in _EM_ANDAMENTO:      # o mesmo trecho já está sendo transcrito (outra aba, reenvio depois do corte de 100 s)
        r = await asyncio.shield(_EM_ANDAMENTO[key])
        if not r:
            return JSONResponse({"error": "a transcrição falhou; o trecho fica guardado e é enviado de novo"}, status_code=502)
        return {"ok": True, "text": r["text"], "duvidas": r["duvidas"], "falas": r.get("falas") or [], "repetido": True}
    fut = _EM_ANDAMENTO[key] = asyncio.get_running_loop().create_future()
    t0 = time.time()
    try:
        # contexto: o fim do trecho anterior, sem CPF, telefone e e-mail; o nome falado fica (o áudio já o tem)
        r = await stt.atranscribe(bytes(body), "audio/wav", prompt=scribe.mask_docs(prev["text"]), keywords=scribe.keywords(p))
        at = _num_or_none(h.get("x-at"), 0, 24 * 3600) or 0.0
        # quem fala em cada fala (docs/falante-contrato.md): só o texto mascarado vai ao modelo; falhou ou passou de
        # FALANTE_TETO_S, o trecho segue sem rótulo (nunca derruba a transcrição)
        falas = []
        if rotula and (r.get("text") or "").strip():
            try:
                falas = await asyncio.wait_for(falante.arotular(r["text"], p["name"], at, dur, prev), FALANTE_TETO_S)
            except Exception as e:                          # o log nunca leva conteúdo
                print("[falante] sem rótulo:", type(e).__name__, flush=True)
        r = dict(r, falas=falas or [])

        def save():
            gravou = db.rec_add_segment(u["id"], rid, seq, at, dur, r["text"], r["duvidas"], r["falas"])
            db.log_access(u["id"], "recording", log_pid, dedupe_minutes=180)
            return None if gravou is not False else db.rec_segment(u["id"], rid, seq)
        ja = await run_in_threadpool(save)
        if ja:                                  # outro pedido gravou este trecho antes: vale o texto e as falas do banco
            r = dict(r, text=ja["text"], duvidas=ja["duvidas"], falas=ja.get("falas") or [])
        fut.set_result(r)
    except Exception as e:                                  # o log nunca leva conteúdo
        print("[gravacao] transcrição falhou:", type(e).__name__, flush=True)
        return JSONResponse({"error": "a transcrição falhou; o trecho fica guardado e é enviado de novo"}, status_code=502)
    finally:
        if not fut.done():
            fut.set_result(None)
        _EM_ANDAMENTO.pop(key, None)
    print(f"[gravacao] trecho {seq}: {dur:.1f} s transcritos em {time.time() - t0:.1f} s, {len(r['falas'])} falas", flush=True)
    return {"ok": True, "text": r["text"], "duvidas": r["duvidas"], "falas": r["falas"]}


def _rec_patient(u, b):
    pid = b.get("patient_id")
    return db.get_patient(u["id"], int(pid)) if str(pid or "").isdigit() else None


def _rec_where(b):
    nid = int(b["note_id"]) if str(b.get("note_id") or "").isdigit() else None
    eid = str(b.get("event_id") or "")[:300] or None
    # consulta avulsa ainda sem evolução: a gravação feita até aqui não tem consulta nem evolução. Consulta que já tem
    # evolução acha as gravações por ela (salvar a evolução liga a gravação): nunca pega a de outra consulta avulsa
    return eid, nid, _rec_ids(b), bool(b.get("orfas")) and not eid and nid is None


@app.post("/prontuario/recordings/state")
async def prontuario_recordings_state(request: Request):
    """O que já foi transcrito nesta consulta (para continuar depois que a aba fechou ou a internet caiu)."""
    u, err = _auth_or_401(request)
    if err:
        return err
    b = await _json(request)
    if b.get("sem_paciente") is True:        # Nova consulta: só pelos ids, só as deste médico que ainda estão sem paciente
        try:
            recs = await run_in_threadpool(lambda: db.rec_list(u["id"], None, None, None, _rec_ids(b), sem_paciente=True))
        except db.MigracaoPendente:
            return JSONResponse({"error": "gravação sem paciente indisponível no momento"}, status_code=503)
    else:
        p = await run_in_threadpool(_rec_patient, u, b)
        if not p:
            return JSONResponse({"error": "paciente obrigatório"}, status_code=400)
        recs = await run_in_threadpool(db.rec_list, u["id"], p["id"], *_rec_where(b))
    # audio: as partes do áudio guardado ({part, at, upto}, só números); vazio nas gravações de antes da mudança
    return {"recordings": [dict({k: r[k] for k in ("rec_id", "status", "consent_at", "seconds", "updated_at", "segments", "scribe")},
                                audio=r.get("audio") or []) for r in recs]}


@app.post("/prontuario/recordings/pendentes")
async def prontuario_recordings_pendentes(request: Request):
    """As gravações deste médico ainda sem paciente (Nova consulta), da mais nova para a mais antiga: só ids, datas e
    segundos — nada de texto nem nome."""
    u, err = _auth_or_401(request)
    if err:
        return err
    await _json(request)
    try:
        recs = await run_in_threadpool(db.rec_pendentes, u["id"], 100)
    except db.MigracaoPendente:
        return JSONResponse({"error": "gravação sem paciente indisponível no momento"}, status_code=503)
    return {"recordings": [{k: r[k] for k in ("rec_id", "created_at", "updated_at", "seconds")} for r in recs]}


def _rec_troca(u, rids, pid, de=None, note_ids=(), rx_ids=()):
    """db.rec_set_patient com a vez da receita do paciente anterior (_rx_lock e _trava_rx, como a geração e o salvar da
    evolução): uma geração de A que termina durante a troca ou guarda antes (e a troca apaga o rascunho dela) ou acha a
    gravação já sem A e não guarda nada (o save do /prontuario/scribe); um salvar de A espera e vê a gravação já de B."""
    antes = sorted({i["patient_id"] for i in (db.rec_info(u["id"], r) for r in rids)
                    if i and i["patient_id"] is not None and i["patient_id"] != pid} | ({de} if de not in (None, pid) else set()))
    da_grav = lambda it, meds: (isinstance(it, dict) and it.get("origem") == "gravacao" and bool(it.get("nome"))  # noqa: E731
                                and any(_mesmo(it["nome"], m) for m in meds or ()))
    with contextlib.ExitStack() as st:
        tem = set()
        for a in antes:
            lk = _rx_lock(u["id"], a)
            if id(lk) not in tem and lk.acquire(timeout=30):   # dois pacientes na mesma trava: uma vez só
                tem.add(id(lk)); st.callback(lk.release)
            st.enter_context(_trava_rx(u["id"], a))
        return db.rec_set_patient(u["id"], rids, pid, de=de, note_ids=note_ids, rx_ids=rx_ids, da_gravacao=da_grav)


@app.post("/prontuario/recordings/patient")
async def prontuario_recordings_patient(request: Request):
    """Liga um paciente do médico às gravações que começaram sem paciente: {rec_ids, patient_id} — só de nenhum paciente
    para este (refazer vale); já de outro → 409 (uma aba antiga nunca desfaz uma troca). Ou TROCA o paciente antes de
    assinar (20/11): {rec_ids, patient_id, de, note_id, receita_ids} — de: o paciente que a tela mostra; note_id e
    receita_ids: a evolução e as receitas da tela (feitas antes de a gravação ser ligada); sem gravação no servidor,
    rec_ids vazio. Gravação de outro médico, que não começou sem paciente ou com outro paciente que não `de` → 409;
    evolução assinada ou receita emitida → 409 {assinada: true}; nada muda. Na troca o que foi escrito para `de` sai e a
    geração volta a ser feita (db.rec_set_patient). Só ids; a ligação e a troca ficam no histórico de acessos (a troca
    também no paciente anterior)."""
    u, err = _auth_or_401(request)
    if err:
        return err
    gate = _scribe_gate(u, chave=False)
    if gate:
        return gate
    b = await _json(request)
    rids = _rec_ids(b)
    de = b.get("de") if isinstance(b.get("de"), int) and not isinstance(b.get("de"), bool) else None
    if not rids and de is None:
        return JSONResponse({"error": "gravação sem identificação"}, status_code=400)
    if _rate_limited(request, "rec_patient", key=u["id"]):
        return JSONResponse({"error": "muitos pedidos em pouco tempo"}, status_code=429)
    p = await run_in_threadpool(_rec_patient, u, b)
    if not p:
        return JSONResponse({"error": "paciente obrigatório"}, status_code=400)
    nids = [b["note_id"]] if isinstance(b.get("note_id"), int) and not isinstance(b.get("note_id"), bool) else []
    xids = _rec_ids({"rec_ids": b.get("receita_ids")})
    try:
        st, n, trocas = await run_in_threadpool(_rec_troca, u, rids, p["id"], de, nids, xids)
    except db.MigracaoPendente:
        return JSONResponse({"error": "gravação sem paciente indisponível no momento"}, status_code=503)
    if st == "paciente":
        return JSONResponse({"error": "paciente obrigatório"}, status_code=400)
    if st == "assinada":
        return JSONResponse({"error": "a consulta já foi assinada: o paciente não muda mais", "assinada": True}, status_code=409)
    if st != "ok":
        return JSONResponse({"error": "gravação de outro paciente ou não encontrada"}, status_code=409)
    trocou = de is not None and de != p["id"]
    for antes in sorted({a for _, a in trocas} | ({de} if trocou else set())):
        await run_in_threadpool(db.log_access, u["id"], "recording_patient_change", antes)
    await run_in_threadpool(db.log_access, u["id"], "recording_patient", p["id"])
    return dict({"ok": True, "n": n}, **({"trocou": True} if trocou else {}))


@app.post("/prontuario/recordings/fala")
async def prontuario_recording_fala(request: Request):
    """O médico troca à mão quem fala em uma fala da transcrição: {patient_id, rec_id, seq, i, q} (q: m, p ou a). Só na
    gravação deste médico e paciente e numa fala que existe; fica marcada manual e no histórico de acessos."""
    u, err = _auth_or_401(request)
    if err:
        return err
    b = await _json(request)
    rid, seq, i, q = str(b.get("rec_id") or "").lower(), b.get("seq"), b.get("i"), b.get("q")
    inteiro = lambda x, lo, hi: isinstance(x, int) and not isinstance(x, bool) and lo <= x <= hi
    if not (_UUID.fullmatch(rid) and inteiro(seq, 1, 2000) and inteiro(i, 0, 999) and q in db.FALA_Q):
        return JSONResponse({"error": "fala sem identificação"}, status_code=400)
    p = await run_in_threadpool(_rec_patient, u, b)
    if not p:
        return JSONResponse({"error": "paciente obrigatório"}, status_code=400)
    if _rate_limited(request, "fala", key=u["id"]):
        return JSONResponse({"error": "muitas trocas em pouco tempo"}, status_code=429)
    try:
        falas = await run_in_threadpool(db.rec_set_fala, u["id"], p["id"], rid, seq, i, q)
    except db.MigracaoPendente:
        return JSONResponse({"error": "rótulos indisponíveis no momento"}, status_code=503)
    if falas is None:
        return JSONResponse({"error": "fala não encontrada"}, status_code=404)
    await run_in_threadpool(db.log_access, u["id"], "recording_edit", p["id"])
    return {"ok": True, "falas": falas}


@app.post("/prontuario/recordings/texto")
async def prontuario_recording_texto(request: Request):
    """O médico corrige à mão o texto de uma fala da transcrição: {patient_id, rec_id, seq, i, t} (i ausente: o trecho
    sem falas). Substitui o texto (o original não fica); só na gravação deste médico e paciente, numa fala que existe e
    antes de assinar. Fica no histórico de acessos; o texto nunca vai ao log."""
    u, err = _auth_or_401(request)
    if err:
        return err
    b = await _json(request)
    rid, seq, i, t = str(b.get("rec_id") or "").lower(), b.get("seq"), b.get("i"), b.get("t")
    inteiro = lambda x, lo, hi: isinstance(x, int) and not isinstance(x, bool) and lo <= x <= hi
    if not (_UUID.fullmatch(rid) and inteiro(seq, 1, 2000) and (i is None or inteiro(i, 0, 999)) and isinstance(t, str)
            and t.strip()):
        return JSONResponse({"error": "fala sem identificação"}, status_code=400)
    if len(t.strip()) > db.MAX_FALA_CHARS:
        return JSONResponse({"error": "texto longo demais"}, status_code=413)
    p = await run_in_threadpool(_rec_patient, u, b)
    if not p:
        return JSONResponse({"error": "paciente obrigatório"}, status_code=400)
    if _rate_limited(request, "fala", key=u["id"]):
        return JSONResponse({"error": "muitas correções em pouco tempo"}, status_code=429)
    r = await run_in_threadpool(db.rec_set_texto, u["id"], p["id"], rid, seq, i, t)
    if r is None:
        return JSONResponse({"error": "fala não encontrada ou consulta assinada"}, status_code=404)
    await run_in_threadpool(db.log_access, u["id"], "recording_edit", p["id"])
    return {"ok": True, "text": r["text"], "falas": r["falas"], "duvidas": r["duvidas"]}


@app.post("/prontuario/recordings/audio")
async def prontuario_recording_audio_add(request: Request):
    """Guarda um pedaço do áudio original da gravação (1 ano, para o player do prontuário). O corpo são os bytes do
    pedaço (application/octet-stream: tipo não-JSON + cabeçalhos próprios obrigam o pre-flight); paciente, gravação,
    parte e pedaço vão em cabeçalhos (nunca o nome). Nunca cria a gravação: antes do primeiro trecho transcrito → 409
    e a página tenta de novo. Não vai à OpenAI: não depende da chave. Sem X-Patient-Id (Nova consulta): só na gravação
    deste médico que começou sem paciente (ainda sem ou já ligada)."""
    u, err = _auth_or_401(request)
    if err:
        return err
    gate = _scribe_gate(u, chave=False)
    if gate:
        return gate
    h = request.headers
    pid, rid = str(h.get("x-patient-id") or ""), str(h.get("x-rec-id") or "").lower()
    part, n, sess = str(h.get("x-part") or ""), str(h.get("x-n") or ""), str(h.get("x-sess") or "")
    at, upto = _num_or_none(h.get("x-at"), 0, 24 * 3600), _num_or_none(h.get("x-upto"), 0, 24 * 3600)
    if not ((pid == "" or re.fullmatch(r"[0-9]{1,18}", pid)) and _UUID.fullmatch(rid) and re.fullmatch(r"[0-9]{1,3}", part)
            and re.fullmatch(r"[0-9]{1,4}", n) and _SESS.fullmatch(sess) and at is not None and upto is not None
            and upto >= at):
        return JSONResponse({"error": "pedaço sem identificação"}, status_code=400)
    part, n, eid = int(part), int(n), str(h.get("x-event-id") or "")[:300] or None
    p = None
    if pid == "":                            # Nova consulta: sem paciente não há consulta da agenda
        if eid:
            return JSONResponse({"error": "pedaço sem paciente não leva consulta"}, status_code=400)
    else:
        def paciente():
            pt = db.get_patient(u["id"], int(pid))
            return pt, bool(pt) and db.event_note_other_patient(u["id"], eid, pt["id"], pt["key"])
        p, outro = await run_in_threadpool(paciente)
        if not p:
            return JSONResponse({"error": "paciente obrigatório"}, status_code=400)
        if outro:                            # o paciente do evento foi trocado: o áudio não vai para a consulta do outro
            return _outro_paciente()
    if _rate_limited(request, "audio", key=u["id"]):     # por conta, não por IP: clínica com vários médicos atrás de um NAT
        return JSONResponse({"error": "muitos pedaços em pouco tempo"}, status_code=429)
    cl = h.get("content-length") or ""
    if cl.isdigit() and int(cl) > MAX_AUDIO_BYTES:
        return JSONResponse({"error": "pedaço grande demais"}, status_code=413)
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > MAX_AUDIO_BYTES:
            return JSONResponse({"error": "pedaço grande demais"}, status_code=413)
    if not body:
        return JSONResponse({"error": "pedaço vazio"}, status_code=400)
    mime = None
    if n == 0:                               # o tipo vem dos bytes do primeiro pedaço da parte; os outros herdam
        mime = _audio_mime(bytes(body[:12]))
        if not mime:
            return JSONResponse({"error": "formato não aceito: webm, ogg ou mp4"}, status_code=415)
    try:
        st = await run_in_threadpool(db.rec_add_audio, u["id"], p["id"] if p else None, rid, part, n, at, upto, mime, bytes(body),
                                     AUDIO_DAY_BYTES, sess=sess, max_part_bytes=MAX_PART_BYTES)
    except db.MigracaoPendente:
        return JSONResponse({"error": "áudio indisponível no momento"}, status_code=503)
    if st == "sem_gravacao":
        return JSONResponse({"error": "gravação ainda não começou"}, status_code=409)
    if st == "sem_inicio":
        return JSONResponse({"error": "o começo desta parte ainda não chegou"}, status_code=409)
    if st == "ocupada":                      # outra sessão (outra aba) já usa este número de parte: a página renumera
        return JSONResponse({"error": "parte ocupada", "parte_ocupada": True}, status_code=409)
    if st == "teto":
        return JSONResponse({"error": "limite de áudio guardado em 24 horas"}, status_code=429)
    if st == "teto_parte":                   # a página começa outra parte
        return JSONResponse({"error": "limite de áudio desta parte", "teto_parte": True}, status_code=429)
    if st == "repetido":
        return {"ok": True, "repetido": True}
    print(f"[audio] pedaço {part}/{n}: {len(body)} bytes", flush=True)   # o log só leva números
    return {"ok": True}


@app.get("/prontuario/recordings/audio")
def prontuario_recording_audio_get(request: Request, rec_id: str = "", part: str = ""):
    """Toca uma parte do áudio guardado (só o médico dono): os pedaços contíguos a partir do primeiro. Na URL só ids.
    Fica registrado no histórico de acessos."""
    u, err = _auth_or_401(request)
    if err:
        return err
    rid = str(rec_id or "").lower()
    if not (_UUID.fullmatch(rid) and re.fullmatch(r"[0-9]{1,3}", str(part or ""))):
        return JSONResponse({"error": "áudio sem identificação"}, status_code=400)
    a = db.rec_audio(u["id"], rid, int(part))
    if not a or a["mime"] not in _AUDIO_MIMES:
        return JSONResponse({"error": "áudio não encontrado"}, status_code=404)
    db.log_access(u["id"], "recording_listen", a["patient_id"], dedupe_minutes=10)
    return Response(a["data"], media_type=a["mime"], headers={
        "Cache-Control": "private, no-store", "Content-Disposition": "inline",
        "Cross-Origin-Resource-Policy": "same-origin"})


def _line(obj):
    return json.dumps(obj, ensure_ascii=False) + "\n"


@app.post("/prontuario/scribe")
async def prontuario_scribe(request: Request):
    """Escreve a evolução a partir das transcrições da consulta e confere (sem IA) números, remédios, doses,
    alergias, sinais vitais e CID. Responde em linhas JSON (progresso, depois o resultado): a geração leva
    uns 10–20 s e a linha de progresso mantém a conexão viva (o Cloudflare corta resposta parada em 100 s).
    Vai ao modelo só texto mascarado (nome, CPF, telefone, e-mail), o cadastro e o perfil de escrita."""
    t0 = time.monotonic()
    u, err = _auth_or_401(request)
    if err:
        return err
    gate = _scribe_gate(u)
    if gate:
        return gate
    b = await _json(request)
    # segundos entre o "Encerrar" e este pedido (trechos ainda subindo): entram no tempo até a evolução pronta (critério 5)
    espera = b["espera_s"] if isinstance(b.get("espera_s"), int) and not isinstance(b["espera_s"], bool) and 0 <= b["espera_s"] <= 3600 else 0
    p = await run_in_threadpool(_rec_patient, u, b)
    if not p:
        return JSONResponse({"error": "paciente obrigatório"}, status_code=400)
    eid, nid, rids, _ = _rec_where(b)
    if eid and await run_in_threadpool(db.event_note_other_patient, u["id"], eid, p["id"], p["key"]):
        return _outro_paciente()             # o paciente do evento foi trocado: nada do outro vai ao modelo nem à receita
    if _rate_limited(request, "scribe"):
        return JSONResponse({"error": "muitos pedidos em pouco tempo"}, status_code=429)
    recs = await run_in_threadpool(db.rec_list, u["id"], p["id"], eid, nid, rids)
    segs, table = [], []                     # numeração única para o modelo, mesmo com mais de uma gravação
    for r in recs:
        for s in r["segments"]:
            if (s.get("text") or "").strip():
                table.append({"n": len(table) + 1, "rec_id": r["rec_id"], "seq": s["seq"], "at": s["at"]})
                segs.append({"seq": len(table), "at": s["at"], "text": s["text"], "duvidas": s.get("duvidas") or []})
    if not segs:
        return JSONResponse({"error": "nada transcrito nesta consulta ainda"}, status_code=400)
    mode = "soap" if b.get("mode") == "soap" else "free"
    cad = {"age": _years(p.get("birth_date")), "sex": p.get("sex") or "", "problems": p["problems"],
           "medications": p["medications"], "allergies": p["allergies"]}
    profile, last = await run_in_threadpool(lambda: (scribe.writing_profile(db.recent_notes(u["id"])),
                                                     db.last_note_content(u["id"], p["id"], nid, eid)))
    msgs = scribe.build_messages(segs, mode, cad, profile, last, p["name"])

    async def run():
        yield _line({"step": "escrevendo", "trechos": len(segs)})
        task = asyncio.ensure_future(asyncio.to_thread(scribe.ask_model, msgs))
        while True:
            done, _ = await asyncio.wait({task}, timeout=8)
            if done:
                break
            yield _line({"step": "escrevendo"})
        try:
            raw = task.result()
        except Exception as e:                              # o log nunca leva conteúdo
            print("[gravacao] geração falhou:", type(e).__name__, flush=True)
            yield _line({"error": "o serviço de IA não respondeu"})
            return
        yield _line({"step": "conferindo"})
        res, flags, _ = scribe.finish(raw, segs, mode, cad, p["name"])
        fields = scribe.render_text(res)
        if not any(v.strip() for v in fields.values()):
            yield _line({"error": "a IA não devolveu uma evolução válida"})
            return
        meta = _scribe_rastreio({
            "rec_ids": [r["rec_id"] for r in recs], "prompt": scribe.PROMPT_VERSION, "model": config.OPENAI_SCRIBE_MODEL,
            "segundos": int(sum(r["seconds"] or 0 for r in recs)),
            "consent_at": recs[0]["consent_at"], "generated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "pontos": {k: sum(1 for f in flags if f["nivel"] == k) for k in ("alto", "medio", "info")},
            "gen_s": min(3600, espera + round(time.monotonic() - t0))})       # guardado: volta ao recarregar a página
        # de quais trechos (a numeração da tabela `segs`) veio cada parte da evolução: a tela põe um destaque no primeiro
        fsrc = {k: sorted({n for it in v for n in (it.get("src") or [])}) for k, v in res["fields"].items()}
        result = dict(res, fields=fields, fields_src=fsrc)

        def save():
            # 1º a geração (com o que já estava lembrado), 2º a receita, 3º o que ela tratou: a receita só muda com a
            # evolução válida e já guardada, e só fica lembrado o que de fato passou por ela — um remédio que o médico
            # tirou não volta, nem numa geração que o cita de novo depois de outra que não citou
            def guarda(nomes, rx):
                db.rec_generated(u["id"], p["id"], meta["rec_ids"], dict(meta, saida={"result": result, "flags": flags, "segs": table},
                                                                           receita_meds=nomes, receita_id=rx), nid)
            lk = _rx_lock(u["id"], p["id"])
            vez = lk.acquire(timeout=30)                 # banco travado na outra geração: segue sem a vez (como antes)
            try:
                with _trava_rx(u["id"], p["id"]):
                    agora = db.rec_list(u["id"], p["id"], eid, nid, rids)   # relida: outra geração pode ter terminado enquanto o modelo escrevia
                    if not agora:                # o paciente da gravação foi trocado enquanto o modelo escrevia: nada fica neste
                        return None
                    foram, rx0 = _lembrados(_meds_gerados(agora)), next(iter(_receitas_ligadas(agora)), None)
                    guarda(foram, rx0)
                    db.log_access(u["id"], "scribe", p["id"], nid)
                    n, levou, rx = _receita_da_gravacao(u, p, eid, nid, res.get("meds"), agora)    # remédios → rascunho da receita
                    if levou != foram or rx != rx0:
                        try:
                            guarda(levou, rx)
                        except Exception as e:
                            print("[gravacao] memória da receita falhou:", type(e).__name__, flush=True)
            finally:
                if vez:
                    lk.release()
            return n
        n_rx = await run_in_threadpool(save)
        if n_rx is None:                         # trocado o paciente no meio: a evolução de um não vai para o outro
            yield _line({"error": "o paciente desta consulta foi trocado: gere a evolução de novo", "trocado": True})
            return
        yield _line({"ok": True, "result": result, "flags": flags, "segs": table, "meta": meta, "receita": n_rx})
    return StreamingResponse(run(), media_type="application/x-ndjson", headers={"X-Accel-Buffering": "no"})


@app.delete("/prontuario/recordings/{rec_id}")
def prontuario_recording_delete(rec_id: str, request: Request):
    """Apaga a transcrição de uma gravação. Fica registrado no histórico de acessos."""
    u, err = _auth_or_401(request)
    if err:
        return err
    apagou = db.rec_delete(u["id"], rec_id.lower()) if _UUID.fullmatch(rec_id.lower()) else None
    if not apagou:                           # gravação ainda sem paciente também apaga (patient_id None não é "não achou")
        return JSONResponse({"error": "gravação não encontrada"}, status_code=404)
    db.log_access(u["id"], "recording_delete", apagou.get("patient_id"))
    return {"ok": True}


# --- CID-10 (tabela oficial do DATASUS): busca para o diagnóstico da evolução ---
@app.get("/cid10")
def cid10_search(request: Request, q: str = "", limit: int = 20):
    """Busca por código ou descrição. O termo é clínico (não identifica paciente)."""
    u, err = _auth_or_401(request)
    if err:
        return err
    return {"items": cid10.search(q, max(1, min(limit, 50)))}


# --- pacientes: o campo "Paciente" da agenda escolhe um existente ou cria um novo ---
PATIENTS_LIST = 1000          # GET /patients: os usados mais recentemente; com mais que isso, a busca vai ao servidor


@app.get("/patients")
def patients_list(request: Request):
    """Lista do médico (a busca filtra no navegador; nome nunca vai em URL). more: há mais pacientes que a lista,
    e a busca da tela pergunta também a POST /patients/search."""
    u, err = _auth_or_401(request)
    if err:
        return err
    exemplo.garante(u["id"])                            # conta que nunca recebeu a paciente de exemplo ganha a sua
    ps = db.list_patients(u["id"], PATIENTS_LIST + 1)
    return {"patients": ps[:PATIENTS_LIST], "more": len(ps) > PATIENTS_LIST}


@app.post("/patients/search")
async def patients_search(request: Request):
    """Busca pelo nome entre TODOS os pacientes do médico (o nome vai no corpo, nunca na URL)."""
    u, err = _auth_or_401(request)
    if err:
        return err
    q = str((await _json(request)).get("q") or "")[:200]
    if not db.patient_key(q):
        return {"patients": []}
    return {"patients": await run_in_threadpool(db.list_patients, u["id"], 200, q)}


@app.post("/patients")
async def patients_create(request: Request):
    """Cria o paciente. Já existe alguém com o mesmo nome → 409 com os homônimos, a menos que
    a tela confirme (force=true) que é outra pessoa."""
    u, err = _auth_or_401(request)
    if err:
        return err
    return await run_in_threadpool(_patients_create, u, await _json(request))     # banco fora do laço de eventos


def _patients_create(u, payload):
    f, msg = _patient_fields(payload, partial=False)
    if msg:
        return JSONResponse({"error": msg}, status_code=400)
    other = db.find_by_cpf(u["id"], f.get("cpf"))
    if other:
        return JSONResponse({"error": f"CPF já cadastrado para {other['name']}"}, status_code=409)
    same = db.find_patients(u["id"], f["name"])
    if same and not payload.get("force"):
        return JSONResponse({"error": "já existe paciente com esse nome", "duplicates":
                             [{"id": x["id"], "name": x["name"], "birth_date": x["birth_date"]} for x in same]},
                            status_code=409)
    try:
        p = db.create_patient(u["id"], f["name"], f.get("birth_date"), f.get("sex"), f.get("cpf"), f.get("phone"),
                              email=f.get("email"), coverage=f.get("coverage"), health_plan=f.get("health_plan"))
    except db.MigracaoPendente:
        return JSONResponse({"error": "o cadastro com e-mail e convênio ainda não está disponível"}, status_code=503)
    except Exception as e:                               # o erro do banco traz a linha (nome, e-mail, plano): só o tipo no log
        print("patients_create:", type(e).__name__)
        return JSONResponse({"error": "não foi possível criar o paciente"}, status_code=500)
    db.log_access(u["id"], "patient_create", p["id"])
    return {"ok": True, "patient": {k: v for k, v in p.items() if k != "key"}, "created": True}


@app.patch("/patients/{patient_id}")
async def patients_update(patient_id: int, request: Request):
    """Atualiza cadastro e/ou resumo clínico (alergias, problemas, medicações)."""
    u, err = _auth_or_401(request)
    if err:
        return err
    return await run_in_threadpool(_patients_update, u, patient_id, await _json(request))


def _patients_update(u, patient_id, payload):
    f, msg = _patient_fields(payload)
    if msg:
        return JSONResponse({"error": msg}, status_code=400)
    other = db.find_by_cpf(u["id"], f.get("cpf"), exclude_id=patient_id)
    if other:
        return JSONResponse({"error": f"CPF já cadastrado para {other['name']}"}, status_code=409)
    try:
        p = db.update_patient(u["id"], patient_id, f)
    except db.MigracaoPendente:
        return JSONResponse({"error": "o cadastro com e-mail e convênio ainda não está disponível"}, status_code=503)
    except Exception as e:                               # o erro do banco traz a linha (nome, e-mail, plano): só o tipo no log
        print("patients_update:", type(e).__name__)
        return JSONResponse({"error": "não foi possível salvar o paciente"}, status_code=500)
    if not p:
        return JSONResponse({"error": "paciente não encontrado"}, status_code=404)
    db.log_access(u["id"], "patient_update", patient_id)
    return {"ok": True, "patient": {k: v for k, v in p.items() if k != "key"}}


@app.delete("/patients/{patient_id}")
def patients_delete(patient_id: int, request: Request):
    """Só exclui cadastro sem prontuário (anotações clínicas são guardadas)."""
    u, err = _auth_or_401(request)
    if err:
        return err
    r = db.delete_patient(u["id"], patient_id)
    if r == "not_found":
        return JSONResponse({"error": "paciente não encontrado"}, status_code=404)
    if r == "has_notes":
        return JSONResponse({"error": "paciente com prontuário não pode ser excluído"}, status_code=409)
    return {"ok": True}


# serve o front-end (web/) na mesma origem — registrado por último para não
# sombrear as rotas acima. Abra http://127.0.0.1:8000/opendoctor-agenda.html
if os.path.isdir(WEB_DIR):
    app.mount("/", StaticFiles(directory=WEB_DIR, html=True), name="web")
