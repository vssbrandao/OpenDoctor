# Prescrições: receitas, possíveis prescrições e receitas anteriores

A aba Prescrição do prontuário (seletor de cima) tem três partes (fases 1, 2 e 3 do plano; o que falta está em "Pendências"):

1. **Prescrições:** a receita da consulta aberta, que fica no rascunho até ser emitida.
2. **Possíveis prescrições:** até 2 remédios que o paciente ainda não usou e talvez façam sentido, sugeridos pela IA.
   O "+" leva o item à receita; nada entra sem
   esse clique.
3. **Histórico:** as emitidas, as canceladas e os rascunhos de outras consultas, numa tabela com o mesmo visual da
   de Consultas.

## Receitas (tabela própria, migração `0014_receitas.sql`)
- **Ciclo:** `rascunho` → `emitida` (não muda mais) → `cancelada`, com o motivo e a hora.
- **Tipos:** `simples`, `especial` (controle especial) e `antimicrobiano`.
- **Item:** remédio, dose, posologia, quantidade, via, uso contínuo, origem (`ia`, `uso`, `manual`, `anterior`,
  `gravacao`), fonte e versão do prompt e do modelo, quando vem da IA, e `controlada: true` quando o médico o pôs na
  aba Controlada (só gravado quando verdadeiro; no `itens` jsonb, sem coluna nova). O servidor limpa cada item com
  `prescricao.item_limpo`.
- **Consulta:** o rascunho é desta consulta (`event_id` da agenda ou `note_id` da evolução). Sem consulta, ou numa
  avulsa ainda não salva, fica sem os dois, e é a renovação sem consulta. Na avulsa, a receita feita antes da evolução
  (rascunho ou já emitida) passa a ser dela quando ela é salva (`receita_ids` no salvar), e o rascunho sem consulta
  emitido com a evolução já salva sai nela (`note_id` no emitir).
- **Paciente:** excluir o paciente apaga os rascunhos. Receita emitida ou cancelada é prontuário: segura a exclusão
  (`has_notes`), como as evoluções.

### Base de medicamentos (`app/medicamentos.py`, `GET /prontuario/remedios/busca?q=`)
- **Fonte:** a Lista de Preços de Medicamentos da CMED/Anvisa (pública, sai todo mês, em gov.br/anvisa → CMED →
  Preços).
- **Script:** `scripts/cmed_medicamentos.py` gera `app/data/medicamentos.tsv.gz` (cerca de 270 KB; 20 mil
  apresentações) com:
  - substância, marca, laboratório, tipo (genérico, similar, novo…), tarja e se foi comercializado no último ano;
  - dose, forma e quantidade da embalagem, lidas da apresentação;
  - a apresentação original.
  
  Fica de fora o que tem restrição hospitalar, e os preços não entram.
- **Atualizar** (todo mês, ou quando quiser): baixar a planilha PMC e rodar
  `.venv/bin/python -m scripts.cmed_medicamentos lista_PMC__AAAAMMDD.xlsx`. O script precisa do `openpyxl` (só no
  desenvolvimento).
- **Busca:**
  - todas as palavras do nome precisam bater; vêm até 12 resultados;
  - vem primeiro o que começa com o termo, a substância antes das marcas dela e as comercializadas antes;
  - a substância junta todas as apresentações dela, de qualquer laboratório;
  - palavra com número filtra a dose ("losartana 50" só traz 50 mg), e o produto sem apresentação que bata sai;
  - a dose é escrita de um jeito só (`dose_limpa`: "(100,0 + 25,0) mg" vira "100 mg + 25 mg"), para não repetir a mesma
    apresentação.
- **Alergia:** com `&patient_id=`, cada resultado traz as alergias do cadastro que batem (`scribe.allergy_hits`, a
  mesma regra da conferência).

