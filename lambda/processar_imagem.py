import io
import json
import os
import posixpath
from urllib.parse import unquote_plus

import boto3
from botocore.exceptions import ClientError
from PIL import Image, UnidentifiedImageError

# SNS/SQS: o evento não chega mais direto da S3. Ele percorre
# S3 -> SNS -> SQS e chega aqui com o corpo da mensagem da fila em
# registro["body"]. Os três blocos abaixo remontam o evento S3 original.


def _json(texto):
    """Converte uma string em JSON, devolvendo None quando ela é inválida."""
    try:
        return json.loads(texto)
    except (TypeError, ValueError):
        print("Mensagem descartada: conteúdo não é JSON válido")
        return None


def _registros_de(carga):
    """Devolve os registros S3 de uma carga que pode ser o evento ou um envelope.

    Com o pipeline S3 -> SNS -> SQS -> Lambda, o corpo da mensagem na fila é o
    envelope do SNS e o evento S3 fica no campo ``Message`` desse envelope.
    """
    if not isinstance(carga, dict):
        return []
    if "Message" in carga:
        carga = _json(carga["Message"]) if isinstance(carga["Message"], str) else None
    if not isinstance(carga, dict):
        return []
    return carga.get("Records", [])


def registros_s3(event):
    """Extrai os registros S3 de todos os formatos que a Lambda aceita.

    Formatos suportados:

    * fila com envelope SNS (padrão):
      ``{"Records": [{"body": "<envelope SNS com o evento S3>"}]}``
    * fila com entrega crua (``RawMessageDelivery=true``):
      ``{"Records": [{"body": "<evento S3>"}]}``
    * inscrição direta no SNS:
      ``{"Records": [{"Sns": {"Message": "<evento S3>"}}]}``
    * invocação direta da S3 (ou teste manual com ``awslocal lambda invoke``):
      ``{"Records": [{"s3": {...}}]}``
    """
    # SNS/SQS: percorre as mensagens do lote entregue pela fila e devolve só
    # os registros S3, seja qual for o formato em que chegaram.
    registros = []
    for registro in event.get("Records", []):
        if "s3" in registro:
            registros.append(registro)
        elif "body" in registro:
            registros.extend(_registros_de(_json(registro["body"])))
        elif "Sns" in registro:
            registros.extend(_registros_de(_json(registro["Sns"].get("Message"))))
        else:
            print(f"Registro em formato desconhecido ignorado: {sorted(registro)}")
    return registros


def _objeto_removido(erro):
    codigo = str(erro.response.get("Error", {}).get("Code", ""))
    return codigo in ("NoSuchKey", "NotFound", "404")


def handler(event, context):
    endpoint = os.getenv("AWS_ENDPOINT_URL", "http://localstack:4566")
    region = os.getenv("AWS_REGION", "us-east-1")
    s3 = boto3.client(
        "s3",
        endpoint_url=endpoint,
        region_name=region,
        aws_access_key_id=os.getenv("AWS_ACCESS_KEY_ID", "test"),
        aws_secret_access_key=os.getenv("AWS_SECRET_ACCESS_KEY", "test"),
    )
    origem = os.getenv("S3_BUCKET_ORIGINAIS", "central-arquivos-originais")
    destino = os.getenv("S3_BUCKET_PROCESSADOS", "central-arquivos-processados")

    processados = []
    # SNS/SQS: um item por mensagem da fila; se alguma falhar, o erro abaixo
    # derruba a invocação inteira e a fila reentrega o lote.
    for registro in registros_s3(event):
        bucket = registro["s3"]["bucket"]["name"]
        chave = unquote_plus(registro["s3"]["object"]["key"])
        try:
            objeto = s3.get_object(Bucket=bucket, Key=chave)
        except ClientError as erro:
            # Arquivo excluído entre o upload e o consumo da mensagem: não há
            # o que processar, então seguimos sem reentregar a mensagem.
            if _objeto_removido(erro):
                print(f"Objeto removido antes do processamento: s3://{bucket}/{chave}")
                processados.append({"chave": chave, "status": "ignorado"})
                continue
            # Falha real (S3 indisponível, erro de permissão etc.): o erro é
            # propagado para a fila reentregar a mensagem e, se persistir,
            # enviá-la para a dead letter queue.
            # SNS/SQS: é esse raise que ativa o retry (VisibilityTimeout) e,
            # após 3 tentativas, o encaminhamento para fila-processamento-dlq.
            raise
        try:
            imagem = Image.open(io.BytesIO(objeto["Body"].read())).convert("RGB")
        except UnidentifiedImageError:
            print(f"Arquivo não-imagem ignorado: s3://{bucket}/{chave}")
            processados.append({"chave": chave, "status": "ignorado"})
            continue
        imagem.thumbnail((300, 300))
        saida = io.BytesIO()
        imagem.save(saida, format="JPEG", quality=85)
        saida.seek(0)
        nome = posixpath.splitext(chave)[0] + "_miniatura.jpg"
        s3.upload_fileobj(saida, destino, nome, ExtraArgs={"ContentType": "image/jpeg"})
        processados.append({"chave": nome, "status": "processado"})

    return {"bucket_origem": origem, "processados": processados}
