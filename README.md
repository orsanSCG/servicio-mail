# servicio-mail

Cola de correos compartida. Los módulos encolan sus correos y un worker los entrega a Mailpit con
reintentos, para no perderlos si la máquina UTILS o SES se caen.

```
módulo -> cola emails-core-<ambiente> (Redis) -> mail-worker -> Mailpit (UTILS) -> SES
```

El repo tiene las dos partes:

- **Productor** (`servicio_mail.send_mail`, `EmailMessage`, `EmailMultiAlternatives`): se instala con
  pip en cada módulo y reemplaza a `django.core.mail`.
- **Worker** (`servicio_mail.worker`): un contenedor por ambiente. No usa base de datos y es el único
  que conoce las credenciales de Mailpit.

## Usarlo en un módulo

En `requirements.txt` (las dos primeras solo si el módulo no usa Celery todavía):

```
celery[redis]==5.4.0
kombu==5.4.2
git+https://github.com/orsanSCG/servicio-mail.git@main#egg=servicio_mail
```

En los settings:

```python
MAIL_USE_QUEUE = config('MAIL_USE_QUEUE', False, cast=bool)
MAIL_SOURCE = 'mi-modulo'
if MAIL_USE_QUEUE:
    MAIL_BROKER_URL = config('MAIL_BROKER_URL')
    MAIL_QUEUE = config('MAIL_QUEUE')
```

Y cambiar el import: `from servicio_mail import send_mail`.

Qué cambia para quien llama:

- Con `MAIL_USE_QUEUE=False` todo funciona igual que con Django. Sirve para volver atrás al instante.
- El valor de retorno es la cantidad de correos **encolados**, no enviados.
- `fail_silently` se refiere a encolar. Dentro de una transacción se encola al confirmarla, y si en
  ese momento falla se registra un ERROR en vez de lanzar la excepción.
- `auth_user`, `auth_password` y `connection` no se admiten.

### Adjuntos

Por la cola viaja solo la referencia al archivo, que tiene que estar guardado en el servicio de
documentos. El worker lo baja antes de enviar:

```python
from servicio_mail import DocumentContent

email.attach('a.pdf', DocumentContent(contenido, storable_id=documento_id), 'application/pdf')
email.attach('a.zip', DocumentContent(zip, zip_of=[1, 2]), 'application/zip')
```

Un correo con algún adjunto sin `DocumentContent` (por ejemplo, un Excel generado en el momento)
**sale directo**, sin pasar por la cola ni reintentarse. Lleva las mismas etiquetas `<ambiente>` y
`<módulo>`; el ambiente se toma del final de `MAIL_QUEUE`.

## Qué hace el worker

| Situación | Resultado |
|---|---|
| Mailpit o la red no responden | Reintenta por ~24 horas. Al llegar, el correo trae la etiqueta `mailpit-delayed` |
| SES falla (ver abajo) | Igual, con la etiqueta `ses-delayed` |
| Documentos no responde | Igual, sin etiqueta |
| Contraseña incorrecta, destinatario rechazado, adjunto inexistente u otro error 5xx | No reintenta: pasa a `emails-core-<ambiente>-failed` |
| Se agotan los reintentos | Pasa a `emails-core-<ambiente>-failed` |

Cada correo lleva además las etiquetas `<ambiente>` y `<módulo>`, para filtrar en Mailpit.

**Fallas de SES:** por defecto Mailpit responde "ok" aunque SES haya fallado, y el correo se pierde.
Para que el worker se entere, Mailpit necesita `MP_SMTP_RELAY_FWD_SMTP_ERRORS=true`. Afecta a todo lo
que pasa por ese Mailpit, así que conviene activarlo cuando todos los módulos ya usen la cola.

**Duplicados:** el worker recuerda por 7 días lo que envió. Solo podría duplicar un correo si muere
justo entre la respuesta de Mailpit y esa marca, o si Mailpit demora más que `EMAIL_TIMEOUT`.

## Revisar la cola

```bash
redis-cli -n <db> LLEN emails-core-prod          # por procesar
redis-cli -n <db> HLEN unacked                   # en proceso o esperando un reintento
redis-cli -n <db> LLEN emails-core-prod-failed   # requieren revisión
```

Durante una caída los correos esperan en `unacked`, así que hay que mirar ambos números.

Después de corregir la causa de un fallo, dentro del contenedor del worker:

```bash
python -m servicio_mail.failed list
python -m servicio_mail.failed requeue
```

## Alertas de Grafana

