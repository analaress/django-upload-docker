# Anotações — pipeline SNS/SQS (S3 → SNS → SQS → Lambda)

Este arquivo reúne **onde o SNS/SQS está usado no código** e **como tudo executa
de ponta a ponta**.

Todos os pontos de uso estão marcados no próprio código com o prefixo `SNS/SQS:`
nos comentários. Para listar todos de uma vez:

```bash
grep -rn "SNS/SQS" --include="*.py" --include="*.yml" --include="*.sh" --include="*.example" .
```

São 29 marcadores em 5 arquivos: `infra/localstack/init_aws.py` (15),
`lambda/processar_imagem.py` (4), `docker-compose.yml` (3),
`scripts/ver-filas.sh` (6) e `.env.example` (1).

---

## 1. Visão geral

```text
                      SUBIDA DA STACK (uma vez)
  docker compose up -d --build
        -> provisionador cria buckets, Lambda, DLQ, fila, tópico,
           inscrição, event source mapping e a notificação do S3

                      CADA UPLOAD (tempo real)
  Django ──upload_fileobj──> S3 bucket originais
                                │ ObjectCreated
                                ▼
                          SNS imagens-enviadas
                                │ subscribe (entrega com envelope SNS)
                                ▼
                     SQS fila-processamento (VisibilityTimeout 120s)
                                │ event source mapping
                                ▼
                     Lambda processar-imagem (miniatura 300x300)
                                │ upload_fileobj
                                ▼
                       S3 bucket processados
                                │
                                ▲
                     3 falhas seguidas → SQS fila-processamento-dlq
```

### Cada tecnologia, em palavras simples

As mesmas tecnologias apresentadas no slide `central_arquivos_slide.html`:

- **Django** — a aplicação em si. Monta as telas, valida o upload, controla o
  login e pergunta ao PostgreSQL quais arquivos listar. Não fala com SNS nem
  com SQS: só grava e lê no S3.
- **PostgreSQL** — o caderno da aplicação. Guarda os *dados* de cada arquivo
  (nome, tamanho, chave no S3 e dono), não o arquivo em si. É o que a listagem
  consulta.
- **S3** — o estoque de arquivos. É onde os binários ficam: originais em
  `central-arquivos-originais` e miniaturas em `central-arquivos-processados`.
  Quando um objeto novo entra, é a própria S3 que publica o aviso que dá início
  ao processamento.
- **DynamoDB** — a ficha de usuários. Tabela `usuarios` com e-mail e o hash da
  senha, consultada no cadastro e no login. Arquivos não ficam lá.
- **SNS** — o quadro de avisos. A S3 publica "chegou um arquivo novo" no tópico
  `imagens-enviadas`; ele não guarda nada, só repassa para quem estiver
  inscrito — no caso, a fila SQS.
- **SQS** — a fila de atendimento. Guarda esses avisos em ordem e entrega um por
  vez para a Lambda, protegendo o processamento de picos de upload.
- **Lambda** — a fábrica de miniaturas. Uma função que roda só quando chega
  trabalho: abre a imagem, reduz para até `300x300` e grava o JPEG no bucket de
  processados. Não tem servidor próprio para manter.
- **LocalStack** — o "AWS de mentirinha". Roda S3, DynamoDB, Lambda, SNS e SQS
  dentro do próprio computador, sem conta, sem custo e sem internet.
- **Docker Compose** — o empacotador. Um comando (`docker compose up -d
  --build`) sobe tudo junto: PostgreSQL, LocalStack, provisionador, Django e
  Nginx.

O **Nginx** (porta `8090`, o porteiro que repassa para o Django) também faz
parte da stack, mas não aparece no slide.

