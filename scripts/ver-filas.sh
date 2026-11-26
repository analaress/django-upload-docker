#!/usr/bin/env bash
# SNS/SQS: inspeção do pipeline de mensageria S3 -> SNS -> SQS -> Lambda.
# Mostra o tópico, a inscrição da fila nele, os atributos das duas filas e o
# event source mapping que aciona a Lambda.
set -euo pipefail

TOPICO="${SNS_TOPICO_IMAGENS:-imagens-enviadas}"
FILA="${SQS_FILA_PROCESSAMENTO:-fila-processamento}"
FILA_DLQ="${SQS_FILA_DLQ:-fila-processamento-dlq}"

url_da_fila() {
  # Normaliza o host para o endereço acessível de dentro do container.
  docker compose exec -T localstack awslocal sqs get-queue-url \
    --queue-name "$1" \
    --query QueueUrl \
    --output text |
    sed -E 's#^https?://[^/]+#http://localhost:4566#'
}

# SNS/SQS: o tópico precisa existir para a S3 publicar o ObjectCreated.
echo "=== Tópicos SNS ==="
docker compose exec -T localstack awslocal sns list-topics

echo
# SNS/SQS: confirma que a fila está inscrita no tópico (subscribe).
echo "=== Assinaturas (SNS -> SQS) ==="
docker compose exec -T localstack awslocal sns list-subscriptions

echo
# SNS/SQS: RedrivePolicy/VisibilityTimeout e o tamanho atual da fila.
echo "=== Fila ${FILA} ==="
FILA_URL="$(url_da_fila "$FILA")"
docker compose exec -T localstack awslocal sqs get-queue-attributes \
  --queue-url "$FILA_URL" \
  --attribute-names QueueArn VisibilityTimeout RedrivePolicy \
    ApproximateNumberOfMessages ApproximateNumberOfMessagesNotVisible

echo
# SNS/SQS: mensagens acumuladas aqui = processamento com problema.
echo "=== Dead letter queue ${FILA_DLQ} ==="
DLQ_URL="$(url_da_fila "$FILA_DLQ")"
docker compose exec -T localstack awslocal sqs get-queue-attributes \
  --queue-url "$DLQ_URL" \
  --attribute-names QueueArn \
    ApproximateNumberOfMessages ApproximateNumberOfMessagesNotVisible

echo
# SNS/SQS: este mapeamento é o elo que faz a fila acionar a Lambda.
echo "=== Mapeamentos fila -> Lambda ==="
docker compose exec -T localstack awslocal lambda list-event-source-mappings