### Rotas (privadas, sempre do médico)
- `GET /prontuario/receitas?patient_id=` e `POST /prontuario/receitas` (cria o rascunho).
- `PATCH` e `DELETE /prontuario/receitas/{id}`: só no rascunho. POST, PATCH e emitir aceitam `orientacoes` (texto livre,
  limpo, até 1000 caracteres; sem o campo, ficam como estão).
- PATCH e emitir exigem o `patient_id` da receita (409 se for outro): a página manda o paciente da hora em que mexeu.
- Nada do que sai no papel é cortado (`prescricao.erro_itens`): mais de 20 remédios, posologia acima de 500 caracteres
  ou quantidade acima de 60 dão 400 com o motivo, que a tela mostra. Nome, dose e forma vêm da base CMED e não se
  editam: o teto deles (2000, 200 e 300) fica bem acima do maior da base e só barra abuso, nunca um remédio de verdade.
- `POST /prontuario/receitas/conferir`: avisos de cada item; nada é gravado.
- `POST /prontuario/receitas/busca` com `{"q": termo}`: a busca global da aba Receitas (`db.search_receitas`).
  - O termo pode ser o nome do paciente: vai só no corpo, nunca na URL nem no log.
  - Acha a receita com o termo no nome do paciente ou no nome de um remédio. A comparação é em Python, com
    `patient_key` (sem acento nem maiúscula): `%` e `_` são letras como as outras, e a de exemplo é achada pelo nome
    ("maria"), nunca pela chave (" exemplo").
  - O SQL lê as 2000 mais recentes do médico (`RX_BUSCA_LIDAS`, junto com os pacientes dele) e o filtro corta em 30.
    Sem termo, vêm as 20 mais recentes.
  - O rascunho sem remédio fica de fora; emitidas e canceladas entram. Ordem: da mais nova para a mais velha
    (`coalesce(emitida_em, created_at)`).
  - Cada uma traz `id`, `patient_id`, `patient`, `tipo`, `status`, `data` (a emissão, ou a criação do rascunho) e
    `remedios`: nome e dose, como "Losartana 50 mg".
- `POST /prontuario/receitas/{id}/emitir`:
  - confere de novo;
  - exige nome, CRM e UF do médico;
  - recusa o que pede Notificação de Receita (talão);
  - separa controle especial e antimicrobiano em receitas próprias, emitidas juntas;
  - `resto` (Simples | Controlada, 18/12): os itens da outra aba, que não saem agora. Ficam num rascunho novo da mesma
    consulta, com as mesmas orientações, na mesma transação (`db.emit_receita`);
  - entra no registro de acessos.
- `POST /prontuario/receitas/{id}/cancelar`: só emitida, com motivo; entra no registro de acessos.
- `GET` e `PATCH /me/medico`: dados do médico e o papel da receita, A4 ou A5 (`web/opendoctor-configuracoes.html`).

### Conferência de cada item (`prescricao.conferir`, inclusive o que o médico digita)
- Alergia do cadastro, inclusive família e marca (`scribe.allergy_hits`).
- Dose fora da faixa usual (`app/data/doses.tsv`).
- Função renal pela TFG das evoluções (`app/data/ajuste_renal.tsv`).
- Remédio repetido e nome fora da lista conhecida.
- **Controle especial** (`app/data/controlados.tsv`, Portaria 344):
  - **C1, C5 e o adendo A2** (tramadol, codeína): receituário de controle especial em 2 vias, com comprador e
    fornecedor;
  - **A, B e C2:** só avisam; precisam do talão e não saem pelo app, nem marcados como Controlada.
  - **Escolha do médico (18/12):** o item com `controlada` é `especial` mesmo fora da lista (o `tipo` de `conferir`;
    `controle` diz se a Portaria o põe em controle especial). A marca só promove: o controlado reconhecido sem ela
    continua saindo na de controle especial. Um antimicrobiano posto na Controlada sai na de controle especial.
