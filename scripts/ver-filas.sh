#!/usr/bin/env bash
# SNS/SQS: inspeção do pipeline de mensageria S3 -> SNS -> SQS -> Lambda.
# Mostra o tópico, a inscrição da fila nele, os atributos das duas filas e o
# event source mapping que aciona a Lambda.
set -euo pipefail

TOPICO="${SNS_TOPICO_IMAGENS:-imagens-enviadas}"
FILA="${SQS_FILA_PROCESSAMENTO:-fila-processamento}"
FILA_DLQ="${SQS_FILA_DLQ:-fila-processamento-dlq}"

url_da_fila() {
  local nome="$1" url
  url="$(docker compose exec -T localstack awslocal sqs get-queue-url \
    --queue-name "$nome" \
    --query QueueUrl \
    --output text 2>/dev/null)" || return 1
  # Normaliza o host para o endereço acessível de dentro do container.
  printf '%s\n' "$url" | sed -E 's#^https?://[^/]+#http://localhost:4566#'
}

sem_fila() {
  cat >&2 <<ERRO

ERRO: a fila "$1" não existe no LocalStack.

Ela é criada pelo provisionador (infra/localstack/init_aws.py) durante a
subida da stack. Confira, nesta ordem:

  1. a stack está no ar?
       docker compose ps

  2. a imagem do provisionador foi reconstruída depois da última alteração
     de código? O init_aws.py é copiado para a imagem no build, então mudar
     o arquivo sozinho não basta:
       docker compose up -d --build

  3. o que o provisionador falou?
       docker compose logs provisionador
     (no sucesso ele imprime topico, inscricao, fila, dlq e o uuid do
     event source mapping)

  4. o serviço sqs está ativo?
       curl -s http://localhost:4566/_localstack/health

ERRO
  exit 1
}

# Pré-condição: sem as filas não há o que inspecionar.
FILA_URL="$(url_da_fila "$FILA")" || sem_fila "$FILA"
DLQ_URL="$(url_da_fila "$FILA_DLQ")" || sem_fila "$FILA_DLQ"

# SNS/SQS: o tópico precisa existir para a S3 publicar o ObjectCreated.
echo "=== Tópicos SNS (esperado: ${TOPICO}) ==="
docker compose exec -T localstack awslocal sns list-topics

echo
# SNS/SQS: confirma que a fila está inscrita no tópico (subscribe).
echo "=== Assinaturas (SNS -> SQS) ==="
docker compose exec -T localstack awslocal sns list-subscriptions

echo
# SNS/SQS: RedrivePolicy/VisibilityTimeout e o tamanho atual da fila.
echo "=== Fila ${FILA} ==="
docker compose exec -T localstack awslocal sqs get-queue-attributes \
  --queue-url "$FILA_URL" \
  --attribute-names QueueArn VisibilityTimeout RedrivePolicy \
    ApproximateNumberOfMessages ApproximateNumberOfMessagesNotVisible

echo
# SNS/SQS: mensagens acumuladas aqui = processamento com problema.
echo "=== Dead letter queue ${FILA_DLQ} ==="
docker compose exec -T localstack awslocal sqs get-queue-attributes \
  --queue-url "$DLQ_URL" \
  --attribute-names QueueArn \
    ApproximateNumberOfMessages ApproximateNumberOfMessagesNotVisible

echo
# SNS/SQS: este mapeamento é o elo que faz a fila acionar a Lambda.
echo "=== Mapeamentos fila -> Lambda ==="
docker compose exec -T localstack awslocal lambda list-event-source-mappings
