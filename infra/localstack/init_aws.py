"""Provisiona os recursos simulados da AWS no LocalStack.

Fluxo de processamento de imagens (Atividade 3):

    upload no bucket de originais
      -> S3 publica ObjectCreated no tópico SNS
        -> SNS envia para a fila SQS de processamento
          -> event source mapping aciona a Lambda
            -> miniatura gravada no bucket processados

O S3 não chama a Lambda diretamente: a fila absorve picos, reentrega mensagens
que falharam e, depois de MAXIMO_TENTATIVAS tentativas, desvia para a DLQ.

Como o LocalStack Community não persiste recursos entre restarts, tudo é
recriado de forma idempotente a cada execução do provisionador.
"""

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

# SNS/SQS: nomes do tópico e das filas do pipeline de mensageria.
# Chegam por variável de ambiente (docker-compose.yml / .env.example).
TOPICO = os.getenv("SNS_TOPICO_IMAGENS", "imagens-enviadas")
FILA = os.getenv("SQS_FILA_PROCESSAMENTO", "fila-processamento")
FILA_DLQ = os.getenv("SQS_FILA_DLQ", "fila-processamento-dlq")

# SNS/SQS: parâmetros de entrega da fila principal.
# VisibilityTimeout 120s porque a Lambda tem timeout de 60s, e
# maxReceiveCount 3 significa que 3 falhas seguidas levam a mensagem
# para a dead letter queue em vez de reentregar para sempre.
VISIBILIDADE_SEGUNDOS = "120"
MAXIMO_TENTATIVAS = "3"


def clientes():
    args = dict(
        endpoint_url=ENDPOINT,
        region_name=REGION,
        aws_access_key_id=ACCESS,
        aws_secret_access_key=SECRET,
    )
    # SNS/SQS: o sns publica o evento ObjectCreated vindo da S3 e o sqs
    # guarda as mensagens que serão entregues à Lambda.
    return (
        boto3.client("s3", **args),
        boto3.client("lambda", **args),
        boto3.client("sns", **args),
        boto3.client("sqs", **args),
    )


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
    return aguardar_lambda(lambda_client)["FunctionArn"]


def aguardar_lambda(lambda_client):
    for _ in range(60):
        configuracao = lambda_client.get_function(FunctionName=FUNCAO)["Configuration"]
        if configuracao.get("State", "Active") == "Active" and configuracao.get(
            "LastUpdateStatus", "Successful"
        ) == "Successful":
            return configuracao
        time.sleep(2)
    raise RuntimeError("Lambda não ficou ativa no tempo esperado")


def garantir_fila(sqs, nome, atributos=None):
    """Cria a fila se não existir e sempre reaplica os atributos informados.

    Reaplicar os atributos deixa a atualização de configuração (por exemplo,
    a RedrivePolicy) valer também quando a fila já foi criada em uma execução
    anterior.
    """
    # SNS/SQS: get_queue_url/create_queue idempotentes da fila (SQS).
    try:
        url = sqs.get_queue_url(QueueName=nome)["QueueUrl"]
    except ClientError:
        url = sqs.create_queue(QueueName=nome)["QueueUrl"]
    if atributos:
        sqs.set_queue_attributes(QueueUrl=url, Attributes=atributos)
    return url


def arn_da_fila(sqs, url):
    # SNS/SQS: o ARN é exigido pela RedrivePolicy, pela política da fila e
    # pelo Endpoint do subscribe.
    return sqs.get_queue_attributes(
        QueueUrl=url, AttributeNames=["QueueArn"]
    )["Attributes"]["QueueArn"]


def garantir_filas(sqs):
    """Cria a DLQ e a fila principal ligada a ela.

    A DLQ precisa existir antes, pois o RedrivePolicy da fila principal aponta
    para o ARN dela.
    """
    # SNS/SQS: a dead letter queue recebe as mensagens que falharam 3 vezes.
    url_dlq = garantir_fila(sqs, FILA_DLQ)
    arn_dlq = arn_da_fila(sqs, url_dlq)
    # SNS/SQS: fila principal com RedrivePolicy (DLQ + maxReceiveCount) e
    # VisibilityTimeout; é ela que recebe as notificações do tópico.
    url_fila = garantir_fila(
        sqs,
        FILA,
        atributos={
            "RedrivePolicy": json.dumps(
                {"deadLetterTargetArn": arn_dlq, "maxReceiveCount": MAXIMO_TENTATIVAS}
            ),
            "VisibilityTimeout": VISIBILIDADE_SEGUNDOS,
        },
    )
    return url_fila, arn_da_fila(sqs, url_fila)


def garantir_topico(sns):
    """Cria o tópico e libera o bucket original para publicar nele.

    Na AWS real a S3 só consegue publicar no tópico se a política dele
    permitir o principal ``s3.amazonaws.com``.
    """
    # SNS/SQS: create_topic é idempotente; reexecutar devolve o mesmo ARN.
    arn = sns.create_topic(Name=TOPICO)["TopicArn"]
    # SNS/SQS: política de tópico liberando a S3 a publicar (sns:Publish).
    politica = json.dumps(
        {
            "Version": "2012-10-17",
            "Statement": [
                {
                    "Effect": "Allow",
                    "Principal": {"Service": "s3.amazonaws.com"},
                    "Action": "sns:Publish",
                    "Resource": arn,
                    "Condition": {"ArnEquals": {"aws:SourceArn": f"arn:aws:s3:::{ORIGINAIS}"}},
                }
            ],
        }
    )
    sns.set_topic_attributes(TopicArn=arn, AttributeName="Policy", AttributeValue=politica)
    return arn


