"""Validação estática do provisionador e da Lambda (sem Docker/AWS).

1. py_compile dos dois arquivos.
2. Conferência dos kwargs de cada chamada AWS contra o service model do botocore.
3. Teste do parser/handler da Lambda com um S3 falso.
4. Teste do provisionador com clientes SNS/SQS falsos (políticas, redrive, ESM).
"""

import importlib.util
import io
import json
import os
import sys
import types
from pathlib import Path

RAIZ = str(Path(__file__).resolve().parent.parent)
sys.path.insert(0, os.path.join(RAIZ, "lambda"))

falhas = []


def ok(condicao, descricao):
    print(("  OK   " if condicao else "  FALHA") + f" {descricao}")
    if not condicao:
        falhas.append(descricao)


# ---------------------------------------------------------------- py_compile
print("\n== 1. Compilação ==")
import py_compile

for arquivo in (
    os.path.join(RAIZ, "infra/localstack/init_aws.py"),
    os.path.join(RAIZ, "lambda/processar_imagem.py"),
):
    try:
        py_compile.compile(arquivo, doraise=True)
        ok(True, f"compila: {os.path.relpath(arquivo, RAIZ)}")
    except Exception as erro:  # noqa: BLE001
        ok(False, f"compila: {os.path.relpath(arquivo, RAIZ)} -> {erro}")

# ------------------------------------------------------- shapes do botocore
print("\n== 2. Formato das chamadas AWS (service model do botocore) ==")
from botocore.session import Session

sessao = Session()


def conferir_shape(shape, valor, caminho):
    """Valida `valor` contra o shape do botocore; devolve lista de problemas."""
    problemas = []
    nome = getattr(shape, "type_name", "?")
    if nome == "structure":
        if not isinstance(valor, dict):
            return [f"{caminho}: esperado dict, obtido {type(valor).__name__}"]
        for chave, item in valor.items():
            if chave not in shape.members:
                problemas.append(f"{caminho}.{chave}: membro inexistente na operação")
            else:
                problemas += conferir_shape(shape.members[chave], item, f"{caminho}.{chave}")
    elif nome == "list":
        if not isinstance(valor, (list, tuple)):
            return [f"{caminho}: esperado list, obtido {type(valor).__name__}"]
        for indice, item in enumerate(valor):
            problemas += conferir_shape(shape.member, item, f"{caminho}[{indice}]")
    elif nome == "map":
        if not isinstance(valor, dict):
            return [f"{caminho}: esperado dict, obtido {type(valor).__name__}"]
        for chave, item in valor.items():
            problemas += conferir_shape(shape.key, chave, f"{caminho}.chave")
            problemas += conferir_shape(shape.value, item, f"{caminho}[{chave}]")
    elif nome == "string":
        if not isinstance(valor, str):
            problemas.append(f"{caminho}: esperado str, obtido {type(valor).__name__}")
    elif nome == "integer":
        if not isinstance(valor, int) or isinstance(valor, bool):
            problemas.append(f"{caminho}: esperado int, obtido {type(valor).__name__}")
    elif nome == "boolean":
        if not isinstance(valor, bool):
            problemas.append(f"{caminho}: esperado bool, obtido {type(valor).__name__}")
    return problemas


