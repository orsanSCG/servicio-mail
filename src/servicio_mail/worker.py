"""Worker de correos: entrega a Mailpit con reintentos. Se configura solo por entorno o .env.

    celery -A servicio_mail.worker worker -n mail@%h
"""
import logging
import os
import smtplib
import socket
from email.utils import parseaddr

import redis
from celery import Celery, Task
from decouple import AutoConfig
from django.conf import settings
from django.core.mail import EmailMultiAlternatives, get_connection

from .attachments import DocumentClient
from .constants import SAFE_KWARGS_REPR, TASK_NAME, failed_queue
from .errors import PermanentMailError

logger = logging.getLogger(__name__)
config = AutoConfig(search_path=os.getcwd())

BROKER_URL = config('MAIL_BROKER_URL')
QUEUE = config('MAIL_QUEUE')
ENVIRONMENT = config('MAIL_ENV')

# El backoff es exponencial con tope de 5 minutos y jitter (promedio 150 s): 600 son ~24 horas.
MAX_RETRIES = config('MAIL_MAX_RETRIES', 600, cast=int)
MAX_BACKOFF = 300
CONNECT_TIMEOUT = 5
MARK_TTL = 7 * 24 * 60 * 60
LOG_INTERVAL = 60
MAX_ATTACHMENTS_MB = config('MAIL_MAX_ATTACHMENTS_MB', 40, cast=int)
INTERNAL_API_DOC = config('INTERNAL_API_DOC', '')
DOCS_API_TOKEN = config('DOCS_API_TOKEN', '')

if not settings.configured:
    settings.configure(
        TIME_ZONE='America/Santiago',
        EMAIL_BACKEND='django.core.mail.backends.smtp.EmailBackend',
        EMAIL_HOST=config('EMAIL_HOST'),
        EMAIL_PORT=config('EMAIL_PORT', cast=int),
        EMAIL_HOST_USER=config('EMAIL_HOST_USER', ''),
        EMAIL_HOST_PASSWORD=config('EMAIL_HOST_PASSWORD', ''),
        EMAIL_USE_TLS=config('EMAIL_USE_TLS', False, cast=bool),
        EMAIL_USE_SSL=config('EMAIL_USE_SSL', False, cast=bool),
        # Mailpit entrega a SES antes de responder. Con un timeout corto se reintentaría (y
        # duplicaría) un correo que sí salió.
        EMAIL_TIMEOUT=config('EMAIL_TIMEOUT', 60, cast=int),
    )

SENTRY_DSN = config('SENTRY_DSN', '')
if SENTRY_DSN:
    import sentry_sdk
    from sentry_sdk.integrations.logging import LoggingIntegration

    sentry_sdk.init(
        dsn=SENTRY_DSN,
        integrations=[LoggingIntegration(level=logging.INFO, event_level=logging.ERROR)],
        default_integrations=False,
        # Sin esto Sentry adjunta variables locales, o sea el contenido de los correos.
        include_local_variables=False,
        environment=ENVIRONMENT,
        release=config('RELEASE', ''),
        server_name='mail-worker',
    )

app = Celery('servicio_mail_worker')
app.conf.update(
    # read/write explícitas: la variable de entorno CELERY_BROKER_URL pisa a broker_url.
    broker_url=BROKER_URL,
    broker_read_url=BROKER_URL,
    broker_write_url=BROKER_URL,
    broker_connection_retry_on_startup=True,
    # None: si Redis se cae, el worker espera a que vuelva en vez de terminar.
    broker_connection_max_retries=None,
    # Mayor que MAX_BACKOFF. También es lo que tarda en reentregarse lo que tenía un worker que
    # murió de golpe.
    broker_transport_options={'visibility_timeout': 60 * 60},
    task_default_queue=QUEUE,
    task_serializer='json',
    accept_content=['json'],
    task_ignore_result=True,
    worker_prefetch_multiplier=1,
    worker_concurrency=config('MAIL_CONCURRENCY', 2, cast=int),
    timezone='America/Santiago',
)

try:
    from servicio_logger import get_logging_config
    from servicio_logger.celery import setup_celery_logging
except ImportError:
    pass
else:
    setup_celery_logging(app, logging_config=get_logging_config(
        module='mail', component='worker', environment=ENVIRONMENT, release=config('RELEASE', ''),
        # LOG_LEVEL y LOG_FORMAT pueden venir en el .env, que no llega a os.environ.
        level=config('LOG_LEVEL', ''), fmt=config('LOG_FORMAT', ''),
    ))

_redis = redis.Redis.from_url(BROKER_URL, socket_connect_timeout=2, socket_timeout=5)


def _sent_key(mail_id):
    return f'mail:sent:{mail_id}'


def _delay_key(mail_id):
    return f'mail:delay:{mail_id}'


def _already_sent(mail_id):
    try:
        return bool(_redis.exists(_sent_key(mail_id)))
    except redis.RedisError:
        logger.warning('No se pudo revisar si el correo ya se envió', extra={'mail_id': mail_id})
        return False


def _mark_sent(mail_id):
    # El correo ya salió: un error aquí no puede hacer fallar la tarea, porque se enviaría de nuevo.
    try:
        _redis.set(_sent_key(mail_id), 1, ex=MARK_TTL)
    except redis.RedisError:
        logger.warning('No se pudo marcar el correo como enviado', extra={'mail_id': mail_id})


def _mark_delayed(mail_id, tag):
    try:
        _redis.sadd(_delay_key(mail_id), tag)
        _redis.expire(_delay_key(mail_id), MARK_TTL)
    except redis.RedisError:
        pass


