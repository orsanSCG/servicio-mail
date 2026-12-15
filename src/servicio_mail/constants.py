TASK_NAME = 'mail.tasks.send_mail_task'

# Reemplaza a los argumentos en logs y eventos de Celery, que si no incluirían el correo completo.
SAFE_KWARGS_REPR = '<correo>'


def failed_queue(queue):
    """Cola donde quedan los correos que no se pudieron entregar. Nadie la consume."""
    return f'{queue}-failed'
