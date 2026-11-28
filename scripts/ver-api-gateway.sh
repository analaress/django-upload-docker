#!/usr/bin/env bash
set -euo pipefail
ID="$(docker compose exec -T localstack awslocal apigateway get-rest-apis --query 'items[?name==`central-arquivos-api`].id | [0]' --output text)"
curl -fsS "http://localhost:4566/restapis/${ID}/local/_user_request_/status"
echo
