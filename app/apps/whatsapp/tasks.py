import logging

from celery import shared_task
from django.utils import timezone

logger = logging.getLogger('apps.whatsapp')


@shared_task(name='whatsapp.procesar_mensaje_entrante', bind=True, max_retries=5, default_retry_delay=10)
def procesar_mensaje_entrante_task(self, linea_id, data):
    from .models import LineaWhatsApp
    from .proveedores import MensajeEntrante
    from .services import procesar_mensaje_entrante
    linea = LineaWhatsApp.objects.filter(pk=linea_id).first()
    if linea is None:
        return
    try:
        procesar_mensaje_entrante(linea, MensajeEntrante.from_dict(data))
    except Exception as exc:
        logger.exception('Error procesando mensaje entrante %s: %s', data.get('wa_id'), exc)
        raise self.retry(exc=exc)


@shared_task(name='whatsapp.enviar_mensaje', bind=True, max_retries=4)
def enviar_mensaje_task(self, mensaje_id):
    from .models import Mensaje
    from .proveedores import ErrorProveedor, get_proveedor

    mensaje = Mensaje.objects.select_related('conversacion__linea', 'plantilla').filter(pk=mensaje_id).first()
    if mensaje is None or mensaje.status != Mensaje.STATUS_PENDIENTE or mensaje.wa_id:
        return  # idempotente: ya se envió o se canceló
    conv = mensaje.conversacion
    proveedor = get_proveedor(conv.linea)
    if self.request.retries and not mensaje.plantilla_id and not mensaje.media_url:
        # Reintento: el intento anterior pudo haber salido aunque dio error (timeout). Si ya está, no se duplica.
        ya = proveedor.buscar_enviado(conv.telefono, mensaje.contenido, mensaje.timestamp)
        if ya:
            Mensaje.objects.filter(pk=mensaje_id, status=Mensaje.STATUS_PENDIENTE).update(
                wa_id=ya, status=Mensaje.STATUS_ENVIADO, error='')
            logger.info('Mensaje %s ya había salido (%s): no se reenvía', mensaje_id, ya)
            return
    try:
        if mensaje.plantilla_id:
            wa_id = proveedor.enviar_plantilla(conv.telefono, mensaje.plantilla, mensaje.plantilla_valores or [])
        elif mensaje.media_url:
            wa_id = proveedor.enviar_media(conv.telefono, mensaje.media_url, mensaje.media_mime,
                                           mensaje.media_filename, mensaje.contenido)
        else:
            wa_id = proveedor.enviar_texto(conv.telefono, mensaje.contenido)
    except ErrorProveedor as exc:
        if exc.reintentable and self.request.retries < self.max_retries:
            Mensaje.objects.filter(pk=mensaje_id).update(error=f'Reintentando: {exc}'[:500])
            raise self.retry(exc=exc, countdown=30 * (2 ** self.request.retries))
        Mensaje.objects.filter(pk=mensaje_id).update(status=Mensaje.STATUS_FALLIDO, error=str(exc)[:1000])
        logger.warning('Mensaje %s falló: %s', mensaje_id, exc)
        return
    Mensaje.objects.filter(pk=mensaje_id, status=Mensaje.STATUS_PENDIENTE).update(
        wa_id=wa_id or '', status=Mensaje.STATUS_ENVIADO, error='')
    if mensaje.contenido and conv.contacto_id and mensaje.automatico:
        _registrar_actividad_automatica(mensaje)


def _registrar_actividad_automatica(mensaje):
    from apps.crm.models import Actividad
    from .services import oportunidad_de_chat
    contacto = mensaje.conversacion.contacto
    Actividad.objects.create(
        contacto=contacto, oportunidad=oportunidad_de_chat(mensaje.conversacion), tipo=Actividad.TIPO_WHATSAPP,
        texto=f'Mensaje automático enviado por {mensaje.conversacion.linea}:\n{mensaje.contenido[:500]}',
    )


