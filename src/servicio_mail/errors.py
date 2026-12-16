class PermanentMailError(Exception):
    """Reintentar no sirve. No hereda de OSError a propósito: Celery no la reintenta."""

    def __init__(self, message, mail_cause='documentos'):
        super().__init__(message)
        self.mail_cause = mail_cause