CHAMADAS = [
    ("s3", "CreateBucket", {"Bucket": "central-arquivos-originais"}),
    ("s3", "HeadBucket", {"Bucket": "central-arquivos-originais"}),
    (
        "s3",
        "PutBucketNotificationConfiguration",
        {
            "Bucket": "central-arquivos-originais",
            "NotificationConfiguration": {
                "TopicConfigurations": [
                    {"TopicArn": "arn:aws:sns:us-east-1:000000000000:imagens-enviadas",
                     "Events": ["s3:ObjectCreated:*"]}
                ]
            },
        },
    ),
    ("s3", "GetObject", {"Bucket": "b", "Key": "k"}),
    ("s3", "UploadFileobj", {}),  # client method, não operação do modelo
    ("sns", "CreateTopic", {"Name": "imagens-enviadas"}),
    ("sns", "SetTopicAttributes", {
        "TopicArn": "arn:aws:sns:us-east-1:000000000000:imagens-enviadas",
        "AttributeName": "Policy",
        "AttributeValue": "{}",
    }),
    ("sns", "Subscribe", {
        "TopicArn": "arn:aws:sns:us-east-1:000000000000:imagens-enviadas",
        "Protocol": "sqs",
        "Endpoint": "arn:aws:sqs:us-east-1:000000000000:fila-processamento",
        "Attributes": {"RawMessageDelivery": "false"},
    }),
    ("sns", "ListTopics", {}),
    ("sns", "ListSubscriptions", {}),
    ("sqs", "CreateQueue", {"QueueName": "fila-processamento"}),
    ("sqs", "GetQueueUrl", {"QueueName": "fila-processamento"}),
    ("sqs", "SetQueueAttributes", {
        "QueueUrl": "http://localhost:4566/000000000000/fila-processamento",
        "Attributes": {"VisibilityTimeout": "120", "RedrivePolicy": "{}", "Policy": "{}"},
    }),
    ("sqs", "GetQueueAttributes", {
        "QueueUrl": "http://localhost:4566/000000000000/fila-processamento",
        "AttributeNames": ["QueueArn", "VisibilityTimeout", "RedrivePolicy",
                           "Policy", "ApproximateNumberOfMessages"],
    }),
    ("sqs", "ListQueues", {"QueueNamePrefix": "fila"}),
    ("lambda", "GetFunction", {"FunctionName": "processar-imagem"}),
    ("lambda", "CreateFunction", {
        "FunctionName": "processar-imagem", "Runtime": "python3.12",
        "Role": "arn:aws:iam::000000000000:role/lambda-role",
        "Handler": "processar_imagem.handler", "Timeout": 60, "MemorySize": 512,
        "Environment": {"Variables": {"AWS_ENDPOINT_URL": "http://localstack:4566"}},
        "Code": {"ZipFile": b"zip"},
    }),
    ("lambda", "UpdateFunctionCode", {"FunctionName": "processar-imagem", "ZipFile": b"zip"}),
    ("lambda", "UpdateFunctionConfiguration", {
        "FunctionName": "processar-imagem", "Runtime": "python3.12",
        "Role": "arn:aws:iam::000000000000:role/lambda-role",
        "Handler": "processar_imagem.handler", "Timeout": 60, "MemorySize": 512,
        "Environment": {"Variables": {}},
    }),
    ("lambda", "ListEventSourceMappings", {
        "EventSourceArn": "arn:aws:sqs:us-east-1:000000000000:fila-processamento",
        "FunctionName": "processar-imagem",
    }),
    ("lambda", "CreateEventSourceMapping", {
        "EventSourceArn": "arn:aws:sqs:us-east-1:000000000000:fila-processamento",
        "FunctionName": "processar-imagem",
        "Enabled": True,
    }),
    ("lambda", "GetEventSourceMapping", {"UUID": "00000000-0000-0000-0000-000000000000"}),
    ("lambda", "AddPermission", {
        "FunctionName": "processar-imagem", "StatementId": "x",
        "Action": "lambda:InvokeFunction", "Principal": "s3.amazonaws.com",
        "SourceArn": "arn:aws:s3:::central-arquivos-originais",
    }),
]

for servico, operacao, kwargs in CHAMADAS:
    if not kwargs and operacao == "UploadFileobj":
        continue
    modelo = sessao.get_service_model(servico)
    entrada = modelo.operation_model(operacao).input_shape
    problemas = conferir_shape(entrada, kwargs, operacao)
    ok(not problemas, f"{servico}.{operacao}" + (f" -> {problemas}" if problemas else ""))

# Operações que o provisionador deve ter deixado de usar.
# As checagens ignoram comentários: valem só o que está em código.
origem = open(os.path.join(RAIZ, "infra/localstack/init_aws.py"), encoding="utf-8").read()
codigo_sem_comentarios = "\n".join(
    linha.split("#", 1)[0]
    for linha in origem.split("\n")
    if not linha.lstrip().startswith("#")
)
ok("add_permission(" not in codigo_sem_comentarios,
   "init_aws.py não chama mais add_permission")
ok('"LambdaFunctionConfigurations":' not in codigo_sem_comentarios,
   "gatilho direto S3->Lambda removido")
