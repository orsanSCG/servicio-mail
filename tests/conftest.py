import os

# Se definen antes de importar el worker: ninguna prueba toca un Redis ni un SMTP real.
os.environ.update({
    'MAIL_BROKER_URL': 'redis://localhost:1/0',
    'MAIL_QUEUE': 'emails-core-test',
    'MAIL_ENV': 'test',
    'MAIL_MAX_RETRIES': '2',
    'EMAIL_HOST': 'localhost',
    'EMAIL_PORT': '1',
})


def pytest_configure():
    from django.conf import settings

    settings.configure(
        DATABASES={'default': {'ENGINE': 'django.db.backends.sqlite3', 'NAME': ':memory:'}},
        DEFAULT_FROM_EMAIL='noreply@orsan.test',
        EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend',
        EMAIL_HOST='localhost',
        EMAIL_PORT=1,
        MAIL_USE_QUEUE=True,
        MAIL_BROKER_URL='memory://',
        MAIL_QUEUE='emails-core-test',
        MAIL_SOURCE='modulo',
    )
    import django
    django.setup()