def conectar_topico_a_fila(sns, sqs, topico_arn, url_fila, arn_fila):
    """Inscreve a fila no tópico e libera o SNS para escrever nela.

    RawMessageDelivery fica em ``false`` (padrão): o corpo da mensagem na fila
    é o envelope do SNS, que guarda o evento S3 no campo ``Message``. O código
    da Lambda lê as duas versões.
    """
    # SNS/SQS: política da fila liberando o tópico a enviar mensagens
    # (sqs:SendMessage) -- sem ela a AWS real recusaria a entrega.
    politica = json.dumps(
        {
            "Version": "2012-10-17",
            "Statement": [
                {
                    "Effect": "Allow",
                    "Principal": {"Service": "sns.amazonaws.com"},
                    "Action": "sqs:SendMessage",
                    "Resource": arn_fila,
                    "Condition": {"ArnEquals": {"aws:SourceArn": topico_arn}},
                }
            ],
        }
    )
    sqs.set_queue_attributes(QueueUrl=url_fila, Attributes={"Policy": politica})
    # SNS/SQS: subscribe liga o tópico à fila; é a etapa que faz o SNS
    # repassar cada ObjectCreated para dentro da fila.
    resultado = sns.subscribe(
        TopicArn=topico_arn,
        Protocol="sqs",
        Endpoint=arn_fila,
        Attributes={"RawMessageDelivery": "false"},
    )
    return resultado["SubscriptionArn"]


def ligar_fila_a_lambda(lambda_client, arn_fila):
    """Cria (ou reutiliza) o event source mapping fila -> Lambda."""
    # SNS/SQS: o event source mapping é quem faz o Lambda ser acionado pelas
    # mensagens da fila (em vez de a S3 chamar a função diretamente).
    mapeamentos = lambda_client.list_event_source_mappings(
        EventSourceArn=arn_fila, FunctionName=FUNCAO
    ).get("EventSourceMappings", [])
    if mapeamentos:
        uuid = mapeamentos[0]["UUID"]
    else:
        uuid = lambda_client.create_event_source_mapping(
            EventSourceArn=arn_fila,
            FunctionName=FUNCAO,
            Enabled=True,
        )["UUID"]
    return aguardar_mapeamento(lambda_client, uuid)


def aguardar_mapeamento(lambda_client, uuid):
    for _ in range(60):
        mapeamento = lambda_client.get_event_source_mapping(UUID=uuid)
        estado = mapeamento.get("State", "")
        if estado == "Enabled":
            return mapeamento
        if estado in ("Disabled", "Deleting"):
            raise RuntimeError(f"Event source mapping em estado inesperado: {estado}")
        time.sleep(2)
    raise RuntimeError("Mapeamento fila -> Lambda não ficou ativo no tempo esperado")


def configurar_gatilho(s3, topico_arn):
    """Assina o bucket original no tópico SNS para eventos ObjectCreated.

    A configuração é substituída por inteiro, o que também remove o gatilho
    direto para a Lambda usado antes do pipeline de mensageria.
    """
    # SNS/SQS: daqui pra frente a S3 fala com o SNS (TopicConfigurations),
    # não mais com a Lambda (LambdaFunctionConfigurations foi removido).
    s3.put_bucket_notification_configuration(
        Bucket=ORIGINAIS,
        NotificationConfiguration={
            "TopicConfigurations": [
                {"TopicArn": topico_arn, "Events": ["s3:ObjectCreated:*"]}
            ]
        },
    )


def main():
    esperar_localstack()
    s3, lambda_client, sns, sqs = clientes()

    garantir_bucket(s3, ORIGINAIS)
    garantir_bucket(s3, PROCESSADOS)
    arn_funcao = garantir_lambda(lambda_client)
    # SNS/SQS: ordem importa -- fila primeiro (a DLQ precisa existir), depois
    # tópico, inscrição da fila no tópico e só então o event source mapping.
    # A notificação do S3 é gravada por último, para o bucket nunca apontar
    # para um caminho incompleto.
    url_fila, arn_fila = garantir_filas(sqs)
    topico_arn = garantir_topico(sns)
    subscription_arn = conectar_topico_a_fila(sns, sqs, topico_arn, url_fila, arn_fila)
    mapeamento = ligar_fila_a_lambda(lambda_client, arn_fila)
    configurar_gatilho(s3, topico_arn)

    # SNS/SQS: resumo impresso no log do provisionador (docker compose logs
    # provisionador) -- é por ele que se confirma tópico, filas e mapeamento.
    print(
        json.dumps(
            {
                "buckets": [ORIGINAIS, PROCESSADOS],
                "lambda": arn_funcao,
                "topico": topico_arn,
                "inscricao": subscription_arn,
                "fila": arn_fila,
                "dlq": f"arn:aws:sqs:{REGION}:000000000000:{FILA_DLQ}",
                "event_source_mapping": mapeamento["UUID"],
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
