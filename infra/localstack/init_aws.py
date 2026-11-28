import json
import os
import time
import urllib.request

import boto3
from botocore.exceptions import ClientError

ENDPOINT = os.getenv("AWS_ENDPOINT_URL", "http://localstack:4566")
REGION = os.getenv("AWS_REGION", "us-east-1")
ACCESS = os.getenv("AWS_ACCESS_KEY_ID", "test")
SECRET = os.getenv("AWS_SECRET_ACCESS_KEY", "test")
ORIGINAIS = os.getenv("S3_BUCKET_ORIGINAIS", "central-arquivos-originais")
PROCESSADOS = os.getenv("S3_BUCKET_PROCESSADOS", "central-arquivos-processados")
FUNCAO = os.getenv("LAMBDA_FUNCAO", "processar-imagem")
FILA = os.getenv("SQS_FILA", "arquivos-para-processar")
API_NOME = os.getenv("API_GATEWAY_NOME", "central-arquivos-api")


def clientes():
    args = dict(
        endpoint_url=ENDPOINT,
        region_name=REGION,
        aws_access_key_id=ACCESS,
        aws_secret_access_key=SECRET,
    )
    return boto3.client("s3", **args), boto3.client("lambda", **args), boto3.client("sqs", **args), boto3.client("apigateway", **args)


def esperar_localstack():
    for _ in range(60):
        try:
            with urllib.request.urlopen(f"{ENDPOINT}/_localstack/health", timeout=3):
                return
        except Exception:
            time.sleep(2)
    raise RuntimeError("LocalStack não ficou disponível")


def garantir_bucket(s3, nome):
    try:
        s3.head_bucket(Bucket=nome)
    except ClientError:
        s3.create_bucket(Bucket=nome)


def garantir_lambda(lambda_client):
    with open("/provisionador/lambda.zip", "rb") as pacote:
        codigo = pacote.read()
    args = dict(
        FunctionName=FUNCAO,
        Runtime="python3.12",
        Role="arn:aws:iam::000000000000:role/lambda-role",
        Handler="processar_imagem.handler",
        Timeout=60,
        MemorySize=512,
        Environment={"Variables": {
            "AWS_ENDPOINT_URL": ENDPOINT,
            "AWS_REGION": REGION,
            "AWS_ACCESS_KEY_ID": ACCESS,
            "AWS_SECRET_ACCESS_KEY": SECRET,
            "S3_BUCKET_ORIGINAIS": ORIGINAIS,
            "S3_BUCKET_PROCESSADOS": PROCESSADOS,
        }},
    )
    try:
        lambda_client.get_function(FunctionName=FUNCAO)
        aguardar_lambda(lambda_client)
        lambda_client.update_function_code(FunctionName=FUNCAO, ZipFile=codigo)
        aguardar_lambda(lambda_client)
        lambda_client.update_function_configuration(**args)
    except ClientError as erro:
        if erro.response["Error"]["Code"] != "ResourceNotFoundException":
            raise
        lambda_client.create_function(Code={"ZipFile": codigo}, **args)


def aguardar_lambda(lambda_client, nome=FUNCAO):
    for _ in range(60):
        configuracao = lambda_client.get_function(FunctionName=nome)["Configuration"]
        if configuracao.get("State", "Active") == "Active" and configuracao.get(
            "LastUpdateStatus", "Successful"
        ) == "Successful":
            return configuracao
        time.sleep(2)
    raise RuntimeError("Lambda não ficou ativa no tempo esperado")


def garantir_fila(sqs):
    url = sqs.create_queue(QueueName=FILA)["QueueUrl"]
    arn = sqs.get_queue_attributes(QueueUrl=url, AttributeNames=["QueueArn"])["Attributes"]["QueueArn"]
    return url, arn


def garantir_lambda_status(lambda_client):
    with open("/provisionador/status.zip", "rb") as pacote:
        codigo = pacote.read()
    args = dict(FunctionName="status-api", Runtime="python3.12", Role="arn:aws:iam::000000000000:role/lambda-role", Handler="status.handler", Timeout=10, MemorySize=128)
    try:
        lambda_client.get_function(FunctionName="status-api")
        lambda_client.update_function_code(FunctionName="status-api", ZipFile=codigo)
    except ClientError as erro:
        if erro.response["Error"]["Code"] != "ResourceNotFoundException":
            raise
        lambda_client.create_function(Code={"ZipFile": codigo}, **args)
    return aguardar_lambda(lambda_client, "status-api")["FunctionArn"]


def configurar_s3_para_sqs(s3, sqs_arn):
    s3.put_bucket_notification_configuration(
        Bucket=ORIGINAIS,
        NotificationConfiguration={
            "QueueConfigurations": [
                {"QueueArn": sqs_arn, "Events": ["s3:ObjectCreated:*"]}
            ]
        },
    )


def configurar_consumidor_sqs(lambda_client, sqs_arn):
    funcao = aguardar_lambda(lambda_client)["FunctionArn"]
    try:
        lambda_client.create_event_source_mapping(EventSourceArn=sqs_arn, FunctionName=funcao, Enabled=True, BatchSize=1)
    except ClientError as erro:
        if erro.response["Error"]["Code"] not in {"ResourceConflictException", "ResourceInUseException"}:
            raise


def garantir_api_gateway(api, status_arn):
    apis = api.get_rest_apis(limit=100).get("items", [])
    existente = next((item for item in apis if item["name"] == API_NOME), None)
    api_id = existente["id"] if existente else api.create_rest_api(name=API_NOME)["id"]
    recursos = api.get_resources(restApiId=api_id)["items"]
    raiz = next(item for item in recursos if item.get("path") == "/")["id"]
    recurso = next((item for item in recursos if item.get("path") == "/status"), None)
    recurso_id = recurso["id"] if recurso else api.create_resource(restApiId=api_id, parentId=raiz, pathPart="status")["id"]
    api.put_method(restApiId=api_id, resourceId=recurso_id, httpMethod="GET", authorizationType="NONE")
    uri = f"arn:aws:apigateway:{REGION}:lambda:path/2015-03-31/functions/{status_arn}/invocations"
    api.put_integration(restApiId=api_id, resourceId=recurso_id, httpMethod="GET", type="AWS_PROXY", integrationHttpMethod="POST", uri=uri)
    api.create_deployment(restApiId=api_id, stageName="local")
    return f"http://localhost:4566/restapis/{api_id}/local/_user_request_/status"


def main():
    esperar_localstack()
    s3, lambda_client, sqs, api = clientes()
    garantir_bucket(s3, ORIGINAIS)
    garantir_bucket(s3, PROCESSADOS)
    garantir_lambda(lambda_client)
    fila_url, fila_arn = garantir_fila(sqs)
    configurar_s3_para_sqs(s3, fila_arn)
    configurar_consumidor_sqs(lambda_client, fila_arn)
    status_arn = garantir_lambda_status(lambda_client)
    api_url = garantir_api_gateway(api, status_arn)
    print(json.dumps({"buckets": [ORIGINAIS, PROCESSADOS], "lambda": FUNCAO, "fila": fila_url, "api_status": api_url}))


if __name__ == "__main__":
    main()
