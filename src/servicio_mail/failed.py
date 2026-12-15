"""Correos que no se pudieron entregar.

    python -m servicio_mail.failed list      muestra cuáles son
    python -m servicio_mail.failed requeue   los devuelve a la cola para reintentarlos
"""
import sys

from kombu.exceptions import ChannelError
from kombu.simple import SimpleQueue

from .constants import failed_queue
from .worker import QUEUE, app, send_mail_task


def _messages(queue):
    try:
        size = queue.qsize()
    except ChannelError:
        return  # Redis borra las colas vacías
    # Solo los que había al empezar: lo que vuelva a fallar mientras tanto queda para otra pasada.
    for _ in range(size):
        yield queue.get(block=False)


def _open_queue(connection):
    return SimpleQueue(connection, failed_queue(QUEUE), accept=['json'])


def list_failed():
    with app.connection_for_read() as connection, _open_queue(connection) as queue:
        messages = list(_messages(queue))
        for message in messages:
            _, payload, _ = message.payload
            print(message.headers['id'], payload['source'], payload['subject'], sep=' | ')
        for message in messages:
            message.requeue()
    return len(messages)


def requeue_failed():
    count = 0
    with app.connection_for_write() as connection, _open_queue(connection) as queue:
        for message in _messages(queue):
            _, payload, _ = message.payload
            send_mail_task.apply_async(kwargs=payload, task_id=message.headers['id'])
            message.ack()
            count += 1
    return count


def main(argv):
    commands = {
        'list': (list_failed, 'en espera de revisión'),
        'requeue': (requeue_failed, 'devuelto(s) a la cola'),
    }
    if len(argv) != 1 or argv[0] not in commands:
        print(__doc__)
        return 2
    command, result = commands[argv[0]]
    print(f'{command()} correo(s) {result}')
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
