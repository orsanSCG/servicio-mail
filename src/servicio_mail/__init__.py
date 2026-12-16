"""Cola de correos compartida entre los módulos. Ver README.md.

Los módulos usan ``send_mail``, ``EmailMessage`` y ``EmailMultiAlternatives`` de este paquete en
lugar de los de ``django.core.mail``, y ``DocumentContent`` para adjuntar archivos que ya están en
el servicio de documentos. El worker vive en ``servicio_mail.worker``.
"""
__version__ = '0.2.0'

__all__ = ['DocumentContent', 'EmailMessage', 'EmailMultiAlternatives', 'send_mail']


def __getattr__(name):
    # Import diferido: el worker importa el paquete antes de configurar Django.
    if name in __all__:
        from . import producer
        return getattr(producer, name)
    raise AttributeError(f'module {__name__!r} has no attribute {name!r}')