> **E o que são as "3 falhas seguidas → fila-processamento-dlq"?**
>
> Se a Lambda devolver erro ao processar uma mensagem, o SQS não desiste: a
> mensagem volta para a fila e é tentada de novo, depois de 120 segundos. Se
> falhar **três vezes seguidas** (`maxReceiveCount=3`), o SQS para de
> reentregar e desvia a mensagem para a **dead letter queue**
> (`fila-processamento-dlq`) — a "fila dos problemas".
>
> Assim, um arquivo quebrado não fica ocupando a fila para sempre: ele fica
> guardado ali para alguém olhar depois, e as próximas mensagens seguem
> normalmente. É a linha de retorno do diagrama acima,
> `3 falhas seguidas → SQS fila-processamento-dlq`.

---

## 2. Onde o SNS/SQS aparece no código

### 2.1 Provisionamento — `infra/localstack/init_aws.py`

Roda **uma vez por subida da stack** (é o `CMD` do
`infra/localstack/Dockerfile:11`). Criado de forma idempotente: reexecutar não
duplica nada.

| Linha | Marca | O que faz |
|---|---|---|
| `init_aws.py:34` | `# SNS/SQS: nomes do tópico e das filas...` | Declara `TOPICO` (`:36`), `FILA` (`:37`) e `FILA_DLQ` (`:38`), lidas das variáveis de ambiente |
| `init_aws.py:40` | `# SNS/SQS: parâmetros de entrega da fila principal` | `VISIBILIDADE_SEGUNDOS = "120"` e `MAXIMO_TENTATIVAS = "3"` — controlam retry e ida para a DLQ |
| `init_aws.py:55` | `# SNS/SQS: o sns publica ... e o sqs guarda ...` | `clientes()` (`:48`) passa a devolver também os clientes `sns` e `sqs` (`:57`) |
| `init_aws.py:132` | `# SNS/SQS: get_queue_url/create_queue idempotentes` | `garantir_fila()` (`:125`) — cria a fila se não existir e reaplica atributos |
| `init_aws.py:143` | `# SNS/SQS: o ARN é exigido pela RedrivePolicy...` | `arn_da_fila()` (`:142`) — ARN usado nas políticas e no `subscribe` |
| `init_aws.py:156` | `# SNS/SQS: a dead letter queue recebe...` | `garantir_filas()` (`:150`) cria primeiro a **DLQ** (a RedrivePolicy dela precisa existir antes) |
| `init_aws.py:159` | `# SNS/SQS: fila principal com RedrivePolicy...` | Cria a **fila principal** com `RedrivePolicy` (DLQ + `maxReceiveCount=3`) e `VisibilityTimeout=120` |
| `init_aws.py:180` | `# SNS/SQS: create_topic é idempotente...` | `garantir_topico()` (`:174`) cria o tópico SNS |
| `init_aws.py:182` | `# SNS/SQS: política de tópico liberando a S3 a publicar` | `sns:set_topic_attributes` com `Policy` → `Principal: s3.amazonaws.com`, `Action: sns:Publish` |
| `init_aws.py:208` | `# SNS/SQS: política da fila liberando o tópico a enviar` | `conectar_topico_a_fila()` (`:201`) grava na fila `Policy` → `Principal: sns.amazonaws.com`, `Action: sqs:SendMessage` |
| `init_aws.py:225` | `# SNS/SQS: subscribe liga o tópico à fila` | `sns.subscribe(Protocol="sqs", Attributes={"RawMessageDelivery": "false"})` — **é a etapa que liga SNS à fila** |
| `init_aws.py:238` | `# SNS/SQS: o event source mapping é quem faz o Lambda ser acionado` | `ligar_fila_a_lambda()` (`:236`) cria/reutiliza o `create_event_source_mapping` fila → Lambda e espera ficar `Enabled` (`aguardar_mapeamento()`, `:254`) |
| `init_aws.py:272` | `# SNS/SQS: daqui pra frente a S3 fala com o SNS` | `configurar_gatilho()` (`:266`) grava `TopicConfigurations` no bucket (substitui por inteiro, removendo o antigo gatilho direto `LambdaFunctionConfigurations` e o `add_permission`) |
| `init_aws.py:291` | `# SNS/SQS: ordem importa...` | Ordem em `main()` (`:284`): buckets → Lambda → **DLQ/fila → tópico → inscrição → mapeamento** → notificação do S3 por último |
| `init_aws.py:301` | `# SNS/SQS: resumo impresso no log` | O `print` final devolve `topico`, `inscricao`, `fila`, `dlq` e `event_source_mapping` |

