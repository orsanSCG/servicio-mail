import pytest
from celery import Celery

from servicio_mail import failed, worker


@pytest.fixture
def broker(monkeypatch):
    app = Celery('prueba', broker='memory://', set_as_current=False)
    monkeypatch.setattr(failed, 'app', app)
    requeued = []
    monkeypatch.setattr(worker.MailTask, 'apply_async', lambda self, **kw: requeued.append(kw))
    app.requeued = requeued
    return app


def test_sin_fallidos(broker, capsys):
    assert failed.main(['list']) == 0
    assert failed.main(['requeue']) == 0
    assert broker.requeued == []
    assert '0 correo(s)' in capsys.readouterr().out


def test_listar_no_los_saca_y_requeue_conserva_el_id(broker, capsys):
    payload = {'source': 'analista', 'subject': 'Asunto'}
    broker.send_task('x', kwargs=payload, task_id='id-1', queue='emails-core-test-failed')
    assert failed.list_failed() == 1
    assert 'id-1 | analista | Asunto' in capsys.readouterr().out
    assert failed.requeue_failed() == 1
    assert broker.requeued == [{'kwargs': payload, 'task_id': 'id-1'}]
    assert failed.requeue_failed() == 0
