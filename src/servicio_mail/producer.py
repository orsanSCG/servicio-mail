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


def _source():
    return getattr(settings, 'MAIL_SOURCE', 'desconocido')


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


class DocumentContent(bytes):
    """Contenido de un adjunto que ya está guardado en el servicio de documentos.

    Con la cola activa viaja solo la referencia y el worker baja el archivo. Con la cola
    desactivada, o si no hay id, se comporta como los bytes que es y el correo sale directo::

        email.attach('a.pdf', DocumentContent(contenido, storable_id=7), 'application/pdf')
        email.attach('a.zip', DocumentContent(zip, zip_of=[7, 8]), 'application/zip')
    """

    def __new__(cls, content, storable_id=None, zip_of=None):
        self = super().__new__(cls, content)
        self.reference = {'zip_of': list(zip_of)} if zip_of else {'storable_id': storable_id} if storable_id else None
        return self


class _DocumentText(str):
    """Django convierte a str los adjuntos text/*; esto conserva la referencia."""


class _QueuedEmailMixin:

    def attach(self, filename=None, content=None, mimetype=None):
        super().attach(filename, content, mimetype)
        reference = getattr(content, 'reference', None)
        if reference:
            name, stored, mimetype = self.attachments[-1]
            if isinstance(stored, str):
                stored = _DocumentText(stored)
                stored.reference = reference
                self.attachments[-1] = type(self.attachments[-1])(name, stored, mimetype)

    def _references(self):
        """Los adjuntos como referencias a documentos, o None si alguno no se puede referenciar."""
        references = []
        for attachment in self.attachments:
            reference = getattr(attachment[1], 'reference', None) if isinstance(attachment, tuple) else None
            if not reference:
                return None
            references.append({**reference, 'filename': attachment[0], 'mimetype': attachment[2]})
        return references

    def _html_message(self):
        html = None
        for content, mimetype in getattr(self, 'alternatives', None) or []:
            if mimetype != 'text/html' or html is not None:
                raise ValueError('La cola de correos solo admite una alternativa text/html')
            html = str(content)
        return html

    def send(self, fail_silently=False):
        """Encola el correo. Retorna 1 si quedó encolado, 0 si no."""
        references = self._references()
        if not _queue_enabled():
            return super().send(fail_silently=fail_silently)
        if references is None:
            # Un archivo que no está en documentos no viaja por la cola: ese correo sale directo.
            # Las etiquetas las pone el worker, así que aquí se agregan las mismas.
            environment = settings.MAIL_QUEUE.rpartition('-')[2]
            self.extra_headers = {'X-Tags': f'{environment}, {_source()}', **self.extra_headers}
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
                'attachments': references,
                'source': _source(),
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