### 2.2 Processamento — `lambda/processar_imagem.py`

Roda **a cada mensagem entregue pela fila**.

| Linha | Marca | O que faz |
|---|---|---|
| `processar_imagem.py:11` | `# SNS/SQS: o evento não chega mais direto da S3...` | Explica que o corpo em `registro["body"]` é a mensagem da fila e apresenta os desembrulhadores |
| `processar_imagem.py:54` | `# SNS/SQS: percorre as mensagens do lote...` | `registros_s3()` (`:40`) e `_registros_de()` (`:25`) desembrulham: corpo SQS → envelope SNS (`Message`) → evento S3. Aceitam também corpo cru, SNS direto e S3 direto |
| `processar_imagem.py:88` | `# SNS/SQS: um item por mensagem da fila...` | O `handler()` (`:74`) itera sobre as mensagens do lote entregue pelo event source mapping |
| `processar_imagem.py:105` | `# SNS/SQS: é esse raise que ativa o retry...` | `raise` em falha real → a mensagem fica invisível `VisibilityTimeout` s e volta; após 3 falhas vai para a DLQ |

### 2.3 Infra e configuração

| Linha | Marca | O que faz |
|---|---|---|
| `docker-compose.yml:24` | `# SNS/SQS: sqs e sns precisam estar ativos...` | `SERVICES: s3,dynamodb,lambda,sqs,sns` — sem isso o provisionador falha no `create_topic`/`create_queue` |
| `docker-compose.yml:32` | `# SNS/SQS: nomes do tópico e das filas lidos por init_aws.py` | Variáveis `SNS_TOPICO_IMAGENS`, `SQS_FILA_PROCESSAMENTO`, `SQS_FILA_DLQ` no container do LocalStack |
| `docker-compose.yml:59` | `# SNS/SQS: mesmos nomes, para o provisionador...` | As mesmas 3 variáveis no serviço `provisionador` (é quem realmente cria os recursos) |
| `.env.example:19` | `# SNS/SQS: pipeline de mensageria...` | Documenta as 3 variáveis que podem ser sobrescritas no `.env` |

> O Django (`app/envios/`) **não** fala com SNS/SQS: ele só grava no S3 e o
> resto do caminho é feito por eventos. Não há `boto3` de SQS/SNS na aplicação.

### 2.4 Diagnóstico — `scripts/ver-filas.sh`

| Linha | Marca | O que verifica |
|---|---|---|
| `ver-filas.sh:2` | `# SNS/SQS: inspeção do pipeline...` | Cabeçalho e variáveis |
| `ver-filas.sh:20` | `# SNS/SQS: o tópico precisa existir...` | `sns list-topics` |
| `ver-filas.sh:25` | `# SNS/SQS: confirma que a fila está inscrita` | `sns list-subscriptions` |
| `ver-filas.sh:30` | `# SNS/SQS: RedrivePolicy/VisibilityTimeout...` | `sqs get-queue-attributes` da fila principal |
| `ver-filas.sh:39` | `# SNS/SQS: mensagens acumuladas aqui = problema` | Atributos da **DLQ** |
| `ver-filas.sh:48` | `# SNS/SQS: este mapeamento é o elo...` | `lambda list-event-source-mappings` |

---

## 3. Como tudo executa, do começo ao fim

### 3.1 Subida da stack

1. `docker compose up -d --build`.
2. O container `localstack` sobe com `SERVICES: s3,dynamodb,lambda,sqs,sns`
   (`docker-compose.yml:24`) e passa no healthcheck.
