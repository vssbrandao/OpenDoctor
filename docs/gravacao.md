# Gravação e transcrição da consulta

Como funciona a gravação da consulta, do microfone até a evolução revisada: onde está cada parte, os formatos
trocados entre página, servidor e banco, como testar e avaliar, e as decisões tomadas. Privacidade e LGPD estão em
[`ripd-gravacao.md`](ripd-gravacao.md) e na Política (`web/privacy.html`); as regras de segurança, no `CLAUDE.md`.

## O caminho

1. **Microfone → trechos.** Na página, `getUserMedia` alimenta o `AudioWorklet` (`web/rec-worklet.js`), que reduz
   o áudio para 16 kHz mono e manda blocos de 100 ms com o volume. A página junta os blocos em trechos de 15 a 30 s,
   cortados no silêncio e sempre entre blocos inteiros, sem perder amostra.
2. **Trecho → aparelho → servidor.** Cada trecho vira WAV e vai para o IndexedDB **antes** de subir. Se o armazenamento
   falhar, fica na memória (`RR.mem`). Uma fila sobe um trecho por vez para `POST /prontuario/transcribe` e só apaga o
   trecho quando o servidor devolve o texto. O trecho em andamento também é guardado a cada 2 s.
3. **Servidor → transcrição.** O servidor confere login, paciente, a hora do início (`X-Consent`) e o formato, e manda o áudio à OpenAI
   (`app/stt.py`) com o fim do trecho anterior como contexto. Guarda o texto (`recording_segments`); o WAV é
   descartado.
   **Quem fala (desde 13/11/2026).** Antes de guardar, `app/falante.py` divide o texto em frases, mascara cada uma
   (`scribe.mask`) e pede a um modelo barato (`OPENAI_FALANTE_MODEL`, padrão `gpt-5.4-mini`) só onde cada fala termina e
   quem fala (médico, paciente ou acompanhante), com o fim do trecho anterior já rotulado como contexto. O servidor
   confere a resposta e corta o texto original nas mesmas frases (`falas`, migração 0023). Teto de 8 s; qualquer erro
   deixa o trecho sem rótulo, como antes. O médico troca o rótulo à mão (`POST /prontuario/recordings/fala`, fica
   `manual` e no registro de acessos). A evolução ainda lê o texto sem rótulo. Contrato:
   [`falante-contrato.md`](falante-contrato.md); avaliação: `python -m scripts.falante_eval` (gasta crédito; `--dry-run`).
   **Áudio original (desde 13/11/2026).** Ao mesmo tempo, um `MediaRecorder` grava o som da consulta (opus 24 kbps),
   uma parte por sessão do microfone, em pedaços de 5 s que passam pelo IndexedDB e sobem por uma fila própria para
   `POST /prontuario/recordings/audio`. O servidor guarda em `recording_audio` por 1 ano, para o player do prontuário.
   O áudio não segura a geração da evolução. Cada parte tem teto de 32 MB (a página troca de parte sozinha a cada
   30 min), o limite de pedidos é por conta (não por IP, por causa das clínicas atrás de NAT), e as audições ficam no
   registro de acessos, agrupadas em 10 minutos. Contrato completo: [`audio-contrato.md`](audio-contrato.md).
4. **Finalizar → evolução.** O "Finalizar" do cartão encerra a gravação. `POST /prontuario/scribe` junta os trechos
   da consulta, mascara o texto (`scribe.mask`) e pede a evolução ao modelo (`app/scribe.py`). Confere a resposta sem
   IA (números, remédios, doses, alergias, sinais vitais, CID) e responde em linhas JSON, com progresso e depois o
   resultado.
   Os remédios extraídos (menos os suspensos) entram no rascunho da receita desta consulta como "Da gravação", sem
   repetir (detalhes em `docs/prescricao.md`); a última linha diz quantos (`receita`).
5. **Revisão.** A página preenche os campos vazios da evolução em SOAP, sem apagar o que o médico escreveu, e lista os
   pontos para conferir. Com a evolução pronta, o "Assinar" do cartão a assina (finaliza). Com pontos abertos,
   pede confirmação. A evolução guarda o rastreio (`data.scribe`) e, ao finalizar, os números da revisão
   (`data.timing.scribe`).

## Onde está cada parte

