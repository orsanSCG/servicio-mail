"""Baja del servicio de documentos los adjuntos, que en el mensaje viajan solo como referencia.

Referencias admitidas::

    {'storable_id': 1, 'filename': 'a.xlsx', 'mimetype': '...'}
    {'zip_of': [1, 2], 'filename': 'a.zip'}
"""
import io
import zipfile
from email.message import Message

import requests

from .errors import PermanentMailError

_TIMEOUT = (5, 60)
_CHUNK = 64 * 1024


class DocumentClient:

    def __init__(self, base_url, token, max_bytes):
        self.base_url = base_url
        self.token = token
        self.remaining = max_bytes

    def _download(self, storable_id):
        if not self.base_url or not self.token:
            raise PermanentMailError('Falta INTERNAL_API_DOC o DOCS_API_TOKEN para bajar adjuntos')
        with requests.get(
            f'{self.base_url}/files/files/{storable_id}/download/',
            # El endpoint interno exige un usuario además del token.
            headers={
                'Authorization': f'Token {self.token}',
                'X-Username': 'servicio-mail',
                'X-User-ID': '0',
            },
            timeout=_TIMEOUT,
            stream=True,
        ) as response:
            if response.status_code == 404:
                raise PermanentMailError(f'No existe el documento adjunto {storable_id}')
            # Las excepciones de requests heredan de OSError, así que se reintentan.
            response.raise_for_status()
            content = io.BytesIO()
            for chunk in response.iter_content(_CHUNK):
                self.remaining -= len(chunk)
                if self.remaining < 0:
                    raise PermanentMailError('Los adjuntos superan el tamaño máximo')
                content.write(chunk)
            header = Message()
            header['Content-Disposition'] = response.headers.get('Content-Disposition', '')
            return content.getvalue(), header.get_filename() or f'documento-{storable_id}'

    def _zip(self, storable_ids):
        result = io.BytesIO()
        names = set()
        with zipfile.ZipFile(result, mode='w', compression=zipfile.ZIP_DEFLATED) as zip_file:
            for storable_id in storable_ids:
                content, name = self._download(storable_id)
                if name in names:
                    name = f'{storable_id}-{name}'
                names.add(name)
                zip_file.writestr(name, content)
        return result.getvalue()

    def fetch(self, reference):
        """Retorna la tupla (nombre, contenido, mimetype) que espera Django."""
        if 'zip_of' in reference:
            return reference['filename'], self._zip(reference['zip_of']), 'application/zip'
        content, _ = self._download(reference['storable_id'])
        return reference['filename'], content, reference['mimetype']
