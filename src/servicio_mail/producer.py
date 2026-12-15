"""Lado de los módulos: encola correos, nunca habla SMTP cuando la cola está activa.

Settings de Django que usa::

    MAIL_USE_QUEUE   False = se envía directo, igual que django.core.mail
    MAIL_BROKER_URL  Redis de la cola
    MAIL_QUEUE       emails-core-<ambiente>
    MAIL_SOURCE      nombre del módulo, para etiquetar el correo en Mailpit
"""
import logging
import uuid

from celery import Celery
from django.conf import settings
from django.core import mail
from django.db import transaction

from .constants import SAFE_KWARGS_REPR, TASK_NAME

logger = logging.getLogger(__name__)

# Si Redis no responde se desiste en pocos segundos: esto corre dentro de requests web.
# Sin max_retries, kombu reintenta la conexión para siempre.
_RETRY_POLICY = {'max_retries': 2, 'interval_start': 0, 'interval_step': 0.2, 'interval_max': 0.5}

_app = None


def _get_app():
    global _app
    if _app is None:
        # set_as_current=False: no reemplaza a la app de Celery que ya tenga el módulo.
        app = Celery('servicio_mail', set_as_current=False)
        app.conf.update(
            # write/read explícitas: la variable de entorno CELERY_BROKER_URL pisa a broker_url.
            broker_url=settings.MAIL_BROKER_URL,
            broker_write_url=settings.MAIL_BROKER_URL,
            broker_read_url=settings.MAIL_BROKER_URL,
            broker_connection_timeout=2,
            broker_transport_options={
                'socket_connect_timeout': 2,
                'socket_timeout': 5,
                **_RETRY_POLICY,
            },
            task_serializer='json',
            task_ignore_result=True,
        )
        _app = app
    return _app


def _queue_enabled():
    return getattr(settings, 'MAIL_USE_QUEUE', False)


def _publish(payload, mail_id):
    _get_app().send_task(
        TASK_NAME,
        kwargs=payload,
        task_id=mail_id,
        queue=settings.MAIL_QUEUE,
        retry=True,
        retry_policy=_RETRY_POLICY,
        ignore_result=True,
        argsrepr='()',
        kwargsrepr=SAFE_KWARGS_REPR,
    )


def _publish_or_log(payload, mail_id):
    try:
        _publish(payload, mail_id)
        return True
    except Exception:
        logger.exception(
            'No se pudo encolar un correo: se perdió',
            extra={
                'mail_id': mail_id,
                'source': payload['source'],
                'recipients': len(payload['recipient_list']),
            },
        )
        return False


def _enqueue(payload, fail_silently):
    mail_id = str(uuid.uuid4())
    if transaction.get_connection().in_atomic_block:
        # Si hay rollback no se envía. Un error al encolar ocurre con los datos ya guardados, así
        # que se registra y no se lanza: un 500 invitaría a repetir una operación que sí se hizo.
        transaction.on_commit(lambda: _publish_or_log(payload, mail_id))
        return 1
    if fail_silently:
        return int(_publish_or_log(payload, mail_id))
    _publish(payload, mail_id)
    return 1


class _QueuedEmailMixin:

    def _html_message(self):
        html = None
        for content, mimetype in getattr(self, 'alternatives', None) or []:
            if mimetype != 'text/html' or html is not None:
                raise ValueError('La cola de correos solo admite una alternativa text/html')
            html = str(content)
        return html

    def send(self, fail_silently=False):
        """Encola el correo. Retorna 1 si quedó encolado, 0 si no."""
        # Los adjuntos todavía no viajan por la cola: esos correos siguen saliendo directo.
        if not _queue_enabled() or self.attachments:
            return super().send(fail_silently=fail_silently)
        if self.connection is not None:
            raise ValueError('La cola de correos no admite "connection"')
        if not self.recipients():
            return 0

        subject = str(self.subject)
        if '\n' in subject or '\r' in subject:
            raise mail.BadHeaderError('El asunto no puede tener saltos de línea')

        return _enqueue(
            {
                'subject': subject,
                'body': str(self.body),
                'from_email': str(self.from_email),
                'recipient_list': [str(email) for email in self.to],
                'cc': [str(email) for email in self.cc],
                'bcc': [str(email) for email in self.bcc],
                'reply_to': [str(email) for email in self.reply_to],
                'html_message': self._html_message(),
                'content_subtype': self.content_subtype,
                'headers': {str(k): str(v) for k, v in self.extra_headers.items()},
                'attachments': [],
                'source': getattr(settings, 'MAIL_SOURCE', 'desconocido'),
            },
            fail_silently,
        )


class EmailMessage(_QueuedEmailMixin, mail.EmailMessage):
    pass


class EmailMultiAlternatives(_QueuedEmailMixin, mail.EmailMultiAlternatives):
    pass


def send_mail(
    subject,
    message,
    from_email,
    recipient_list,
    fail_silently=False,
    auth_user=None,
    auth_password=None,
    connection=None,
    html_message=None,
):
    """Igual que ``django.core.mail.send_mail``, pero encola si ``MAIL_USE_QUEUE`` está activo."""
    if not _queue_enabled():
        return mail.send_mail(
            subject,
            message,
            from_email,
            recipient_list,
            fail_silently=fail_silently,
            auth_user=auth_user,
            auth_password=auth_password,
            connection=connection,
            html_message=html_message,
        )
    if auth_user or auth_password or connection:
        raise ValueError('La cola de correos no admite auth_user, auth_password ni connection')

    email = EmailMultiAlternatives(subject, message, from_email, recipient_list)
    if html_message:
        email.attach_alternative(html_message, 'text/html')
    return email.send(fail_silently=fail_silently)