| Parte | Arquivo | O que tem |
|---|---|---|
| Captura | `web/rec-worklet.js` | 16 kHz, blocos de 100 ms, volume (RMS) |
| Tela e fila | `web/opendoctor-agenda.html`, seção "gravação da consulta" | cartão da aba Consulta (funções `cs*`), demonstração (paciente de exemplo) e gravação real |
| Rotas | `app/server.py` | `transcribe`, `recordings/audio` (enviar e tocar), `recordings/state`, `recordings/fala`, `scribe`, `DELETE recordings/{id}`, `_scribe_rastreio`, ligação ao salvar a evolução |
| Banco | `app/db.py` (`rec_*`, `_ligar`, `RETENTION`), `supabase/migrations/0013_scribe.sql`, `0022_gravacao_audio.sql`, `0023_falantes.sql` | `recordings`, `recording_segments` (com `falas`), `recording_audio` (1 ano) |
| Transcrição | `app/stt.py` | chamada, limpeza de frases-fantasma, confiança por palavra (`DUVIDA`) |
| Quem fala | `app/falante.py`, `app/data/falante_prompt.txt` | frases, máscara, validação estrita, corte do texto original |
| Evolução | `app/scribe.py` | máscara, leitor de números, remédios e alergias, prompt, conferências (`_Conferencia`) |
| Tabelas clínicas | `app/data/` | `remedios.txt`, `doses.tsv`, `composicao.tsv`, `alergias.tsv`, `siglas.txt`, `termos_exame.txt`, `escriba_prompt.txt` |
| Avaliação | `app/scribe_eval.py`, `evals/scribe/` | 31 consultas fictícias, gabaritos, relatórios; histórico em [`eval-gravacao.md`](eval-gravacao.md) |
| Testes | `tests/test_scribe*.py`, `tests/fake_gravacao.py`, `tests/test_db_integration.py`, `tests/e2e/gravacao.mjs` | ver "Testes" |
| Preview local | `scripts/preview_gravacao.py` | rotas de verdade, banco em memória, transcritor e modelo simulados |

As tabelas de `app/data/` ficam fora do código para o médico revisor conferir sem ler Python. Mudou o texto do prompt
(`escriba_prompt.txt`): suba `scribe.PROMPT_VERSION`. Um teste falha até a versão nova ser registrada.

## A tela

**Desde 17/11/2026 (pedido do usuário):** a gravação voltou ao **centro do prontuário**. O botão flutuante "Iniciar
consulta" (`#prIniciar`, o microfone branco, a 24 da base, só na aba Prontuário) começa a gravar e troca o controle de
cima ("Prontuário | Prescrição") por **"Transcrição | SOAP"** (`#prTabs` [data-tab=tx|soap]; `csModo()` liga a classe
`#prMain.consulta`). O cartão da antiga aba Consulta (`.pr-panel[data-panel=atual]`) é movido para dentro do `#prMain`, sem a
moldura cinza e sem o seletor interno. No pé, a barra preta (64 de altura, a 24 do pé, largura do controle de cima) com:
o **X** branco à esquerda (`.cs-x`, "Cancelar a transcrição": confirma, apaga a gravação no aparelho e no servidor —
`DELETE /prontuario/recordings/{id}` depois que a fila de envio parar; os trechos da fila e a recuperação ignoram
`RR.agone` — e volta ao Prontuário), as ondas, o tempo, o pausar redondo de 48 e a seta azul de 60 × 48 (`.cs-env`) que
finaliza e gera a evolução (saiu a pílula "Finalizar"). Os três têm a dica escura (`.nav-tip`). Pronta, o "Assinar" é a
pílula preta de 64 a 24 do pé; assinar volta ao Prontuário, na aba Consultas, com a consulta aberta. O aviso "Evolução
preenchida…" e o "Salvo às…" saíram (as falhas continuam). O E2E `tests/e2e/gravacao.mjs` (27 cenários) está no desenho de
agora: começa pelo `#prIniciar` e finaliza pela seta (`.cs-env`). Um clique no "Iniciar consulta" antes de o cartão estar
pronto (prontuário carregando, troca de paciente) fica guardado (`csQuer`) e grava quando o botão da consulta aberta aparecer;
cada botão do cartão sabe de qual consulta é (`_ctx`), para nunca gravar na consulta anterior.