3. O serviço `provisionador` roda `python init_aws.py`
   (`infra/localstack/Dockerfile:11`) e `main()`
   (`infra/localstack/init_aws.py:284`) nesta ordem:
   1. `esperar_localstack()` (`:65`) — espera o `/health`;
   2. `garantir_bucket()` (`:75`) — buckets de originais e processados;
   3. `garantir_lambda()` (`:82`) — cria/atualiza a função e devolve o ARN;
   4. `garantir_filas()` (`:150`) — **DLQ** e depois **fila principal**;
   5. `garantir_topico()` (`:174`) — tópico + política da S3;
   6. `conectar_topico_a_fila()` (`:201`) — política da fila + `subscribe`;
   7. `ligar_fila_a_lambda()` (`:236`) — event source mapping e espera
      `Enabled`;
   8. `configurar_gatilho()` (`:266`) — notificação do S3 no tópico **por
      último**, para o bucket nunca apontar para um caminho incompleto.
4. O `web` (Django) só sobe depois (`depends_on: provisionador:
   condition: service_completed_successfully`).

### 3.2 Upload de uma imagem (tempo real)

1. `POST /` → `enviar_arquivo()` (`app/envios/views.py:65`) monta a chave
   `arquivos/<uuid>-<nome>` (`views.py:70`).
2. `enviar_arquivo_s3()` (`views.py:72`) chama `aws/s3.py:enviar_arquivo()`
   (`:37`) → `upload_fileobj` no bucket **originais**.
3. A S3 dispara `ObjectCreated` e **publica no tópico SNS** — destino gravado
   por `configurar_gatilho()` (`init_aws.py:266`).
4. O SNS entrega para a **fila** inscrita em `conectar_topico_a_fila()`
   (`init_aws.py:201`), com o envelope do SNS no corpo da mensagem
   (`RawMessageDelivery=false`).
5. O **event source mapping** (`init_aws.py:236`) retira a mensagem da fila e
   invoca a Lambda.
6. `handler()` (`processar_imagem.py:74`):
   - `registros_s3()` (`:40`) desembrulha corpo SQS → `Message` → evento S3;
   - `get_object` no bucket originais;
   - Pillow abre, converte RGB e redimensiona para até 300×300;
   - `upload_fileobj` da miniatura `*_miniatura.jpg` no bucket **processados**
     (`processar_imagem.py:119`);
   - devolve `{"processados": [...]}` (é o que aparece no log do LocalStack).
7. De volta ao Django, `pagina_inicial()` (`views.py:25`) lista os arquivos do
   PostgreSQL e `visualizar_miniatura()` (`views.py:47`) lê a miniatura direto
   do S3 quando ela já existe.

O Django **não espera** a Lambda: o upload responde na hora e a miniatura
aparece depois, quando a mensagem for consumida.

### 3.3 Caminhos de falha

| Situação | Comportamento | Onde no código |
|---|---|---|
| Arquivo que não é imagem (PDF, TXT...) | Mensagem consumida normalmente, sem miniatura, sem erro | `processar_imagem.py` — `UnidentifiedImageError` → status `ignorado` |
| Objeto excluído antes da Lambda ler | Mensagem consumida sem reentregar (evita encher a DLQ por exclusão legítima) | `processar_imagem.py:105` — `NoSuchKey`/`NotFound` → `continue` |
| Falha real (S3 fora do ar, permissão...) | `raise` → mensagem volta após `VisibilityTimeout=120s` → nova tentativa | `processar_imagem.py:105` |
| 3 falhas seguidas | Mensagem vai para `fila-processamento-dlq` e para de reentregar | `RedrivePolicy` com `maxReceiveCount=3` (`init_aws.py:159`) |
| Mensagem com JSON inválido / formato desconhecido | Ignorada com aviso no log, sem derrubar o lote | `processar_imagem.py:16` e `:40` |

---

## 4. Formato das mensagens

Com `RawMessageDelivery=false` (padrão, fixado em `init_aws.py:225`), o corpo da
mensagem na fila é o envelope do SNS:

