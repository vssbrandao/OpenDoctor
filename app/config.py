"""Configuração via .env (carregado sem dependências)."""
import os

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load_env(path=None):
    path = path or os.path.join(ROOT, ".env")
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as fh:
        for raw in fh:
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            os.environ.setdefault(key.strip(), val.strip().strip('"').strip("'"))


load_env()


def _req(name):
    v = os.environ.get(name, "").strip()
    if not v:
        raise SystemExit(f"Config faltando: defina {name} no .env (veja .env.example).")
    return v


DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
OPENAI_API_KEY = os.environ.get("OPENAI_API_KEY", "").strip()
OPENAI_MODEL = os.environ.get("OPENAI_MODEL", "gpt-5.4").strip()
# modelo barato p/ chamadas auxiliares (planejamento, extração, follow-ups)
OPENAI_FAST_MODEL = os.environ.get("OPENAI_FAST_MODEL", "gpt-4o-mini").strip()
# gravação da consulta: transcritor e modelo que escreve a evolução (escolhidos pela avaliação de qualidade)
OPENAI_STT_MODEL = os.environ.get("OPENAI_STT_MODEL", "gpt-transcribe").strip()
OPENAI_SCRIBE_MODEL = os.environ.get("OPENAI_SCRIBE_MODEL", "gpt-5.4").strip()
OPENAI_PRESC_MODEL = os.environ.get("OPENAI_PRESC_MODEL", "gpt-5.4").strip()   # possíveis prescrições (aba Prescrições)
# quem fala em cada fala da transcrição (app/falante.py): modelo barato, só texto mascarado, resposta curta
OPENAI_FALANTE_MODEL = os.environ.get("OPENAI_FALANTE_MODEL", "gpt-5.4-mini").strip()
OPENAI_FALANTE_REASONING = os.environ.get("OPENAI_FALANTE_REASONING", "low").strip()
# quem tem a gravação real: todos (padrão desde 24/11/2026, decisão do usuário); SCRIBE_ALL=0 volta à lista de e-mails
# (separados por vírgula); SCRIBE_OFF=1 desliga na hora
SCRIBE_EMAILS = {e.strip().lower() for e in os.environ.get("SCRIBE_EMAILS", "").split(",") if e.strip()}
SCRIBE_ALL = os.environ.get("SCRIBE_ALL", "1").strip() != "0"
SCRIBE_OFF = os.environ.get("SCRIBE_OFF", "").strip() == "1"
# termos de exame físico como palavras-chave da transcrição: acertam termos ("abaulado"), mas a transcrição fica
# confiante demais e a marcação de dúvida cai de 20% para 6% dos erros (avaliação de 15/10/2026). Desligado até
# testar com gravações de voz real.
SCRIBE_KW_EXAME = os.environ.get("SCRIBE_KW_EXAME", "").strip() == "1"
# modelos de raciocínio (gpt-5.x): esforço e orçamento extra p/ o raciocínio
REASONING_EFFORT = os.environ.get("OPENAI_REASONING_EFFORT", "low").strip()
REASONING_TOKEN_BUDGET = int(os.environ.get("OPENAI_REASONING_TOKEN_BUDGET", "4000"))
VERBOSITY = os.environ.get("OPENAI_VERBOSITY", "low").strip()   # low | medium | high
# a resposta do assistente (/ask): mais raciocínio, mais texto e mais espaço que as chamadas auxiliares (a resposta de
# caso clínico, como a do ChatGPT, passa de 1.000 palavras com tabelas)
# (medido em 15/11/2026: com "medium" a 1ª frase levava ~73 s; o padrão vem da medição de compara_respostas)
ASK_REASONING_EFFORT = os.environ.get("ASK_REASONING_EFFORT", "low").strip()
ASK_VERBOSITY = os.environ.get("ASK_VERBOSITY", "low").strip()
ASK_MAX_TOKENS = int(os.environ.get("ASK_MAX_TOKENS", "4500"))
EMBEDDING_MODEL = os.environ.get("EMBEDDING_MODEL", "text-embedding-3-small").strip()
EMBEDDING_DIM = int(os.environ.get("EMBEDDING_DIM", "1536"))

# E-utilities: opcional, mas recomendado p/ rate limit maior
NCBI_API_KEY = os.environ.get("NCBI_API_KEY", "").strip()
NCBI_EMAIL = os.environ.get("NCBI_EMAIL", "").strip()


def require_db():
    # RuntimeError (não SystemExit): chamado em runtime; SystemExit mataria o processo.
    if not DATABASE_URL:
        raise RuntimeError("Config faltando: defina DATABASE_URL no .env (Supabase > Database).")
    return DATABASE_URL


def require_openai():
    if not OPENAI_API_KEY:
        raise RuntimeError("Config faltando: defina OPENAI_API_KEY no .env.")
    return OPENAI_API_KEY