A gravação fica na **lateral "Transcrição"** do prontuário (`#prTx`, teste de 14/11/2026, Figma Concept 1349:13256): a
coluna da direita, de 520, com o título e o expandir (que põe a transcrição na largura toda). O controle do meio ficou
só com Prontuário e Prescrição; tudo da antiga aba Consulta foi para a lateral, que está sempre à vista com o prontuário
aberto. O assistente não aparece no prontuário (ficou no New chat). Ali, a antiga aba Consulta é um cartão (`#csCard`,
Figma "Consulta", nó 1089:32631) com as abas **Transcrição** e **SOAP** e um pé (`#prRec`), sem o fundo cinza; o
"Iniciar consulta" é a pílula laranja do Figma (#F50, 235 × 64, microfone). O que o design não mostra fica abaixo do
cartão: avisos, etapas, pontos para conferir e a confirmação ao finalizar.

- **Abas.** A consulta abre em Transcrição quando dá para gravar (paciente de exemplo ou conta liberada). Nas contas
  sem a gravação, ou com a evolução finalizada, abre em SOAP. Quando a evolução gerada fica pronta, a aba SOAP ganha
  um ponto laranja até ser aberta.
- **Antes de gravar:**
  - o pé tem "Iniciar consulta", que grava direto: não há marca de autorização na tela (saiu em 20/10/2026, pedido do
    usuário). A hora em que a gravação começa vai em `consentAt` / `X-Consent`, como antes;
  - sem seletor de microfone na tela: grava o padrão do computador (ou o último usado); trocar de microfone aparece nos
    avisos de microfone desconectado ou sem som;
  - nas contas sem a gravação, fora da paciente de exemplo, o botão fica desativado, com um aviso.
- **Gravando:**
  - o pé mostra "Finalizar" acima da barra preta: ondas do volume, o tempo e o botão redondo que pausa e continua
    (também ⌘/Ctrl + Shift + Espaço);
  - as falas aparecem na aba Transcrição: na gravação real, a cada trecho; na demonstração, palavra por palavra;
  - pausada ou interrompida, o mesmo botão redondo continua a gravação;
  - "Finalizar" encerra e gera a evolução. A barra troca as ondas pelo andamento (enviando, gerando). Na gravação real,
    as etapas aparecem abaixo do cartão e, se a geração falhar, o pé mostra "Gerar de novo". Se nenhum trecho teve voz
    (microfone mudo ou errado), nada sobe para transcrever e o servidor responde "nada transcrito": o aviso diz "Não
    ouvimos nenhuma fala nesta gravação" e o pé mostra "Gravar de novo", que continua a mesma gravação;
  - com a lateral Transcrição sempre à vista no prontuário, o aviso fixo ("Gravando", "Voltar à consulta") não aparece
    mais ali (o código continua, para quando a gravação não estiver à vista).
- **Depois da consulta:**
  - o player aparece em cima do cartão: a trilha, o tempo e o botão que percorre a transcrição. O cursor anda e a fala
    do momento fica em destaque. Tocar numa fala ou na trilha leva o player até ali;
  - na gravação real, o player toca o áudio guardado (1 ano). Consulta sem áudio (gravada antes de 13/11/2026, com o
    áudio apagado ou com mais de 1 ano) é lida pela voz instalada no computador (`speechSynthesis`, só vozes locais;
    nenhum texto sai da máquina). A demonstração mostra também o botão de som;
  - os marcadores laranja são os destaques: um por parte do SOAP, no trecho de onde ela veio (na gravação real, o primeiro
    trecho desta gravação citado pela parte, de `result.fields_src`; na demonstração, a primeira fala de cada parte).
    Tocar num marcador abre o card: o nome da parte, o minuto, o texto que a IA escreveu para ela, "Ouvir" (o player
    vai até ali e toca) e as setas entre os destaques. Esc, tocar fora ou ir para a aba SOAP fecha o card;
  - o aviso da IA ("Evolução preenchida pela gravação: revise na aba SOAP", que fecha no X) e o "Assinar" flutuam no
    pé, por cima do texto, sem máscara;
  - a lista "Para conferir na evolução" saiu da tela (13/11/2026, pedido do usuário): as conferências (`scribe.check`)
    continuam no servidor e nos números da revisão, mas não aparecem; o Assinar só avisa dos trechos fora da evolução.
    O card "Consulta gravada" e o "Gravar mais um trecho" saíram (20/10/2026): depois de gerada a evolução, não se grava
    outro trecho na mesma consulta.
- **Evolução:**
  - só em SOAP. Um rascunho antigo em texto livre aparece no S;
  - salva sozinha ao parar de digitar. Não há Salvar, "Copiar da última" nem "Finalizar evolução" na tela;
  - abaixo do cartão fica só o status: falha ao salvar, limite de caracteres.
- **Assinar a evolução** (o botão "Assinar"; "Finalizar" é só o da gravação, que encerra e gera):
  - fora da gravação, o "Assinar" do pé só aparece com texto na evolução, gerada ou escrita à mão;
  - finaliza (assina) com a confirmação de sempre;
  - com pontos não conferidos ou trechos fora da evolução, avisa antes, abaixo do cartão, com "Voltar e conferir". Com o
    aviso na tela, tocar de novo no "Assinar" do cartão assina mesmo assim (não há um segundo botão).
- **Finalizada:**
  - a aba SOAP mostra a evolução assinada direto na tela, sem caixa cinza, com os adendos;
  - o pé some. "Adicionar adendo" flutua no canto direito e abre o campo na aba SOAP, abaixo da assinada;
  - a aba Transcrição mostra a transcrição ou o aviso "Esta consulta não foi gravada". A consulta gravada mantém o player.
- **Peças antigas escondidas.** O cabeçalho antigo (o relógio "Iniciar consulta", `#prVisit`, e Texto livre | SOAP) e os
  botões do pé (`#prSave`, `#prCopyLast`, `#prFinalize`, `#prAddBtn`) ficam num bloco `hidden`, porque o código ainda os
  usa. O "Assinar" do cartão clica em `#prFinalize`; "Adicionar adendo", em `#prAddBtn`.

## Na página

A seção da gravação tem três partes:
- os **componentes** do cartão (abas, pé, barra com as ondas, player);
- a **demonstração**, que roda sempre na paciente de exemplo e nas contas sem a gravação;
- a **gravação real**, que liga quando `/me` devolve `scribe: true`.

`recRender` decide qual delas aparece.

- **Estado.** O bloco de comentário no começo da gravação real descreve cada gravação (`RR.by[k]`, uma por consulta,
  `k = rrKey()`: a consulta da agenda com o paciente, `'e' + event_id + '|' + patient_id`, ou a avulsa, `ctx._rk`; trocar
  o paciente do evento abre outra gravação, e sem o paciente ainda não há gravação): as situações (`idle`, `live`, `paused`, `interrupted`, `ending`, `gen`, `fail`, `done`, `saved`,
  `nomic`), os estados de cada trecho e os campos.
- **Cortes** (`SEG`, os mesmos números de `scribe_eval.CORTE`; um teste confere):
  - o trecho tem de 15 a 30 s;
  - corta depois de 3 blocos de silêncio ou, aos 30 s, no bloco mais baixo dos últimos 20;
  - o piso de ruído é o 10º percentil dos últimos 30 s;
  - o limiar é piso × 2,5, entre 0,004 e 0,03;
  - trecho com menos de 2 blocos acima do limiar é silêncio e não sobe.
- **Fila** (`qKick`):
  - sobe um trecho por vez, do mais antigo;
  - sem rede, espera crescente;
  - erro do servidor (5xx, 429, 403): tenta de novo e, depois de 3 falhas, deixa o trecho para depois (até 10 min) e
    segue com os outros;
  - 401: espera entrar de novo;
  - 400, 404, 409, 413 e 415: o trecho fica marcado como recusado e aparece como "fora da evolução"; o 409 (consulta com
    evolução de outro paciente) também pausa a gravação e avisa;
  - o paciente vai na hora do envio (o do trecho ou o da gravação dele): trecho sem paciente espera;
  - áudio que não subiu em 48 h sai do aparelho ao abrir a página e a cada hora, mesmo com a gravação desligada na conta.
- **Recuperação** (`rrLoad`): ao abrir a consulta, junta o que o servidor já transcreveu e o que ficou no aparelho.
  - Consulta da agenda: acha a gravação pelo `event_id`.
  - Consulta com evolução: pelo `note_id`.
  - Consulta avulsa ainda sem evolução: pelas gravações "órfãs" do paciente nas últimas 12 h.
    Desde 28/12, abrir o paciente (lista ou busca) mostra sempre o prontuário: a gravação achada assim (`r.guardada`) não
    toma a tela; fica na linha "Consulta gravada · Sem evolução" das Consultas, que a abre.
  - A última geração volta inteira: evolução, pontos e conferidos.
- **Preencher e gerar de novo** (`rrApply`):
  - o texto da gravação entra nos campos vazios ou abaixo do que já existe;
  - ao gerar de novo, troca campo por campo o texto gerado antes, se continua igual;
  - campo que o médico editou fica como está;
  - não há "Desfazer" na tela: o médico revisa e corrige no SOAP; o aviso da IA só fecha no X (e volta se gerar de novo).
- **Microfone:** se o escolhido saiu (fone Bluetooth, USB), usa o padrão do computador. A tela fica acordada enquanto
  grava, inclusive ao voltar para a aba.

## Formatos

**`POST /prontuario/transcribe`**: o corpo é o WAV (16 kHz, mono, 16 bits, até 5 MB e 60 s). Os cabeçalhos são
`X-Patient-Id`, `X-Rec-Id` (UUID criado na página), `X-Seq`, `X-At` (início do trecho, em s), `X-Event-Id`, `X-Note-Id`
e `X-Consent` (ISO: quando a gravação começou; desde 20/10/2026 não há marca de autorização na tela). O nome do paciente
nunca vai.
- Consulta da agenda cuja evolução é de outro paciente (o paciente do evento foi trocado; a regra do
  `db.NoteOtherPatient`, em `db.event_note_other_patient`): 409 com `other_patient`, sem transcrever. O
  `/prontuario/scribe` recusa igual.
- Mesmo `rec_id` + `seq` já transcrito: devolve o texto guardado sem cobrar.
- Mesmo trecho chegando ao mesmo tempo: o segundo espera o primeiro (`_EM_ANDAMENTO`).
- Teto: 6 h de gravação por médico em 24 h.
- **Sem paciente (tela Nova consulta, 19/11/2026; migração 0024):** `X-Patient-Id` ausente ou vazio. Aí `X-Event-Id` e
  `X-Note-Id` precisam vir vazios (senão 400) e a gravação nasce com `patient_id` nulo e `sem_paciente = true`.
  Gravação que já existe só recebe trecho sem o paciente se for deste médico e tiver começado sem paciente (ainda sem
  ou já ligada: o trecho cortado antes de ligar chega sem o cabeçalho). Com `X-Patient-Id`, só depois de ligado e só o
  paciente ligado naquele momento; a gravação de um paciente nunca recebe trecho de outro (a página manda os trechos
  dessas gravações sempre sem o cabeçalho, então uma troca de paciente não deixa trecho para trás). Palavras-chave do transcritor:
  `scribe.keywords(None)`; contexto: `scribe.mask_docs`, como sempre.
- **Gravação que começou sem paciente nunca tem rótulo de quem fala**, nem depois de ligar: sem o nome o texto não pode
  ser mascarado antes do rotulador (CLAUDE.md, regra 3). `falas` fica `[]`. O registro de acesso leva o paciente ligado
  ou nenhum.
- Sem a 0024 aplicada (`db.tem_sem_paciente`): só os caminhos sem paciente respondem 503; o resto segue igual.

**Rotas da gravação sem paciente** (todas com login, sob `/prontuario/recordings/`, só ids):
- `POST /prontuario/recordings/state` `{sem_paciente: true, rec_ids}`: as gravações deste médico que começaram sem
  paciente e ainda estão sem, no formato de sempre (trechos, segundos, partes do áudio, `scribe`).
- `POST /prontuario/recordings/pendentes` `{}`: `{recordings: [{rec_id, created_at, updated_at, seconds}]}`, as deste
  médico com `patient_id` nulo, da mais nova para a mais antiga, até 100. Sem texto e sem nome.
- `POST /prontuario/recordings/patient` `{rec_ids, patient_id}`: liga um paciente do médico (400 "paciente obrigatório"
  se não é dele) às gravações que começaram sem paciente (`db.rec_set_patient`, uma transação), ou **troca** o paciente delas
  enquanto a consulta não foi assinada (20/11/2026). Refazer com o mesmo vale. Gravação de outro médico, inexistente ou
  feita com paciente → 409 e nada muda; evolução da consulta assinada ou receita dela emitida/cancelada → 409
  `{assinada: true}` e nada muda. Na troca, no mesmo passo: saem a evolução da consulta (a ligada pela gravação:
  `note_id` ou `data.scribe.rec_ids`) e a receita em rascunho dela, escritas para o paciente anterior; do rascunho que
  ele já tinha e que a gravação alimentou (`scribe.receita_id`) saem só os remédios "Da gravação"; a gravação volta a
  `gravando`, sem `scribe` nem `note_id` (o SOAP é gerado de novo com o paciente novo). Trechos e áudio não levam
  paciente e seguem a gravação. A troca segura a vez da receita do paciente anterior (`_rx_lock`/`_trava_rx`): uma
  geração dele que termina no meio ou guarda antes (e a troca apaga) ou não guarda nada (o `/prontuario/scribe` vê a
  gravação já sem ele e responde `{error, trocado: true}`). Salvar a evolução com uma gravação que já é de outro
  paciente (`db.rec_de_outro`) dá 409 `{trocado: true}`: um envio atrasado não recria a evolução no anterior. Devolve
  `{ok, n}` (com `trocou: true` na troca); registra `recording_patient` no novo e `recording_patient_change` no
  anterior; teto próprio por conta. Na tela: o botão Paciente abre a lista com o atual marcado (✓); escolher outro pede
  confirmação se já há texto ou SOAP, espera o salvar em andamento e não deixa nada salvar no anterior durante a troca;
  não troca enquanto a evolução é gerada nem enquanto assina; assinada, o botão trava.
- `DELETE /prontuario/recordings/{id}` apaga também a gravação ainda sem paciente (`db.rec_delete` devolve
  `{patient_id}` ou None).
- `/prontuario/scribe` e `/prontuario/recordings/fala` continuam exigindo o paciente: a evolução só é gerada depois de
  ligar (pelos `rec_ids`, como sempre).

**`data.scribe`** (na evolução) e **`recordings.scribe`** (na gravação) usam o mesmo rastreio, definido em
`server._scribe_rastreio`:
- campos: `rec_ids`, `prompt`, `model`, `consent_at`, `generated_at`, `pontos {alto, medio, info}`, `segundos`,
  `gen_s`, `conferidos` e `conf_idx`;
- a página só acrescenta `conferidos` e `conf_idx`;
- `recordings.scribe.saida` guarda a última evolução gerada (`result`), os pontos (`flags`) e a numeração dos trechos
  (`segs`), para a revisão continuar depois de recarregar a página ou noutro dia.

**`data.timing.scribe`** (ao finalizar), só números: `rec_s`, `gen_s`, `review_s`, `fim_s`, `mantido_pct`,
`alto/medio/info`, `conferidos` e `pendentes`.

**Ligação gravação ↔ evolução** (`db._ligar`, a única regra):
- só vale evolução do mesmo médico e do mesmo paciente (gravação ainda sem paciente nunca tem evolução);
- a gravação ainda sem evolução ganha a que chegar: pelo cabeçalho do trecho, ao salvar a evolução (`rec_ids`) ou ao
  gerar;
- a evolução salva com `data.scribe` passa a ser a das gravações que a geraram.

## Testes

- `python -m pytest tests/ -q`:
  - `test_scribe.py`: máscara, números, remédios, alergia, conferências, e se rótulos e versão do prompt estão em dia;
  - `test_scribe_routes.py`: as rotas, com `tests/fake_gravacao.py`;
  - `test_scribe_eval.py`: gabaritos coerentes, pontuação e cortes iguais aos da página;
  - `test_db_integration.py`: no banco de testes.
- **Ponta a ponta** (Chrome sem tela, microfone sintético), contra o preview:
  ```bash
  .venv/bin/uvicorn scripts.preview_gravacao:app --port 8770
  ```
  ```bash
  node tests/e2e/gravacao.mjs
  ```
  Use `PREVIEW=` se a porta for outra e `SO=3,5` para rodar só alguns cenários. São 21 cenários e cerca de 16 minutos,
  porque grava em tempo real. É obrigatório quando a gravação muda.
- **Preview local** (`/_preview/pr?pid=9003&ev=evA`):
  - pacientes fictícios (9001 Maria Silva, de exemplo; 9003; 9004);
  - botões "Internet" e "IA" para simular falhas;
  - `/_preview/sim`, `/_preview/estado`, `/_preview/reset` para os testes.
  - A limpeza descarta os envios que começaram antes dela.

## Avaliação

```bash
python -m app.scribe_eval --estimar
```
```bash
python -m app.scribe_eval --duvida 0.8 --teto-usd 0.70
```
```bash
python -m app.scribe_eval --calibrar-duvida --teto-usd 0.20
```
```bash
python -m app.scribe_eval --comparar
```

- **O que cada comando faz:**
  - `--estimar`: grátis, só estima o custo;
  - `--duvida 0.8`: GASTA, com teto, e reaproveita a calibragem;
  - `--calibrar-duvida`: mede o limite de dúvida (só a transcrição);
  - `--comparar`: monta a tabela das rodadas do dia.
- **Como mede:** a avaliação usa os mesmos cortes, contexto e palavras-chave da produção.
- **Cache e gasto:** o cache (`evals/scribe/cache/`, fora do git) evita pagar duas vezes. Repontuar do cache não gasta
  e soma ao gasto que o relatório já tinha.
- **Pedir antes:** toda rodada paga precisa do ok do usuário, com o valor.

## Decisões

| Data | Decisão | Por quê |
|---|---|---|
| 15/10/2026 | Transcritor `gpt-transcribe`, evolução `gpt-5.4` | melhor par na avaliação (comparação em `evals/scribe/relatorios/`) |
| 15/10/2026 | Áudio não é guardado; a transcrição fica com o prontuário | privacidade; o prontuário precisa do texto (substituída em 13/11/2026) |
| 15/10/2026 | Palavras-chave de exame físico desligadas (`SCRIBE_KW_EXAME`) | acertam termos, mas a dúvida cai de 20% para 6% dos erros |
| 15/10/2026 | Limite de dúvida 0,8 (era 0,6) | marca 40% dos erros do transcritor, contra 14%, com a mesma precisão; custa ~1 ponto a mais por consulta. Confirmar com consultas encenadas |
| 15/10/2026 | Prompt `2026-10-15.7` | passou nos critérios de segurança nos dois limites de dúvida |
| 15/10/2026 | O contexto da transcrição vai sem CPF, telefone e e-mail; o nome falado fica | o áudio já contém o nome; mascarar o nome pode fazer o transcritor escrever "[PACIENTE]" |
| 15/10/2026 | A paciente de exemplo fica sempre com a demonstração | conta liberada continua mostrando o fluxo sem gravar ninguém |
| 19/10/2026 | Aba Consulta no design do Figma "Consulta" (nó 1089:32631): Transcrição \| SOAP, o pé com Iniciar consulta ou a barra, o player depois | pedido do usuário, que desenha a tela no Figma |
| 19/10/2026 | Evolução só em SOAP; sem Salvar, "Copiar da última", "Finalizar evolução" e o relógio "Iniciar consulta" | a evolução salva sozinha; um "Finalizar" só: gravando, encerra e gera; pronta, assina |
| 19/10/2026 | "Adicionar adendo" e o aviso da IA flutuam por cima do texto, sem máscara; a finalizada aparece só na aba SOAP | como no Figma (1090:32797) |
| 19/10/2026 | Na gravação real, o player percorre a transcrição sem som | o áudio não é guardado (substituída em 13/11/2026) |
| 20/10/2026 | O aviso "Evolução preenchida pela gravação" perde o Desfazer e ganha um X para fechar | pedido do usuário |
| 20/10/2026 | Destaques do player com card (parte do SOAP, minuto, texto, Ouvir, setas), também na gravação real | referência do usuário (o card do player da divulgação); sem "Saiba mais" |
| 20/10/2026 | Sai a marca "O paciente autorizou a gravação": "Iniciar consulta" grava direto | pedido do usuário; o RIPD registra a mudança e fica pendente de revisão jurídica |
| 20/10/2026 | Sai o card "Consulta gravada" (com "Gravar mais um trecho") | pedido do usuário, sabendo que não dá mais para gravar outro trecho depois de gerar |
| 20/10/2026 | Sai o "Finalizar mesmo assim" do aviso de pontos: o 2º toque no botão do cartão assina | pedido do usuário (um botão só na tela) |
| 22/10/2026 | Gravação sem fala: aviso próprio e "Gravar de novo", em vez do erro genérico que dizia "a transcrição está guardada" | o usuário testou com o microfone sem som e recebeu o erro genérico |
| 20/10/2026 | O botão que assina a evolução passa de "Finalizar" para "Assinar" (também a confirmação e os avisos) | pedido do usuário: "Finalizar" fica só o da gravação, que encerra e gera; assinar sozinho ao finalizar trancaria o texto da IA antes da revisão |
| 13/11/2026 | O áudio original de cada consulta fica guardado por 1 ano (`recording_audio`), e o player toca o som real; consultas sem áudio são lidas pela voz do computador | decisão do usuário. A leitura pela voz da OpenAI, testada no mesmo dia, foi descartada. O RIPD e a Política foram revistos; o prazo fica pendente de revisão jurídica |
| 19/11/2026 | Tela "Nova consulta": grava antes de escolher o paciente; a gravação fica no servidor sem paciente (`patient_id` nulo, `sem_paciente`) até o médico ligar um, durante ou depois de gravar; lista das gravações ainda sem paciente por data e hora; nenhum rótulo Médico/Paciente nessas gravações, nem depois de ligar; o SOAP (`/prontuario/scribe`) continua exigindo o paciente; migração 0024 aplicada só no banco de testes | decisões do usuário. Sem o nome o texto não pode ser mascarado antes do rotulador (regra 3); ligar era só de nenhum paciente para um (a troca veio em 20/11). RIPD e Política pendentes antes de publicar |
| 20/11/2026 | Nova consulta: o paciente troca até assinar; a evolução e a receita em rascunho escritas para o anterior saem e o SOAP é gerado de novo com o novo; assinada (ou com a receita emitida), não troca mais; o botão mostra só o primeiro nome | pedido do usuário. O que foi gerado com o cadastro e a última evolução de um paciente não pode ficar no prontuário do outro |
| 17/12/2026 | A consulta (Nova consulta e a aberta pelo prontuário) tem três abas: Transcrição \| SOAP \| Anotações. Na Nova consulta, o controle é o mesmo do antigo Chat \| Consulta da home (`#csNav`, fixo a 12 do topo, 42 de altura, 48 de cada lado do texto); no prontuário, a 3ª aba entra no `#prTabs`. As Anotações (`#csNotasIn`, até 10 mil caracteres) são texto livre do médico, salvo com a evolução em `data.notas` (`_note_data`, 413 acima do limite), fora do texto da evolução, da impressão e de qualquer modelo; escritas antes de escolher o paciente, ficam só na tela e vão para a consulta dele ao escolher; assinada, aparecem só para leitura na lista Consultas. A transcrição, o SOAP e as Anotações usam a tipografia da resposta do chat (fonte do sistema, 16/26, #0D0D0D; rótulos 600) | pedido do usuário |
| 18/12/2026 | Na Nova consulta, no canto de cima à esquerda (só depois de começar a gravar, junto com o Transcrição \| SOAP \| Anotações), a pílula da receita: o X (`#csFecha`) fecha a consulta como sair pelo menu (`closePr`: a gravação **pausa** e continua quando o médico volta; continuar gravando fora da tela foi descartado) e o botão de paciente (`#csPac`: o ícone e "Paciente"; escolhido, o primeiro nome), que abre a busca do paciente embaixo dele (o `#pnPop` muda para a pílula). O botão Paciente sai do painel da gravação. À direita, outra pílula: Presencial (`#csModo`: o ícone e a modalidade; a lista `#pnModoM` muda para ela e o botão do painel sai) e Baixar (`#csBaixar`: as falas até agora com o tempo, em PDF pelo navegador, no arquivo "Transcrição dd-mm-aaaa", sem o paciente; nada vai ao servidor; sempre ativo: sem fala ainda, a folha diz isso). Com a consulta pronta, o player desce para o pé, embaixo do Assinar (assinada: o Adicionar adendo), que fica logo acima dele; o card de um destaque abre acima do player. Janela estreita: a barra de cima vai em degraus (`csTopoCabe`) até nada encostar | pedido do usuário |
| 17/12/2026 | Clicar no texto de uma fala da transcrição (na consulta, depois de encerrar a gravação, com paciente e antes de assinar) edita; Enter ou sair do texto salva, Esc desfaz. `POST /prontuario/recordings/texto` (`db.rec_set_texto`) **substitui** o texto da fala e o do trecho (as falas juntas), que é o que vai ao SOAP; o original da transcrição não fica guardado; depois de assinar, 404. Fica no histórico de acessos (`recording_edit`); o texto nunca vai ao log | decisão do usuário ("Substituir o texto") |
| 17/12/2026 | O prontuário fica só prontuário (pedido do usuário): sai o controle Prontuário \| Prescrição do topo (a receita de um paciente se faz pela página Prescrições do menu; da tela da receita, a volta é pelo menu), sai o assistente da coluna direita e sai o Transcrever. No pé do prontuário fica o campo do assistente (a pergunta vai com o id do paciente aberto, como antes) e a conversa aparece embaixo do prontuário, fora do impresso. Gravar é pela Nova consulta (o Consulta do topo da home). O botão `#prIniciar` continua na página, escondido, e os testes do prontuário gravam por ele |
| 13/11/2026 | Desenho do áudio: uma parte por sessão do microfone, pedaços de 5 s (`part`, `n`, `at_s`, `upto_s`); tipo fixado pelos bytes do 1º pedaço (webm, ogg, mp4); a rota do áudio nunca cria a gravação (409 até ela existir); sai com "Apagar transcrição" (cascata), com a exclusão da conta e pela limpeza de 1 ano; o player busca a parte por `fetch` e toca por `blob:` (`media-src 'self' blob:`) | pedaços pequenos tocam sozinhos e sem buracos (os silêncios também têm som); um áudio atrasado não recria a gravação apagada; o tipo do navegador não decide o que o servidor devolve |

## Pendências

- **Antes de pacientes reais fora da conta do fundador:** DPA da OpenAI, pedido de ZDR e cláusulas-padrão da ANPD.
  Também a revisão jurídica do RIPD, da Política e dos Termos, inclusive do prazo de 1 ano do áudio frente ao do
  prontuário e do acesso do paciente ao som (hoje só ouvindo com o médico).
- **Validação:** médico revisor para os gabaritos e as regras do prompt, e pelo menos 8 consultas encenadas por pessoas
  (elas também confirmam o limite de dúvida).
- **Lista da CMED:** `scripts/cmed_import.py` está pronto. Baixar a planilha depende de ok.
- **Pontos repetidos:** juntar os pontos que falam do mesmo problema (um nome ouvido com dúvida pode virar até 4).
- **Baixa prioridade, ainda abertos:**
  - microfone Bluetooth antigo a 8 kHz (o worklet não aumenta a taxa);
  - limite de envios por IP numa clínica com vários médicos;
  - o aviso dos 80 minutos depois de recuperar uma gravação;
  - escolher o microfone com a gravação pausada não mostra resposta.
