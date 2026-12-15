import logging

import pytest
from django.core import mail
from django.db import transaction
from django.test import override_settings

from servicio_mail import EmailMessage, EmailMultiAlternatives, producer, send_mail
from servicio_mail.constants import TASK_NAME


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    monkeypatch.setattr(producer, '_app', None)
    mail.outbox = []


@pytest.fixture
def queued():
    """Vacía la cola y retorna lo que había, tal como lo recibiría el worker."""
    def read():
        result = []
        with producer._get_app().connection_for_write() as connection:
            queue = connection.SimpleQueue('emails-core-test')
            while queue.qsize():
                message = queue.get(block=False)
                message.ack()
                result.append((message.headers, message.payload[1]))
            queue.close()
        return result
    read()
    return read


@pytest.fixture
def broker_down(monkeypatch):
    def fail(*args, **kwargs):
        raise ConnectionError('sin broker')
    monkeypatch.setattr(producer, '_publish', fail)


def send(**kwargs):
    return send_mail('Asunto', 'Texto', None, ['a@x.cl', 'b@x.cl'], html_message='<p>H</p>', **kwargs)


def test_send_mail_encola_una_tarea_con_todo_el_contenido(queued):
    assert send() == 1
    [(headers, payload)] = queued()
    assert headers['task'] == TASK_NAME
    assert payload == {
        'subject': 'Asunto', 'body': 'Texto', 'from_email': 'noreply@orsan.test',
        'recipient_list': ['a@x.cl', 'b@x.cl'], 'cc': [], 'bcc': [], 'reply_to': [],
        'html_message': '<p>H</p>', 'content_subtype': 'plain', 'headers': {},
        'attachments': [], 'source': 'modulo',
    }
    assert 'Texto' not in str(headers)
    assert mail.outbox == []


def test_variable_de_entorno_de_celery_no_cambia_el_broker(monkeypatch, queued):
    monkeypatch.setenv('CELERY_BROKER_URL', 'redis://localhost:1/0')
    monkeypatch.setattr(producer, '_app', None)
    assert send() == 1
    assert len(queued()) == 1


def test_email_message_html_con_reply_to(queued):
    email = EmailMessage('A', '<p>B</p>', to=['a@x.cl'], reply_to=['r@x.cl'])
    email.content_subtype = 'html'
    email.send()
    [(_, payload)] = queued()
    assert (payload['content_subtype'], payload['reply_to']) == ('html', ['r@x.cl'])
    assert payload['html_message'] is None


def test_sin_destinatarios_no_encola(queued):
    assert send_mail('A', 'B', None, []) == 0
    assert queued() == []


def test_asunto_con_salto_de_linea_falla_al_encolar(queued):
    with pytest.raises(mail.BadHeaderError):
        send_mail('A\nBcc: x@x.cl', 'B', None, ['a@x.cl'], fail_silently=True)
    assert queued() == []


def test_broker_caido_respeta_fail_silently(broker_down, caplog):
    with pytest.raises(ConnectionError):
        send()
    assert send(fail_silently=True) == 0
    [record] = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert (record.source, record.recipients) == ('modulo', 2)


def test_se_encola_solo_al_confirmar_la_transaccion(queued):
    with transaction.atomic():
        send()
        assert queued() == []
    assert len(queued()) == 1


def test_rollback_no_encola(queued):
    with pytest.raises(RuntimeError):
        with transaction.atomic():
            send()
            raise RuntimeError
    assert queued() == []


def test_broker_caido_tras_confirmar_se_registra_y_no_lanza(broker_down, caplog):
    with transaction.atomic():
        send(fail_silently=False)
    assert any(r.levelno == logging.ERROR for r in caplog.records)


@override_settings(MAIL_USE_QUEUE=False)
def test_cola_desactivada_envia_directo(queued):
    assert send() == 1
    assert len(mail.outbox) == 1
    assert queued() == []


def test_con_adjuntos_envia_directo_por_ahora(queued):
    email = EmailMultiAlternatives('A', 'B', to=['a@x.cl'])
    email.attach('a.txt', 'contenido', 'text/plain')
    assert email.send() == 1
    assert len(mail.outbox) == 1
    assert queued() == []


@pytest.mark.parametrize('kwargs', [
    {'auth_user': 'u'}, {'auth_password': 'p'}, {'connection': object()},
])
def test_parametros_smtp_no_admitidos(kwargs):
    with pytest.raises(ValueError):
        send(**kwargs)