@shared_task(name='whatsapp.actualizar_estado_lineas')
def actualizar_estado_lineas():
    from .models import LineaWhatsApp
    from .proveedores import get_proveedor
    for linea in LineaWhatsApp.objects.filter(activa=True):
        try:
            estado, detalle = get_proveedor(linea).consultar_estado()
        except Exception as e:  # pragma: no cover
            estado, detalle = LineaWhatsApp.ESTADO_ERROR, str(e)[:300]
        LineaWhatsApp.objects.filter(pk=linea.pk).update(estado=estado, estado_detalle=detalle,
                                                         estado_actualizado_at=timezone.now())
        from apps.agente.services import linea_cambio_estado
        linea_cambio_estado(linea, linea.estado, estado)


@shared_task(name='whatsapp.sincronizar_plantillas')
def sincronizar_plantillas():
    from .models import LineaWhatsApp
    from .proveedores import get_proveedor
    total = 0
    for linea in LineaWhatsApp.objects.filter(activa=True, proveedor=LineaWhatsApp.PROV_META).exclude(meta_waba_id=''):
        try:
            total += get_proveedor(linea).sincronizar_plantillas()
        except Exception as e:
            logger.warning('No se pudieron sincronizar plantillas de %s: %s', linea, e)
    return total


@shared_task(name='whatsapp.reenviar_a_n8n')
def reenviar_a_n8n(conv_pk, datos):
    """Reenvía un mensaje entrante al flujo de n8n de la línea (bot). n8n responde por /api/v1/whatsapp/enviar/."""
    import requests
    from core import tenancy
    from .models import Conversacion
    conv = Conversacion.objects.select_related('linea', 'contacto', 'agente').filter(pk=conv_pk).first()
    if conv is None or not conv.bot_activo:
        return
    url = (conv.linea.bot_n8n_url or '').strip()
    if not url:
        return
    base = tenancy.url_sitio()
    payload = {
        'event': 'message_received',
        'phone': datos.get('telefono', ''),
        'contact_name': datos.get('nombre', ''),
        'message': datos.get('contenido', ''),
        'message_type': datos.get('tipo', 'text'),
        'message_id': datos.get('wa_id', ''),
        'conversation_id': conv.pk,
        'linea_id': conv.linea_id,
        'timestamp': timezone.now().isoformat(),
        # Datos para que n8n le responda / opere sobre el CRM (la API key va como credencial en n8n):
        'crm_reply_url': f'{base}/api/v1/whatsapp/enviar/',
        'crm_bot_url': f'{base}/api/v1/whatsapp/bot/',
        'crm_handoff_url': f'{base}/api/v1/whatsapp/handoff/',
        'crm_lead_url': f'{base}/api/v1/leads/',
        'crm_contacto_url': f'{base}/api/v1/leads/',
    }
    try:
        requests.post(url, json=payload, timeout=10).raise_for_status()
        logger.info('Entrante reenviado a n8n (conv %s)', conv_pk)
    except Exception as e:
        logger.warning('Error reenviando a n8n conv %s: %s', conv_pk, e)


@shared_task(name='whatsapp.liberar_bot_n8n')
def liberar_bot_n8n(conv_pk):
    """Avisa a n8n que un agente reactivó el bot, para que retome la conversación de cero."""
    import requests
    from .models import Conversacion
    conv = Conversacion.objects.select_related('linea').filter(pk=conv_pk).first()
    if conv is None:
        return
    url = (conv.linea.bot_n8n_liberar_url or '').strip()
    if not url:
        return
    try:
        requests.post(url, json={'phone': conv.telefono.lstrip('+'), 'conversation_id': conv.pk},
                      timeout=10).raise_for_status()
        logger.info('Avisado liberar-bot a n8n (conv %s)', conv_pk)
    except Exception as e:
        logger.warning('Error avisando liberar-bot a n8n conv %s: %s', conv_pk, e)


@shared_task(name='whatsapp.reactivar_bots')
def reactivar_bots():
    """Cada 30 min (en cada cliente): chats tomados por una persona que llevan N días sin mensajes vuelven al bot."""
    from .services import reactivar_bots_inactivos
    return reactivar_bots_inactivos()