ok('"TopicConfigurations":' in codigo_sem_comentarios,
   "notificação do S3 usa TopicConfigurations")
ok("SERVICES: s3,dynamodb,lambda,sqs,sns"
   in open(os.path.join(RAIZ, "docker-compose.yml"), encoding="utf-8").read(),
   "docker-compose habilita sqs e sns")

# ------------------------------------------------ Lambda: parser e handler
print("\n== 3. Lambda: parser e handler ==")
spec = importlib.util.spec_from_file_location(
    "processar_imagem", os.path.join(RAIZ, "lambda/processar_imagem.py")
)
pi = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pi)

CHAVE = "arquivos/foto.png"
BUCKET = "central-arquivos-originais"
evento_s3 = {"Records": [{"s3": {"bucket": {"name": BUCKET},
                                 "object": {"key": CHAVE}}}]}
envelope_sns = {"Type": "Notification", "Message": json.dumps(evento_s3)}

formatos = {
    "SQS com envelope SNS": {"Records": [{"body": json.dumps(envelope_sns)}]},
    "SQS com entrega crua": {"Records": [{"body": json.dumps(evento_s3)}]},
    "SNS direto": {"Records": [{"Sns": {"Message": json.dumps(evento_s3)}}]},
    "S3 direto": evento_s3,
}
for descricao, evento in formatos.items():
    registros = pi.registros_s3(evento)
    ok(len(registros) == 1 and registros[0]["s3"]["object"]["key"] == CHAVE,
       f"parser entende {descricao}")

# Formatos que devem ser ignorados sem derrubar a execução.
casos_ignorados = {
    "body que não é JSON": {"Records": [{"body": "lixo"}]},
    "Message que não é JSON": {"Records": [{"body": json.dumps({"Message": "lixo"})}]},
    "registro sem campos conhecidos": {"Records": [{"foo": "bar"}]},
    "evento sem Records": {},
}
for descricao, evento in casos_ignorados.items():
    try:
        registros = pi.registros_s3(evento)
        ok(registros == [], f"ignora {descricao}")
    except Exception as erro:  # noqa: BLE001
        ok(False, f"ignora {descricao} -> {erro}")

# N records no mesmo lote do SQS.
lote = {"Records": [{"body": json.dumps(envelope_sns)},
                    {"body": json.dumps({"Message": json.dumps(evento_s3)})}]}
ok(len(pi.registros_s3(lote)) == 2, "processa lote com duas mensagens na fila")


class FakeS3:
    """S3 em memória: get_object devolve bytes pré-definidos, upload_fileobj grava."""

    def __init__(self, conteudo, ausente=False):
        self.conteudo = conteudo
        self.ausente = ausente
        self.envios = []

    def get_object(self, Bucket, Key):
        if self.ausente:
            from botocore.exceptions import ClientError
            raise ClientError({"Error": {"Code": "NoSuchKey", "Message": "x"}}, "GetObject")
        return {"Body": io.BytesIO(self.conteudo)}

    def upload_fileobj(self, arquivo, bucket, chave, ExtraArgs=None):
        self.envios.append((bucket, chave, arquivo.read(), ExtraArgs))


def rodar(fake, evento):
    pi.boto3 = types.SimpleNamespace(client=lambda *a, **k: fake)
    os.environ.update({
        "AWS_ENDPOINT_URL": "http://localhost:4566",
        "S3_BUCKET_ORIGINAIS": BUCKET,
        "S3_BUCKET_PROCESSADOS": "central-arquivos-processados",
    })
    return pi.handler(evento, None)


# Imagem real de 800x600.
buf = io.BytesIO()
from PIL import Image

Image.new("RGB", (800, 600), (20, 40, 60)).save(buf, format="PNG")

fake = FakeS3(buf.getvalue())
resultado = rodar(fake, formatos["SQS com envelope SNS"])
ok(resultado["processados"] == [{"chave": "arquivos/foto_miniatura.jpg",
                                 "status": "processado"}],
   "processa imagem e devolve a miniatura")
ok(len(fake.envios) == 1 and fake.envios[0][0] == "central-arquivos-processados"
   and fake.envios[0][1] == "arquivos/foto_miniatura.jpg",
   "miniatura enviada para o bucket processado")
