# SNS/SQS — respostas

Perguntas e respostas sobre o pipeline de mensageria `S3 → SNS → SQS → Lambda`.
Complementa o [`anotações.md`](anotações.md).

---

## P1 — O SNS e o SQS são um mensageiro interno? Como ter certeza de que é ele que está sendo usado?

**Resposta: sim, é mensageiro interno** — e dá para provar.

O usuário nunca vê a mensagem. Ele vê apenas o **efeito**: envia a imagem →
aparece "processamento em andamento" → alguns segundos depois a miniatura surge
na listagem. Não existe tela, link ou log de mensagem na interface.

---

### Prova A — A camada que o usuário toca não tem uma linha de SNS/SQS

```bash
$ grep -rni "sns\|sqs\|queue\|topic" app/ nginx/ requirements.txt
(nenhuma ocorrência)
```

E o único cliente AWS que a aplicação cria é o do S3 —
`app/envios/aws/s3.py:18-19`:

```python
def cliente_s3():
    """Retorna um cliente S3 configurado para o ambiente atual."""
    return boto3.client(
        "s3",                       # só S3. Não existe "sns" nem "sqs" aqui
        endpoint_url=settings.AWS_ENDPOINT_URL,
        ...
```

O upload inteiro que o usuário dispara (`app/envios/views.py:65-90`) faz
exatamente duas coisas:

```python
enviar_arquivo_s3(chave, arquivo, content_type=...)   # grava bytes no S3
ArquivoEnviado.objects.create(..., chave_s3=chave)    # grava metadado no PostgreSQL
```

Nada mais. Não existe `send_message`, `publish`, `receive_message` ou view que
leia fila em lugar nenhum do `app/`.

---

### Prova B — Quem fala com SNS/SQS são só arquivos de infraestrutura

```bash
$ grep -rn "boto3.client" --include="*.py" .
./app/envios/aws/s3.py:18:         return boto3.client(          # aplicação: S3
./lambda/processar_imagem.py:77:   s3 = boto3.client(            # Lambda: só le/grava objeto
./infra/localstack/init_aws.py:58: boto3.client("s3", ...)       ┐
./infra/localstack/init_aws.py:59: boto3.client("lambda", ...)   ├ provisionador:
./infra/localstack/init_aws.py:60: boto3.client("sns", ...)      │  roda UMA vez
./infra/localstack/init_aws.py:61: boto3.client("sqs", ...)      ┘  na subida
```

O `sns`/`sqs` do provisionador **só monta a tubulação** (uma vez, no startup) e
o `sqs` **só é lido pela Lambda**, que é o único consumidor:

```python
# lambda/processar_imagem.py:60-61
elif "body" in registro:                    # corpo da mensagem vinda da fila
    registros.extend(_registros_de(_json(registro["body"])))
```

---

### Prova C — A tubulação está montada exatamente assim

```python
# infra/localstack/init_aws.py:274-278  -> S3 publica no TÓPICO (não na Lambda)
s3.put_bucket_notification_configuration(
    Bucket=ORIGINAIS,
    NotificationConfiguration={"TopicConfigurations": [
        {"TopicArn": topico_arn, "Events": ["s3:ObjectCreated:*"]}]})

# infra/localstack/init_aws.py:227-231  -> tópico ligado à FILA
sns.subscribe(TopicArn=topico_arn, Protocol="sqs", Endpoint=arn_fila,
              Attributes={"RawMessageDelivery": "false"})

# infra/localstack/init_aws.py:246-250  -> FILA aciona a LAMBDA
lambda_client.create_event_source_mapping(EventSourceArn=arn_fila,
                                          FunctionName=FUNCAO, Enabled=True)
```

```yaml
# docker-compose.yml:24
SERVICES: s3,dynamodb,lambda,sqs,sns     # sem isso nada disso existe
```

---

## Como ter certeza — 4 verificações

### 1. Checagem estática (sem subir nada)

