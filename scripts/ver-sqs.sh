#!/usr/bin/env bash
set -euo pipefail
FILA="${SQS_FILA:-arquivos-para-processar}"
URL="$(docker compose exec -T localstack awslocal sqs get-queue-url --queue-name "$FILA" --query QueueUrl --output text)"
docker compose exec -T localstack awslocal sqs get-queue-attributes \
  --queue-url "$URL" \
  --attribute-names ApproximateNumberOfMessages ApproximateNumberOfMessagesNotVisible