def _should_log(cause):
    """Un aviso por minuto y causa: suficiente para la alerta, sin inundar los logs en una caída."""
    try:
        return bool(_redis.set(f'mail:log:{cause}', 1, nx=True, ex=LOG_INTERVAL))
    except redis.RedisError:
        return True


def _delay_tags(mail_id):
    try:
        return sorted(tag.decode() for tag in _redis.smembers(_delay_key(mail_id)))
    except redis.RedisError:
        return []


def _build_message(mail_id, payload, connection):
    domain = parseaddr(payload['from_email'])[1].rpartition('@')[2] or 'localhost'
    headers = {
        **payload['headers'],
        # Mailpit convierte X-Tags en etiquetas.
        'X-Tags': ', '.join([ENVIRONMENT, payload['source'], *_delay_tags(mail_id)]),
        'Message-ID': f'<{mail_id}@{domain}>',
    }
    documents = DocumentClient(INTERNAL_API_DOC, DOCS_API_TOKEN, MAX_ATTACHMENTS_MB * 1024 * 1024)
    message = EmailMultiAlternatives(
        subject=payload['subject'],
        body=payload['body'],
        from_email=payload['from_email'],
        to=payload['recipient_list'],
        cc=payload['cc'],
        bcc=payload['bcc'],
        reply_to=payload['reply_to'],
        headers=headers,
        connection=connection,
        attachments=[documents.fetch(reference) for reference in payload['attachments']],
    )
    message.content_subtype = payload['content_subtype']
    if payload['html_message'] is not None:
        message.attach_alternative(payload['html_message'], 'text/html')
    return message


def _is_permanent(exc):
    if isinstance(exc, (
        smtplib.SMTPAuthenticationError,
        smtplib.SMTPRecipientsRefused,
        smtplib.SMTPSenderRefused,
    )):
        return True
    return isinstance(exc, smtplib.SMTPResponseException) and 500 <= exc.smtp_code < 600


def _deliver(mail_id, payload):
    connection = get_connection()
    # Quién tiene la culpa si algo falla. Las alertas de Grafana usan estos nombres.
    cause = 'documentos'
    try:
        message = _build_message(mail_id, payload, connection)
        cause = 'mailpit'
        # Con UTILS apagada, conectar demoraría todo EMAIL_TIMEOUT y ocuparía el worker.
        socket.create_connection(
            (settings.EMAIL_HOST, settings.EMAIL_PORT), timeout=CONNECT_TIMEOUT
        ).close()
        connection.open()
        try:
            message.send()
        except (smtplib.SMTPResponseException, TimeoutError):
            # Mailpit está arriba: lo que falló o demoró es su entrega a SES.
            cause = 'ses'
            raise
        _mark_sent(mail_id)
    except OSError as exc:
        if _is_permanent(exc):
            raise PermanentMailError(f'{type(exc).__name__}: {exc}', cause) from exc
        exc.mail_cause = cause
        if cause != 'documentos':
            _mark_delayed(mail_id, f'{cause}-delayed')
        raise
    finally:
        try:
            connection.close()
        except OSError:
            pass


class MailTask(Task):

    def apply_async(self, *args, **options):
        # Los reintentos pasan por aquí; sin esto el correo completo quedaría en los logs.
        options.setdefault('argsrepr', '()')
        options.setdefault('kwargsrepr', SAFE_KWARGS_REPR)
        return super().apply_async(*args, **options)

    def on_retry(self, exc, task_id, args, kwargs, einfo):
        cause = getattr(exc, 'mail_cause', 'desconocida')
        if _should_log(cause):
            # De documentos interesa el código: un 401 es el token, un 500 es el servicio.
            status = getattr(getattr(exc, 'response', None), 'status_code', '')
            logger.warning(
                'Correo en espera por %s, se reintentará: %s', cause, f'{type(exc).__name__} {status}'.strip(),
                extra={
                    'cause': cause,
                    'mail_id': task_id,
                    'source': kwargs.get('source'),
                    'retries': self.request.retries,
                },
            )

    def on_failure(self, exc, task_id, args, kwargs, einfo):
        """Se agotaron los reintentos o el error es permanente: se aparta, no se pierde."""
        # El mensaje del error SMTP puede traer los destinatarios: de ese solo se registra el tipo.
        is_own = isinstance(exc, PermanentMailError) and not exc.__cause__
        detail = exc if is_own else type(exc.__cause__ or exc).__name__
        logger.error(
            'Correo no entregado, queda en %s: %s', failed_queue(QUEUE), detail,
            extra={
                'cause': getattr(exc, 'mail_cause', 'desconocida'),
                'mail_id': task_id,
                'source': kwargs.get('source'),
                'recipients': len(kwargs.get('recipient_list') or []),
                'retries': self.request.retries,
            },
        )
        self.apply_async(kwargs=kwargs, task_id=task_id, queue=failed_queue(QUEUE))


@app.task(
    name=TASK_NAME,
    bind=True,
    base=MailTask,
    autoretry_for=(OSError,),
    max_retries=MAX_RETRIES,
    retry_backoff=True,
    retry_backoff_max=MAX_BACKOFF,
    retry_jitter=True,
    acks_late=True,
    reject_on_worker_lost=True,
    rate_limit=config('MAIL_RATE_LIMIT', '5/s'),
)
def send_mail_task(self, **payload):
    if _already_sent(self.request.id):
        logger.info('Correo ya enviado, se omite', extra={'mail_id': self.request.id})
        return
    _deliver(self.request.id, payload)