Roda os greps das Provas A e B:

```bash
grep -rn "boto3.client" --include="*.py" .        # app/ só tem "s3"
grep -rn "SNS/SQS" --include="*.py" --include="*.yml" --include="*.sh" .
```

Se o primeiro mostrar `boto3.client("sns"...)` dentro de `app/`, a premissa
está errada. Hoje não mostra.

### 2. Configuração real com a stack no ar

```bash
docker compose logs provisionador     # imprime topico, inscricao, fila, dlq, uuid
bash scripts/ver-filas.sh
```

O que olhar na saída:

| O que aparece | O que prova |
|---|---|
| `SubscriptionArn` | link **tópico → fila** |
| `EventSourceMappings` com `State: Enabled` e `EventSourceArn` da fila | link **fila → Lambda** |
| `TopicConfigurations` no bucket | link **S3 → tópico** |
| `RedrivePolicy` + `VisibilityTimeout` | retry e DLQ configurados |

### 3. Ler a mensagem de verdade (a prova mais direta)

A mensagem **é** o seu upload:

```bash
# envia um objeto para o bucket
docker compose exec -T localstack awslocal s3 cp foto.png \
  s3://central-arquivos-originais/arquivos/teste.png

# pega a fila e lê uma mensagem (sem segurar a entrega: --visibility-timeout 0)
URL=$(docker compose exec -T localstack awslocal sqs get-queue-url \
        --queue-name fila-processamento --query QueueUrl --output text)
docker compose exec -T localstack awslocal sqs receive-message \
  --queue-url "$URL" --max-number-of-messages 1 --visibility-timeout 0
```

O campo `body` vem com o envelope do SNS e, dentro dele, o evento da S3:

```json
"Message": "{\"Records\":[{\"s3\":{\"bucket\":{\"name\":\"central-arquivos-originais\"},\"object\":{\"key\":\"arquivos/teste.png\"}}}]}"
```

> Ou seja: **a mensagem na fila é literalmente o arquivo que você acabou de
> enviar.** Se a fila estiver vazia, é porque a Lambda já consumiu — use a
> verificação 4 para controlar o timing.

### 4. Teste de causalidade (o mais forte)

```bash
UUID=$(docker compose exec -T localstack awslocal lambda list-event-source-mappings \
        --query 'EventSourceMappings[0].UUID' --output text)

# 1) desabilita o consumo da fila
docker compose exec -T localstack awslocal lambda update-event-source-mapping \
  --uuid $UUID --enabled false

# 2) envia uma imagem -> NAO vai aparecer miniatura, e a mensagem fica parada
bash scripts/ver-filas.sh        # ApproximateNumberOfMessages sobe

# 3) religa -> a miniatura aparece sem reenviar o arquivo
docker compose exec -T localstack awslocal lambda update-event-source-mapping \
  --uuid $UUID --enabled true
```

Mesmo upload, mesma Lambda, mesma S3 — **a única variável que muda é a fila
sendo consumida ou não**. Se a miniatura só aparece com a fila ativa, é ela que
está fazendo o trabalho.

---

## Resumo

O SNS/SQS é interno porque:

1. `app/` não tem uma única referência a eles (grep sem ocorrências);
2. o único consumidor da fila é a Lambda;
3. não existe nenhuma tela que leia mensagem.

| Verificação | Comando | O que prova |
|---|---|---|
| Estática | `grep -rn "boto3.client" --include="*.py" .` | a aplicação só usa S3 |
| Configuração | `bash scripts/ver-filas.sh` | os três elos estão montados |
| Mensagem | `awslocal sqs receive-message ...` | a mensagem é o seu upload |
| Causalidade | `update-event-source-mapping --enabled false` | sem fila, não há miniatura |

Todos os pontos de uso estão marcados no código com o prefixo `# SNS/SQS:`
(29 ocorrências) e detalhados em [`anotações.md`](anotações.md).
