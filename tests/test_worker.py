import io
import logging
import smtplib
import zipfile

import pytest
import requests

from servicio_mail import attachments, worker

MAIL_ID = 'id-1'


class FakeRedis:

    def __init__(self):
        self.data = {}

    def exists(self, key):
        return key in self.data

    def set(self, key, value, ex=None, nx=False):
        if nx and key in self.data:
            return None
        self.data[key] = value
        return True

    def sadd(self, key, value):
        self.data.setdefault(key, set()).add(value.encode())

    def expire(self, key, seconds):
        pass

    def smembers(self, key):
        return self.data.get(key, set())


class FakeConnection:
    """Hace de Mailpit: va lanzando `errors` y, cuando se acaban, acepta."""

    def __init__(self, errors=(), open_error=None, close_error=None):
        self.errors = list(errors)
        self.open_error = open_error
        self.close_error = close_error
        self.sent = []
        self.attempts = 0

    def open(self):
        self.attempts += 1
        if self.open_error:
            raise self.open_error

    def close(self):
        if self.close_error:
            raise self.close_error

    def send_messages(self, messages):
        if self.errors:
            raise self.errors.pop(0)
        self.sent += messages
        return len(messages)


@pytest.fixture
def parked(monkeypatch):
    result = []

    def apply_async(self, *args, **options):
        result.append(options)
    monkeypatch.setattr(worker.MailTask, 'apply_async', apply_async)
    return result


@pytest.fixture
def run(monkeypatch, parked):
    redis = FakeRedis()
    monkeypatch.setattr(worker, '_redis', redis)

    class Socket:
        def close(self):
            pass
    monkeypatch.setattr(worker.socket, 'create_connection', lambda *a, **k: Socket())

    def execute(connection, **payload):
        monkeypatch.setattr(worker, 'get_connection', lambda: connection)
        worker.send_mail_task.apply(task_id=MAIL_ID, kwargs={
            'subject': 'Asunto', 'body': 'Texto', 'from_email': 'ORSAN <noreply@orsan.test>',
            'recipient_list': ['a@x.cl'], 'cc': [], 'bcc': [], 'reply_to': [],
            'html_message': None, 'content_subtype': 'plain', 'headers': {}, 'attachments': [],
            'source': 'analista', **payload,
        })
    execute.redis = redis
    return execute


def test_entrega_con_etiquetas_y_message_id(run, parked):
    connection = FakeConnection()
    run(connection, html_message='<p>H</p>', reply_to=['r@x.cl'])
    message = connection.sent[0].message()
    assert message['X-Tags'] == 'test, analista'
    assert message['Message-ID'] == '<id-1@orsan.test>'
    assert message['Reply-To'] == 'r@x.cl'
    assert [p.get_content_type() for p in message.get_payload()] == ['text/plain', 'text/html']
    assert parked == []


def test_cuerpo_solo_html(run):
    connection = FakeConnection()
    run(connection, content_subtype='html', body='<p>B</p>')
    assert connection.sent[0].message().get_content_type() == 'text/html'


@pytest.mark.parametrize('connection, tag', [
    (FakeConnection([ConnectionResetError()]), 'mailpit-delayed'),
    (FakeConnection([smtplib.SMTPServerDisconnected()]), 'mailpit-delayed'),
    (FakeConnection([smtplib.SMTPDataError(451, b'relay')]), 'ses-delayed'),
    (FakeConnection([TimeoutError()]), 'ses-delayed'),
])
def test_error_temporal_se_reintenta_y_se_etiqueta(run, parked, connection, tag):
    run(connection)
    assert len(connection.sent) == 1
    assert connection.sent[0].message()['X-Tags'] == f'test, analista, {tag}'
    assert parked == []


@pytest.mark.parametrize('error', [
    smtplib.SMTPRecipientsRefused({'a@x.cl': (550, b'no')}),
    smtplib.SMTPSenderRefused(550, b'no', 'n@x.cl'),
    smtplib.SMTPDataError(554, b'rechazado'),
])
def test_error_permanente_no_se_reintenta_y_se_aparta(run, parked, caplog, error):
    connection = FakeConnection([error])
    run(connection, body='contenido privado')
    assert connection.attempts == 1
    assert connection.sent == []
    [options] = parked
    assert options['queue'] == 'emails-core-test-failed'
    assert options['task_id'] == MAIL_ID
    assert options['kwargs']['body'] == 'contenido privado'
    [record] = [r for r in caplog.records if r.name == 'servicio_mail.worker' and r.levelno == logging.ERROR]
    assert (record.mail_id, record.source, record.recipients) == (MAIL_ID, 'analista', 1)


@pytest.mark.parametrize('connection, cause', [
    (FakeConnection([ConnectionResetError(), ConnectionResetError()]), 'mailpit'),
    (FakeConnection([smtplib.SMTPDataError(451, b'relay')] * 2), 'ses'),
])
def test_avisa_la_causa_una_vez_por_minuto(run, caplog, connection, cause):
    run(connection)
    [record] = [r for r in caplog.records if r.name == 'servicio_mail.worker' and r.levelno == logging.WARNING]
    assert record.cause == cause
    assert f'en espera por {cause}' in record.getMessage()