[grafana/alertas.json](grafana/alertas.json) trae cuatro reglas sobre los logs que llegan a Loki:

| Alerta | De dónde sale |
|---|---|
| Mailpit no responde | log del worker |
| SES no acepta los correos | log de Mailpit (`[relay] error`) o del worker |
| Correos no entregados | log del worker |
| No se pudo encolar un correo | log de los módulos |

Se importan (o actualizan) con un token de una cuenta de servicio con rol Editor:

```bash
GRAFANA_URL=https://<grafana> GRAFANA_TOKEN=<token> ./grafana/importar.sh
```

Si los logs no tienen la label `service`, indicar otro filtro con `LOKI_SELECTOR='container=~".+"'`.

## Desarrollo local

Con Mailpit corriendo en el puerto 1025:

```bash
docker compose up -d --build
```

Levanta el worker y un Redis en `redis://localhost:6390/5`. En el `.env` del módulo:

```
MAIL_USE_QUEUE=True
MAIL_BROKER_URL=redis://localhost:6390/5
MAIL_QUEUE=emails-core-local
```

Para probar adjuntos, el worker necesita además `INTERNAL_API_DOC` y `DOCS_API_TOKEN`, con los mismos
valores que usa workflow.

Tests: `pip install -e '.[test]' && pytest`.

## STG y PROD (Swarm)

Agregar al stack de la máquina:

```yaml
services:
  mail-worker:
    image: serviciostiorsan/mail-worker:${MAIL_WORKER_VERSION}
    environment:
      - RELEASE=${MAIL_WORKER_VERSION}
    stop_grace_period: 90s
    deploy:
      replicas: 1
    configs:
      - source: mail-env
        target: /src/.env
    networks:
      - orsan_default

configs:
  mail-env:
    file: .env.mail
```

`.env.mail`:

```
MAIL_BROKER_URL=redis://redis:6379/<db-libre>
MAIL_QUEUE=emails-core-stg
MAIL_ENV=stg
EMAIL_HOST=<host-mailpit>
EMAIL_PORT=1025
EMAIL_HOST_USER=<usuario-smtp>
EMAIL_HOST_PASSWORD=<password-smtp>
INTERNAL_API_DOC=<el mismo valor que usa workflow>
DOCS_API_TOKEN=<el mismo valor que usa workflow>
SENTRY_DSN=
```

En PROD, `emails-core-prod` y `prod`. No poner comentarios en la misma línea que un valor: pasarían a ser
parte de él. El healthcheck ya viene en la imagen.

`MAIL_BROKER_URL` debe apuntar a un número de DB que nadie más use (`redis-cli INFO keyspace` muestra
las que tienen datos; documentos usa la 0 y la 9).

### Recomendaciones para Redis (opcionales)

La cola funciona con el Redis tal como está. Cada correo en espera ocupa unos 17 KB (medido con
correos de 11 KB; los adjuntos viajan como referencia y casi no suman):

| Correos en espera | Memoria de Redis |
|---|---|
| 1.000 | 17 MB |
| 10.000 | ~170 MB |
| 50.000 | ~850 MB |

```bash
redis-cli INFO memory | grep -E 'used_memory_human|maxmemory_human'
```

| Cambio | Qué pasa sin él |
|---|---|
| Volumen y `--appendonly yes` | Si el contenedor se recrea, por ejemplo con `docker stack rm`, se pierden los correos en espera. **Es el más importante** |
| `--maxmemory 1gb` | Redis no tiene límite: en teoría podría ocupar toda la memoria de la máquina |
| `--maxmemory-policy noeviction` | Es el valor por defecto. Con `maxmemory`, otra política podría borrar correos en espera |
| Fijar la versión de la imagen | `redis:alpine` puede cambiar de versión mayor al actualizar |

```yaml
  redis:
    image: redis:<la versión que corre hoy>-alpine
    command: redis-server --appendonly yes --maxmemory 1gb --maxmemory-policy noeviction
    volumes:
      - redis-data:/data

volumes:
  redis-data:
```

- Al llegar a `maxmemory`, Redis rechaza los correos nuevos (quedan en el log como `No se pudo
  encolar un correo`) y conserva los que ya tenía. Este Redis es compartido, así que los demás
  workers y el caché de documentos tampoco podrían escribir hasta que baje.
- Con el volumen también se conservan las tareas pendientes de los otros workers entre despliegues.
- Aplicar estos cambios recrea el contenedor una vez: hacerlo con las colas vacías.