ok(fake.envios[0][3] == {"ContentType": "image/jpeg"}, "ContentType da miniatura é image/jpeg")

miniatura = Image.open(io.BytesIO(fake.envios[0][2]))
ok(max(miniatura.size) <= 300, f"miniatura reduzida ({miniatura.size[0]}x{miniatura.size[1]})")

# Arquivo que não é imagem: consome a mensagem sem gerar miniatura.
fake_pdf = FakeS3(b"%PDF-1.4 nao sou imagem")
resultado = rodar(fake_pdf, evento_s3)
ok(resultado["processados"] == [{"chave": CHAVE, "status": "ignorado"}]
   and fake_pdf.envios == [], "não-imagem é ignorada sem upload")

# Objeto excluído antes do consumo: não deve reentregar a mensagem.
fake_ausente = FakeS3(b"", ausente=True)
resultado = rodar(fake_ausente, evento_s3)
ok(resultado["processados"] == [{"chave": CHAVE, "status": "ignorado"}],
   "objeto já removido é ignorado (não gera retry/DLQ)")

# Falha real no S3: o erro precisa ser propagado para a fila reentregar.
class FakeS3Quebrado(FakeS3):
    def get_object(self, Bucket, Key):
        from botocore.exceptions import ClientError
        raise ClientError({"Error": {"Code": "AccessDenied", "Message": "x"}}, "GetObject")


try:
    rodar(FakeS3Quebrado(b""), evento_s3)
    ok(False, "erro real do S3 é propagado para retry/DLQ")
except Exception:  # noqa: BLE001
    ok(True, "erro real do S3 é propagado para retry/DLQ")

# ------------------------------------- provisionador: SNS/SQS com falsos
print("\n== 4. Provisionador: filas, tópico e mapeamento ==")
spec = importlib.util.spec_from_file_location(
    "init_aws", os.path.join(RAIZ, "infra/localstack/init_aws.py")
)
init = importlib.util.module_from_spec(spec)
spec.loader.exec_module(init)


class FakeSQS:
    def __init__(self):
        self.filas = {}
        self.atributos = {}
        self.chamadas = []

    def get_queue_url(self, QueueName):
        if QueueName not in self.filas:
            from botocore.exceptions import ClientError
            raise ClientError({"Error": {"Code": "AWS.SimpleQueueService.NonExistentQueue",
                                         "Message": "x"}}, "GetQueueUrl")
        return {"QueueUrl": self.filas[QueueName]}

    def create_queue(self, QueueName, Attributes=None):
        url = f"http://localhost:4566/000000000000/{QueueName}"
        self.filas[QueueName] = url
        if Attributes:
            self.atributos[url] = dict(Attributes)
        return {"QueueUrl": url}

    def set_queue_attributes(self, QueueUrl, Attributes):
        self.atributos.setdefault(QueueUrl, {}).update(Attributes)
        self.chamadas.append(("set_queue_attributes", QueueUrl, dict(Attributes)))

    def get_queue_attributes(self, QueueUrl, AttributeNames):
        nome = QueueUrl.rsplit("/", 1)[-1]
        atributos = dict(self.atributos.get(QueueUrl, {}))
        atributos["QueueArn"] = f"arn:aws:sqs:us-east-1:000000000000:{nome}"
        return {"Attributes": {chave: atributos[chave]
                               for chave in AttributeNames if chave in atributos}}


class FakeSNS:
    def __init__(self):
        self.politicas = {}
        self.inscricoes = []
        self.topico = "arn:aws:sns:us-east-1:000000000000:imagens-enviadas"

    def create_topic(self, Name):
        return {"TopicArn": f"arn:aws:sns:us-east-1:000000000000:{Name}"}

    def set_topic_attributes(self, TopicArn, AttributeName, AttributeValue):
        if AttributeName == "Policy":
            self.politicas[TopicArn] = AttributeValue

    def subscribe(self, TopicArn, Protocol, Endpoint, Attributes=None):
        self.inscricoes.append((TopicArn, Protocol, Endpoint, Attributes))
        return {"SubscriptionArn": f"{TopicArn}:abc123"}


sqs = FakeSQS()
sns = FakeSNS()