@pytest.mark.parametrize('connection, cause', [
    (FakeConnection(open_error=smtplib.SMTPAuthenticationError(535, b'no')), 'mailpit'),
    (FakeConnection([smtplib.SMTPDataError(554, b'a@x.cl rechazado')]), 'ses'),
])
def test_el_fallo_definitivo_dice_la_causa_sin_destinatarios(run, parked, caplog, connection, cause):
    run(connection)
    [record] = [r for r in caplog.records if r.name == 'servicio_mail.worker' and r.levelno == logging.ERROR]
    assert record.cause == cause
    assert 'a@x.cl' not in record.getMessage()


def test_password_incorrecta_no_se_reintenta(run, parked):
    connection = FakeConnection(open_error=smtplib.SMTPAuthenticationError(535, b'no'))
    run(connection)
    assert connection.attempts == 1
    assert len(parked) == 1


def test_al_agotar_los_reintentos_se_aparta(run, parked):
    connection = FakeConnection(open_error=ConnectionRefusedError())
    run(connection)
    assert connection.attempts == worker.MAX_RETRIES + 1
    assert [o['queue'] for o in parked] == ['emails-core-test-failed']


def test_no_envia_dos_veces_el_mismo_correo(run):
    connection = FakeConnection()
    run(connection)
    run(connection)
    assert len(connection.sent) == 1


def test_error_al_cerrar_tras_enviar_no_duplica(run, parked):
    connection = FakeConnection(close_error=TimeoutError())
    run(connection)
    assert len(connection.sent) == 1
    assert parked == []


class FakeResponse:

    def __init__(self, content=b'', status_code=200, name='doc.pdf'):
        self.content = content
        self.status_code = status_code
        self.headers = {'Content-Disposition': f'attachment; filename="{name}"'}

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def iter_content(self, size):
        yield self.content

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(str(self.status_code), response=self)


@pytest.fixture
def documents(monkeypatch):
    responses = {}
    monkeypatch.setattr(worker, 'INTERNAL_API_DOC', 'http://docs/api/internal/v1')
    monkeypatch.setattr(worker, 'DOCS_API_TOKEN', 'token')

    def get(url, **kwargs):
        response = responses[url.removeprefix('http://docs/api/internal/v1/files/files/')]
        return response.pop(0) if isinstance(response, list) else response
    monkeypatch.setattr(attachments.requests, 'get', get)
    return responses


def test_adjunto_por_referencia_y_zip(run, documents):
    documents['1/download/'] = FakeResponse(b'uno')
    documents['2/download/'] = FakeResponse(b'dos')
    connection = FakeConnection()
    run(connection, attachments=[
        {'storable_id': 1, 'filename': 'f.pdf', 'mimetype': 'application/pdf'},
        {'zip_of': [1, 2], 'filename': 'f.zip'},
    ])
    pdf, zipped = connection.sent[0].attachments
    assert tuple(pdf) == ('f.pdf', b'uno', 'application/pdf')
    files = zipfile.ZipFile(io.BytesIO(zipped[1]))
    assert {n: files.read(n) for n in files.namelist()} == {'doc.pdf': b'uno', '2-doc.pdf': b'dos'}


def test_documentos_caido_se_reintenta(run, documents, parked, caplog):
    documents['1/download/'] = [FakeResponse(status_code=503), FakeResponse(b'uno')]
    connection = FakeConnection()
    run(connection, attachments=[{'storable_id': 1, 'filename': 'f', 'mimetype': 'text/plain'}])
    assert len(connection.sent) == 1
    assert connection.sent[0].message()['X-Tags'] == 'test, analista'
    assert 'en espera por documentos, se reintentará: HTTPError 503' in caplog.text
    assert parked == []


def test_sin_token_de_documentos_se_aparta_y_lo_dice(run, documents, parked, monkeypatch, caplog):
    monkeypatch.setattr(worker, 'DOCS_API_TOKEN', '')
    run(FakeConnection(), attachments=[{'storable_id': 1, 'filename': 'f', 'mimetype': 'text/plain'}])
    assert len(parked) == 1
    assert 'DOCS_API_TOKEN' in caplog.text


@pytest.mark.parametrize('response', [FakeResponse(status_code=404), FakeResponse(b'x' * 11)])
def test_adjunto_inexistente_o_muy_grande_se_aparta(run, documents, parked, monkeypatch, response):
    monkeypatch.setattr(worker, 'MAX_ATTACHMENTS_MB', 10 / 1024 / 1024)
    documents['1/download/'] = response
    connection = FakeConnection()
    run(connection, attachments=[{'storable_id': 1, 'filename': 'f', 'mimetype': 'text/plain'}])
    assert connection.sent == []
    assert len(parked) == 1