```json
{
  "Type": "Notification",
  "TopicArn": "arn:aws:sns:us-east-1:000000000000:imagens-enviadas",
  "Message": "{\"Records\":[{\"s3\":{\"bucket\":{\"name\":\"central-arquivos-originais\"},\"object\":{\"key\":\"arquivos/foto.png\"}}}]}"
}
```

O `handler` lê assim:

```text
event["Records"][i]["body"]   → string JSON = envelope do SNS
       └─ envelope["Message"] → string JSON = evento da S3
              └─ evento["Records"] → registros com s3.bucket.name / s3.object.key
```

`registros_s3()` (`processar_imagem.py:40`) também aceita:
- corpo já sendo o evento S3 (caso `RawMessageDelivery=true`);
- `event["Records"][i]["Sns"]["Message"]` (assinatura direta no SNS);
- `event["Records"][i]["s3"]` (invocação direta / `awslocal lambda invoke`).

Isso permite testar a Lambda isoladamente sem passar pela fila.

---

## 5. Decisões e limites

- **S3 continua sendo o gatilho** (critério da Atividade 3: "acionada por um
  upload no S3"). O Django não publica na fila; ele só grava no S3.
- **Sem filtro na notificação** (`init_aws.py:266`): um `prefix: arquivos/`
  quebraria teste manual que envia objeto para a raiz do bucket. A Lambda
  descarta sozinha o que não for imagem.
- **`RawMessageDelivery=false`**: mantém o formato padrão do SNS; o parser
  aceita os dois, então dá para mudar sem tocar na Lambda.
- **`VisibilityTimeout=120s`** com Lambda de `60s` (a AWS recomenda 6× = 360s;
  120s é um meio-termo para a demonstração não demorar minutos num retry).
- **`maxReceiveCount=3`** antes de desviar para a DLQ.
- **Sem IAM e sem `ReportBatchItemFailures`**: o LocalStack Community roda com
  `iam` desabilitado e o mapeamento de falha parcial exigiria configurar
  `FunctionResponseTypes` — fica como melhoria futura.
- **Fallback**: se o LocalStack 3.8 não entregar S3→SNS, trocar
  `TopicConfigurations` por `QueueConfigurations` em `init_aws.py:266`
  (S3 → SQS → Lambda, sem o SNS). O parser da Lambda já aceita os dois formatos.
- **Persistência**: o `PERSISTENCE: "1"` é recurso Pro e é ignorado na
  Community; tópico, filas e mapeamento são recriados a cada subida pelo
  provisionador, mas o conteúdo dos buckets não sobrevive a
  `docker compose down`.

---

## 6. Validação

Sem Docker no ambiente de desenvolvimento, a checagem é estática e cobre 60
pontos. O script está no repositório em `scripts/validar_pipeline.py` e roda com
um Python que tenha `boto3` e `Pillow`:

```bash
python3 scripts/validar_pipeline.py   # imprime "TODAS AS VERIFICAÇÕES PASSARAM"
```

Ele cobre:

1. `py_compile` dos dois arquivos Python;
2. cada chamada AWS conferida contra o *service model* do botocore (isso pegou,
   por exemplo, `QueueAttributes=` no lugar de `Attributes=`);
3. `registros_s3()` nos 4 formatos + casos inválidos + lote com 2 mensagens;
4. `handler()` com S3 falso: imagem real → miniatura 300×225 no bucket
   processado, não-imagem ignorada, objeto ausente ignorado, erro real
   propagado;
5. provisionador com SNS/SQS falsos: RedrivePolicy, políticas JSON, `subscribe`
   e idempotência do event source mapping.

Para validar de verdade é preciso rodar no WSL:

```bash
docker compose up -d --build
docker compose logs provisionador      # imprime topico/inscricao/fila/dlq/uuid
bash scripts/ver-filas.sh
# depois envie uma imagem e rode:
bash scripts/ver-processados.sh
```