url_dlq = init.garantir_fila(sqs, init.FILA_DLQ)
url_fila, arn_fila = init.garantir_filas(sqs)
ok(url_fila.endswith("/" + init.FILA), "fila principal criada")
ok(sqs.filas.get(init.FILA_DLQ) is not None, "DLQ criada")

atributos = sqs.atributos[url_fila]
redrive = json.loads(atributos["RedrivePolicy"])
ok(redrive["maxReceiveCount"] == init.MAXIMO_TENTATIVAS == "3",
   "RedrivePolicy aponta para a DLQ com 3 tentativas")
ok(redrive["deadLetterTargetArn"].endswith(":" + init.FILA_DLQ),
   "deadLetterTargetArn é a DLQ")
ok(atributos["VisibilityTimeout"] == "120",
   "VisibilityTimeout da fila principal é 120s")

# Idempotência: rodar de novo não duplica nem perde configuração.
init.garantir_filas(sqs)
ok(json.loads(sqs.atributos[url_fila]["RedrivePolicy"])["maxReceiveCount"] == "3",
   "segunda execução reaplica a RedrivePolicy")

topico_arn = init.garantir_topico(sns)
politica_topico = json.loads(sns.politicas[topico_arn])
declaracao = politica_topico["Statement"][0]
ok(declaracao["Principal"] == {"Service": "s3.amazonaws.com"}
   and declaracao["Action"] == "sns:Publish"
   and declaracao["Condition"]["ArnEquals"]["aws:SourceArn"].endswith(":" + init.ORIGINAIS),
   "política do tópico permite a S3 publicar no bucket original")

assinatura = init.conectar_topico_a_fila(sns, sqs, topico_arn, url_fila, arn_fila)
ok(assinatura.endswith(":abc123"), "fila inscrita no tópico")
ok(sns.inscricoes[0][1] == "sqs" and sns.inscricoes[0][2] == arn_fila,
   "protocolo sqs com a ARN da fila")
ok(sns.inscricoes[0][3] == {"RawMessageDelivery": "false"},
   "RawMessageDelivery explícito em false")
politica_fila = json.loads(sqs.atributos[url_fila]["Policy"])
declaracao = politica_fila["Statement"][0]
ok(declaracao["Principal"] == {"Service": "sns.amazonaws.com"}
   and declaracao["Action"] == "sqs:SendMessage"
   and declaracao["Resource"] == arn_fila
   and declaracao["Condition"]["ArnEquals"]["aws:SourceArn"] == topico_arn,
   "política da fila permite o SNS enviar mensagens")

# Event source mapping idempotente.
class FakeLambda:
    def __init__(self):
        self.mapeamentos = {}

    def list_event_source_mappings(self, EventSourceArn=None, FunctionName=None):
        itens = [{"UUID": uuid, "State": estado, "EventSourceArn": arn}
                 for uuid, (arn, estado) in self.mapeamentos.items()]
        if EventSourceArn:
            itens = [i for i in itens if i["EventSourceArn"] == EventSourceArn]
        return {"EventSourceMappings": itens}

    def create_event_source_mapping(self, EventSourceArn, FunctionName, Enabled=True):
        uuid = f"uuid-{len(self.mapeamentos) + 1}"
        self.mapeamentos[uuid] = (EventSourceArn, "Enabled")
        return {"UUID": uuid}

    def get_event_source_mapping(self, UUID):
        arn, estado = self.mapeamentos[UUID]
        return {"UUID": UUID, "State": estado, "EventSourceArn": arn}


lambda_client = FakeLambda()
mapeamento = init.ligar_fila_a_lambda(lambda_client, arn_fila)
ok(mapeamento["State"] == "Enabled", "mapeamento fila -> Lambda fica Enabled")
init.ligar_fila_a_lambda(lambda_client, arn_fila)
ok(len(lambda_client.mapeamentos) == 1, "segunda execução reutiliza o mapeamento")

# ---------------------------------------------------------------- resumo
print()
if falhas:
    print(f"FALHAS: {len(falhas)}")
    for item in falhas:
        print(f"  - {item}")
    sys.exit(1)
print("TODAS AS VERIFICAÇÕES PASSARAM")
