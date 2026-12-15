class PermanentMailError(Exception):
    """Reintentar no sirve. No hereda de OSError a propósito: Celery no la reintenta."""