- **Antimicrobiano** (`app/data/antimicrobianos.tsv`, RDC 471/2021): 2 vias, válida por 10 dias.

### Tela: o componente Receita (`Receita(raiz, op)` em `web/opendoctor-agenda.html`)
É o centro da aba. Tem poucas funções: busca, posologia, quantidade, avisos, tirar com Desfazer, emitir e imprimir e
uso contínuo. Desde 15/11/2026 o visual segue a pasta da Sana (medida no navegador) e, para a barra de baixo, o Figma
Concept 1351:13419. Não há mais a folha nem título; de cima para baixo:
- **O assistente** fica à esquerda na receita do paciente, entre o menu e a receita (18/12, pedido do usuário; `order` no
  `.stage`); no resto do prontuário continua no pé.
- **A barra de cima** (18/12, Figma Concept 1472:6908; `.rx-topo` na barra do nome, que na receita fica sem o nome):
  16 do topo, 41 da esquerda e 16 da direita, botões de 42 (com o menu e o assistente abertos, 16 da esquerda e 24 de
  cada lado do texto). À esquerda, a pílula #F3F3F3 com o X (`#rxFecha`: fecha a receita como o voltar do prontuário)
  e o Expandir (esconde o assistente; de novo, ele volta) — o frasco dos exames saiu (18/12) —, e o **Simples | Controle**. À direita, Histórico (Resumo ›
  Prescrições), Imprimir e Baixar (a última emissão, de novo no papel como 2ª via; o Baixar é a mesma folha com o nome
  "Receita dd-mm-aaaa" para o Salvar como PDF do navegador; apagados sem receita emitida) e o **Prescrever** preto
  (#071216), que é o antigo Emitir receita (`#rxEmit`). Ícones: SF Symbols Medium por `scripts/sf_symbols.swift`.
  Coluna mais estreita: degraus
  `estreita` e `mini` (pílulas mais justas); nenhum ícone some (18/12): se ainda não cabe, o assistente ao lado cede o que
  falta (`--rx-falta`, até 300 de largura); se nem assim, o assistente sai da tela (`rx-aperto` no `.stage`, volta sozinho
  com espaço) e só numa janela de celular o `mini2` tira Histórico | Imprimir | Baixar (`rxTopoSync`). Do Histórico, "Voltar à receita" (`#rxVolta`)
  traz de volta. O rascunho da outra aba volta na resposta do emitir (`rascunho`) e a página o liga à evolução avulsa
  quando ela é salva, como as emitidas.
- **Simples | Controle** (18/12, decisão do usuário; no código, a aba `controlada`). Abre na Simples (e volta a ela ao
  trocar de paciente). O médico escolhe a aba:
  - a lista mostra só os itens da aba; o remédio novo (busca, Renovar, Adicionar da IA, "Prescrever novamente") entra
    na aba aberta; o que já está na outra aba leva até ela;
  - o que está na Controlada sai na receita de controle especial (2 vias, comprador e fornecedor), mesmo que o app não
    o reconheça;
  - o controlado que o app reconhece e ficou na Simples fica nela, com o aviso âmbar "passe para Controlada"; no papel
    sai na de controle especial de qualquer jeito;
  - o antimicrobiano fica na Simples na tela e sai na receita própria de 2 vias;
  - **Prescrever** emite só a aba aberta; a outra fica no rascunho (`resto` no emitir).
- **Alergias do cadastro**, como os botões da Sana (vermelho com o ícone de aviso quando há).
- **Receita | Sugestões** (pílulas de 36; a escolhida com fundo 5%), ao lado o estado do rascunho ("rascunho salvo") e,
  à direita, o **Emitir receita** preto. Embaixo, a linha de 5%.
- **Receita:** a lista é a receita. Cada remédio é uma linha de 68 (caixa do ícone 48, canto 12): em cima o nome e a
  dose (14) e a forma e a via (13 a 40%); embaixo "posologia · Quantidade:" editáveis (`contenteditable`) e o × ao
  passar o mouse. A cor do aviso (alergia, dose, tipo) vai para a caixa do ícone. As frases dos avisos ficam embaixo.
  O "Sai 1 receita…" e o campo das orientações saíram da tela (pedido do usuário); as orientações já gravadas num
  rascunho continuam saindo no papel.
- **Sugestões:** os remédios para Renovar e até 2 possíveis prescrições da IA, no mesmo desenho das linhas da receita,
  com a pílula "Renovar"/"Adicionar". A alergia pede um segundo clique. Renovar o último ou Adicionar volta à Receita.
- **A barra de adicionar**, presa no pé da coluna (24 das bordas e de baixo; 64, #F3F3F3, canto 100): o botão #D3E3FD
  com o + e "Adicionar medicamento". A lista das apresentações abre para cima. Escolher um remédio põe ele na lista.
- A aba abre sempre na Receita. As receitas anteriores ficam no fim da Análise, em "Histórico de medicações" (28/12: saiu do segmento).
- **A busca:**
  - lista direto as apresentações, até 8, a primeira marcada. A marca entra como "Marca (substância)";
  - ordem: o que o paciente já usou ("Já usou"), depois a substância, depois as marcas;
  - alergia em vermelho na linha, e o Enter pede um segundo Enter;
  - "Já na receita": o Enter leva até o item, sem repetir;
  - Enter antes do resultado chegar vale para o primeiro.
- **Ao escolher um remédio:** a posologia entra como da última vez ou em modelo da forma, com lacunas "_":
  - comprimido: "Tomar 1 comprimido a cada _ horas, por _ dias.";
  - também há modelo para cápsula, líquido, gotas, tópico, colírio, nasal e inalatório;
  - injetável fica em branco.
  
  O cursor fica na primeira lacuna, já selecionada, e Tab passa para a próxima. Lacuna que sobrou impede a emissão.
- **Quantidade calculada** (`Receita.quantidade`):
  - a conta é unidades por tomada × tomadas por dia × dias, com uso contínuo = 30 dias. Ex.: "1 cápsula a cada 8 horas,
    por 7 dias" → 21 cápsulas, com "calculada" em roxo;
  - só vale para o que se conta (comprimido, cápsula…);
  - "se dor", "se necessário", líquido ou lacuna aberta usam a embalagem da apresentação;
  - digitar a quantidade à mão desliga a conta.
- **Uso contínuo:** é o texto "uso contínuo" na posologia. O que se vê é o que sai.
- **Avisos:** a etiqueta fica vermelha (alergia, talão), âmbar (dose, rim) ou azul (controle especial,
  antimicrobiano), e as frases ficam numa lista logo abaixo do texto.
- **Teclado:**
  - ↑↓, Enter e Esc na busca;
  - Tab nas lacunas;
  - Enter na posologia → quantidade → busca;
  - ← ↑ no começo e → ↓ no fim de um trecho passam ao anterior ou ao próximo;
  - Backspace na posologia vazia tira o remédio (com Desfazer);
  - ⌘/Ctrl+Enter emite.
  
  Para o leitor de tela: combobox com `aria-activedescendant` e entrar, sair e a conta anunciados (`aria-live`).
- **Emitir** (na linha das abas): confirma na própria tela, embaixo da lista: o que sai, os avisos, Voltar e "Emitir e imprimir".
  - Falta posologia ou quantidade: diz o quê e leva o cursor até lá.
- **Redesenhar:** cada item guarda o seu nó. Salvar ou conferir não recria o campo em que se está escrevendo.
- **Possíveis prescrições:** o "Adicionar" das Sugestões leva à posologia do item na Receita, para revisar.
- **Histórico:** o "Prescrever novamente" põe o item na lista da receita.
- **Depois de emitir:** o cartão "Atualizar as medicações em uso?" mostra a diferença, cada linha com uma caixa:
  - entra o remédio de uso contínuo que não está no cadastro;
  - troca a linha quando a dose mudou (a mesma dose escrita de outro jeito não conta).
- **Consultas (Resumo):** as emitidas aparecem no card da consulta, na aba Consultas do painel do Resumo, e, com ele, no
  "Exportar PDF". (A aba Histórico do prontuário saiu.)
- **Receita de hoje:** na aba Prescrição do seletor de cima (Prontuário · Prescrição).
- **Histórico de receitas:** fica no fim da Análise, em "Histórico de medicações", depois das Evoluções (28/12: a aba Prescrições saiu do segmento),
  numa tabela só (19/12: sem separar "Medicamentos em uso" e "Histórico"; colunas Medicação · Posologia · Quantidade).
  Os remédios em uso do resumo clínico que nunca saíram numa receita emitida vêm em cima, só com o nome e "Em uso"; nas
  receitas, a linha mais nova de cada remédio em uso (mesmo remédio e dose) leva "Em uso" embaixo do nome.
  O histórico é uma lista só (uma linha por remédio, a data da receita embaixo do nome; a consulta e o tipo na dica),
  sem "Cancelar receita" e sem "Imprimir 2ª via" na tela (a rota de cancelar continua no servidor). O "Usar nesta
  consulta" põe o remédio na receita de hoje e abre a aba Prescrição. A receita achada na busca abre no histórico
  (fim da Análise; o rascunho de hoje, na aba Prescrição). A tabela, sem título, contagem e
  busca própria (as 5 mais novas e "Mostrar todas"). A dose do cadastro só casa com a da receita quando é a mesma
  (`rxDoseIgual`: 15 mg não é 5 mg, 150 mcg não é 50 mcg, 1 g não é 1 gota; espaços e milhar não contam: 500 mg / ml
  é 500 mg/ml, 50 000 UI e 1.000 mg são 50000 UI e 1000 mg; "50 mg, 1 cp" casa com 50 mg). Não vai no PDF
  do prontuário (as emitidas já vão no card da consulta).
- **Impressão:** a linha do remédio leva a forma ("Losartana potássica 50 mg, comprimido revestido") e o uso
  contínuo uma vez só; as orientações vêm depois dos remédios. Só a folha vai para o papel enquanto `body.rxp` estiver ligado; desliga no `afterprint`. No Safari, o
  `window.print()` não espera a impressão terminar.
- **Papel:** A4 ou A5 (meia folha), em Configurações. O `<style id="rxPapel">` põe o `@page` só enquanto a receita
  imprime; o PDF do prontuário continua em A4.

## Possíveis prescrições (`app/prescricao.py`, `POST /prontuario/prescricao/sugerir`)
**O que sugere:** só remédios NOVOS para o paciente, no máximo 2. Nenhum que esteja em uso nem que já tenha saído
numa receita emitida. Os remédios em uso não aparecem aqui: ficam no Histórico, com "Prescrever novamente" em cada
linha.

1. **Perfil, sem nome:** sexo, idade, problemas, remédios em uso e alergias; "Já usou" (os remédios das receitas
   emitidas que não estão em uso; cancelada não conta); e o último valor de cada sinal e exame, com a data. A TFG é
   pela CKD-EPI 2021, igual à tela. Ainda passa por `scribe.mask`.
2. **Fontes:**
   - uma busca na base do assistente por problema (até 4): tratamento e escolha do remédio;
   - com a TFG abaixo de 60, também a escolha e a dose de remédios na doença renal.
   
   As buscas rodam em paralelo. Trechos com semelhança abaixo de 0,35 ficam de fora, e o limite é de 12. A base tem
   artigos do PubMed Central, em inglês; as diretrizes brasileiras ainda não estão nela.
3. **Modelo:** `OPENAI_PRESC_MODEL`, padrão gpt-5.4. O prompt fica em `app/data/prescricao_prompt.txt`, com
   `PROMPT_VERSION` amarrada ao texto por teste.
4. **Conferências** (`finish`):
   - só entra "iniciar"; manter, ajustar e suspender são descartados;
   - cada um precisa de fonte e de ser um remédio conhecido;
   - fica de fora o que está em uso, o que já usou, o repetido, o que bate com alergia e o que a função renal
     contraindica;
   - são no máximo 2;
   - dose fora da faixa usual e ajuste renal viram aviso.
   
   A comparação de nomes é a de `scribe.same_drug`, que tolera até 2 letras de diferença. Por isso dapagliflozina e
   empagliflozina contam como o mesmo remédio, e outro remédio da mesma classe de um já usado também sai.
5. **Guarda em memória** por 24 h, enquanto o perfil não muda.

### Na tela
- **Na tela:** as sugestões ficam na aba Sugestões da Prescrição, até 2, no desenho das linhas de Renovar. Cada uma
  mostra remédio, dose e posologia, e "Sugestão da IA · motivo" numa linha (inteiro ao passar o mouse). A única ação é
  **Adicionar**, que leva o item à receita, com o cursor na posologia para revisar. A linha some quando o remédio está
  na receita.
- **Avisos:** os de alergia, dose e função renal aparecem quando houver.
- **Observação da IA:** não aparece (o servidor ainda a devolve).
- **Nada com indicação clara:** aparece "Nenhum remédio novo com indicação clara agora."
- **Perfil mudou:** gera de novo ao abrir a aba. Conta como mudança o cadastro e o último valor de cada sinal e exame.
  - **Com a aba aberta:** não gera sozinho, porque gerar gasta crédito e troca a lista. O que o médico muda pela
    própria aba (atualizar as em uso) não conta.
  - **Se a IA falhar:** abrir a aba de novo tenta outra vez.

### Gravação da consulta
Os remédios que a gravação extrai (`scribe.finish` → `meds`) entram no rascunho da receita desta consulta como "Da
gravação" (`prescricao.da_gravacao`), para revisar:
- entra o mantido, o ajustado (os dois de uso contínuo) e o iniciado; o suspenso não entra;
- o que já está no rascunho não repete (`prescricao.mesmo_remedio`), nem ao gerar de novo;
- gerar de novo não desfaz o que o médico fez: o remédio que alguma geração anterior já levou não volta (ele pode tê-lo
  tirado), mesmo que a última não o tenha citado — a gravação guarda a soma do que a receita de fato tratou
  (`recordings.scribe.receita_meds`, cada remédio uma vez, os 200 mais recentes). A comparação, aqui e contra o que já
  está no rascunho e entre os remédios da mesma geração, é `server._mesmo`: o mesmo texto ou `prescricao.mesmo_remedio`,
  que compara o nome sem sal, forma, dose e unidade ("cloridrato de metformina" é metformina, "D3 7.000 UI" e "Vitamina
  D3" são D3, mas "cloridrato de sertralina" não é "cloridrato de fluoxetina"). Na dúvida conta como o mesmo: a
  associação que começa pela losartana não entra se a losartana foi tirada ou está no rascunho. No pior caso a gravação
  deixa de sugerir (o médico vê no SOAP e põe à mão); nunca repete nem traz de volta o que ele tirou. O mesmo remédio
  dito duas vezes na consulta entra uma vez: o ajustado, depois o iniciado, depois o mantido, e no empate o mais recente
  (a dose nova do ajuste). Se a receita der erro, nada fica lembrado e gerar de novo tenta outra vez;
- duas gerações ao mesmo tempo do mesmo paciente (clique duplo, duas abas) mexem na receita uma de cada vez
  (`_rx_lock`), e cada uma relê a memória na hora: um rascunho só, e nada do que a outra lembrou se perde;
- a consulta com receita já emitida não ganha rascunho novo: a da agenda pelo evento, a com evolução por ela, e qualquer
  uma pela receita que a própria gravação alimentou (`recordings.scribe.receita_id`; vale para a avulsa sem evolução);
- a receita só muda depois que a evolução gerada é válida e foi guardada;
- a tela recarrega a receita e avisa quantos entraram;
- se der erro, a evolução sai do mesmo jeito, sem a receita (`_receita_da_gravacao`).

**Acesso:** só as contas da gravação (`SCRIBE_EMAILS` / `SCRIBE_ALL`; `SCRIBE_OFF` desliga). Sem acesso, o cartão não
aparece. Se a IA falhar, aparece o aviso com "Tentar de novo". A rota `POST /prontuario/renovacao` (`scribe.renovacao`)
continua no servidor, mas a tela não a usa mais.

**Custo:** cerca de US$ 0,015 a 0,025 por geração, levando de 15 a 25 s.

## Testes
- **Sem crédito:**
  - `tests/test_receitas.py`: rotas e conferência, com o banco em memória `tests/fake_receitas.py`, também usado pelo
    preview. Na busca (`test_busca_*`):
    - acha pelo remédio e pelo paciente, sem acento nem maiúscula, e o termo não vai para o log;
    - nunca mostra receita de outro médico;
    - deixa de fora o rascunho vazio;
    - sem termo, traz as 20 mais recentes; com termo, até 30;
    - confere o formato do resultado;
    - `%` e `_` não são curinga;
  - `tests/test_db_integration.py`: o SQL no banco de testes. A busca está em `test_busca_de_receitas`: dois médicos
    (o outro não acha nada; receita apontando para paciente de outro médico não aparece), acento, sem curinga,
    rascunho vazio de fora e a de exemplo achada pelo nome;
  - `tests/test_prescricao.py` e `tests/test_renovacao.py`.
- **E2E** `tests/e2e/prescricoes.mjs`, num preview só dele: `PREVIEW=http://localhost:8792`, launch config
  `opendoctor-presc-e2e`, nunca a porta que o usuário está usando. Cenários:
  - excluir e desfazer;
  - item manual com alergia;
  - emitir sem CRM e depois em vias;
  - talão;
  - controle especial;
  - o histórico em uma lista só (sem Cancelar e sem 2ª via);
  - recarregar no meio;
  - receita no Histórico;
  - atualizar as medicações em uso depois de emitir;
  - possíveis prescrições: só 2 remédios novos e só o "Adicionar"; a sugestão do nome do remédio;
  - escolha dos itens no Histórico de receitas (fim da Análise);
  - receita em A5.

  O preview usa uma resposta real guardada (`scripts/preview_prescricao.json`, prompt 2026-10-17.1, Maria fictícia):
  dapagliflozina e semaglutida.
- **Qualidade da IA:** `scripts/presc_try.py`. **Gasta crédito:** só com o ok do usuário.

## Pendências
- **Médico revisor:** `controlados.tsv`, `antimicrobianos.tsv`, `ajuste_renal.tsv` e o prompt. É sugestão de conduta,
  perto da RDC 657/2022 da Anvisa.
- **Médico revisor e advogado:** a Controlada imprime "Receituário de controle especial" para o que o médico escolher,
  mesmo fora da Portaria 344 (decisão do usuário, 18/12).
- **Advogado:** modelo de receita, assinatura digital (ICP-Brasil), RIPD e Política, incluindo o envio do perfil à IA.
- **Produção:** as migrações 0014 (receitas) e 0015 (papel da receita) vão para produção só com o ok do usuário; no
  banco de testes já foram aplicadas.
- **Fase 3, o que depende de decisão:**
  - enviar ao paciente por WhatsApp ou e-mail (dado de saúde saindo do app: decidir com o usuário e o advogado);
  - receita digital com assinatura ICP-Brasil (integração externa; decidir com o advogado).
- **Reordenar os itens da receita:** está no plano, sem fase.
