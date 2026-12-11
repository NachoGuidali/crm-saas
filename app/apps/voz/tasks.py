import logging

from celery import shared_task
from django.core.cache import cache
from django.db import connection

logger = logging.getLogger('apps.voz')


@shared_task(name='voz.procesar_evento', bind=True, max_retries=3, default_retry_delay=20)
def procesar_evento(self, body):
    """Un evento de Vapi (estado o fin de llamada) del cliente que lo recibió."""
    from . import services
    try:
        llamada = services.procesar_evento(body)
    except Exception as e:  # noqa: BLE001 - se reintenta: el fin de una llamada no se puede perder
        logger.exception('Voz: error procesando un evento de Vapi')
        raise self.retry(exc=e)
    return f'llamada {llamada.pk}' if llamada else 'ignorado'


@shared_task(name='voz.discador')
def discador():
    """Cada minuto (beat la corre en cada cliente): llama a los contactos de las campañas activas."""
    from . import services
    if not services.habilitado():
        return 'deshabilitado'
    clave = f'voz_discador_{connection.schema_name}'
    if not cache.add(clave, 1, 300):
        return 'la vuelta anterior sigue corriendo'
    try:
        return f'{services.discador()} llamadas'
    finally:
        cache.delete(clave)
