"""Enganche del agente con el resto del CRM (entrantes de WhatsApp, automatizaciones)."""
import logging

from django.db import transaction

from core.tenancy import tiene_funcion

logger = logging.getLogger('apps.agente')

FUNCION = 'agente_ia'


def habilitado():
    return tiene_funcion(FUNCION)


# ── Qué agente corresponde ─────────────────────────────────────────────────

def agente_de_linea(linea):
    """El agente que atiende esa línea (None si no la atiende ninguno)."""
    if not linea.agente_ia_activo:
        return None
    from .models import ConfigAgente
    return linea.agente_ia if linea.agente_ia_id else ConfigAgente.unico()


def agente_de_embudo(embudo):
    """El agente que trabaja en ese embudo. Si hay uno solo, es ese aunque el embudo sea otro."""
    from .models import ConfigAgente
    return ConfigAgente.objects.filter(embudo=embudo).first() or ConfigAgente.unico()


def embudo_exclusivo(linea):
    """Con varios agentes, el embudo del que atiende la línea. None = una sola marca, no hay nada que separar."""
    from .models import ConfigAgente
    if linea is None or not linea.agente_ia_activo or not habilitado() or ConfigAgente.unico():
        return None
    agente = agente_de_linea(linea)
    return agente.embudo if agente else None


def oportunidad_de(contacto, linea):
    """
    La oportunidad activa que corresponde a un chat de esa línea. Si la persona está en los embudos de dos agentes,
    la del agente de la línea; nunca la de otro agente.
    """
    if contacto is None:
        return None
    from apps.crm.services import oportunidad_activa_de
    embudo = embudo_exclusivo(linea)
    if embudo is None:
        return oportunidad_activa_de(contacto)
    propia = oportunidad_activa_de(contacto, embudo)
    if propia:
        return propia
    from apps.crm.models import Oportunidad
    from .models import ConfigAgente
    ajenos = ConfigAgente.objects.exclude(embudo=None).values('embudo')
    return (Oportunidad.objects.filter(contacto=contacto, estado__in=Oportunidad.ESTADOS_ACTIVOS)
            .exclude(embudo__in=ajenos).order_by('-ultima_actividad_at').first())


def lineas_del_embudo(embudo):
    """Con varios agentes, las líneas que pueden escribirle a un lead de ese embudo (None = cualquiera)."""
    from .models import ConfigAgente
    if not habilitado() or ConfigAgente.unico():
        return None
    agente = ConfigAgente.objects.filter(embudo=embudo).first()
    return agente.lineas.filter(activa=True) if agente else None


def otro_agente_en_contacto(contacto, agente):
    """Otro agente que ya habla con esta persona: cada lead recibe mensajes de un solo número/marca."""
    from django.db.models import Q
    from apps.whatsapp.models import Conversacion
    conv = (Conversacion.objects.filter(contacto=contacto, linea__agente_ia__isnull=False)
            .exclude(linea__agente_ia=agente).filter(Q(bot_activo=True) | Q(ultimo_mensaje_at__isnull=False))
            .select_related('linea__agente_ia').first())
    return conv.linea.agente_ia if conv else None


def al_recibir(conv, mensaje):
    """Llamado al registrar un entrante. Programa la respuesta del agente (y la transcripción de audios)."""
    if not habilitado():
        return False
    from apps.whatsapp.models import Mensaje
    from .transcripcion import disponible
    from . import tasks
    msg_pk, conv_pk = mensaje.pk, conv.pk
    if mensaje.tipo == Mensaje.TIPO_AUDIO and disponible():
        transaction.on_commit(lambda: tasks.transcribir.delay(msg_pk))
    agente = agente_de_linea(conv.linea) if conv.bot_activo else None
    if agente is None or not agente.activo:
        return False  # con el agente apagado sigue el bot de n8n, si la línea lo tiene
    demora = agente.demora_segundos
    transaction.on_commit(lambda: tasks.atender.apply_async((conv_pk, msg_pk), countdown=demora))
    return True


def retomar_chat(conv):
    """Se reactivó el bot a mano: si el último mensaje es del lead (quedó sin respuesta), el agente le contesta."""
    if not habilitado():
        return False
    from apps.whatsapp.models import Mensaje
    agente = agente_de_linea(conv.linea)
    ultimo = conv.mensajes.order_by('-pk').first()
    if agente is None or not agente.activo or ultimo is None or ultimo.direccion != Mensaje.DIR_ENTRANTE:
        return False
    from . import tasks
    conv_pk, msg_pk = conv.pk, ultimo.pk
    transaction.on_commit(lambda: tasks.atender.apply_async((conv_pk, msg_pk), countdown=agente.demora_segundos))
    return True


def linea_cambio_estado(linea, anterior, nuevo):
    """
    Una línea que estaba conectada se cayó: se avisa y, si es del agente, entra la de reserva.
    Una línea que vuelve a conectarse reenvía los mensajes que fallaron mientras estuvo caída.
    """
    from apps.whatsapp.models import LineaWhatsApp as L
    if nuevo == L.ESTADO_CONECTADA and anterior != L.ESTADO_CONECTADA:
        from apps.whatsapp.services import reenviar_fallidos
        reenviar_fallidos(linea)  # volvió: lo que falló mientras estaba caída sale ahora
    if anterior == L.ESTADO_CONECTADA and nuevo in (L.ESTADO_DESCONECTADA, L.ESTADO_ERROR):
        from apps.avisos.models import EV_LINEA_CAIDA
        from apps.avisos.services import disparar
        disparar(EV_LINEA_CAIDA, linea=linea, motivo='Puede estar bloqueada o se cerró la sesión: revisá la conexión.')
    if anterior == L.ESTADO_CONECTADA and nuevo in (L.ESTADO_DESCONECTADA, L.ESTADO_ERROR) and habilitado():
        from .lineas import linea_caida
        linea.estado = nuevo
        return linea_caida(linea)
    return None


def iniciar_chat(oportunidad, objetivo='', destinatario_difusion=None, adjunto=None):
    """
    El agente le escribe primero a un lead (automatización o prospección). Elige la línea con cupo, abre el chat
    con el bot activo y encola el turno. Devuelve (ok, detalle, reintentar): reintentar=True si hoy no hay cupo
    en ninguna línea (se prueba mañana).
    """
    from apps.whatsapp import services as wa
    from apps.whatsapp.models import Conversacion
    from . import lineas, tasks
    if not habilitado():
        return False, 'El módulo Agente IA no está habilitado.', False
    agente = agente_de_embudo(oportunidad.embudo)
    if agente is None:
        return False, f'Ningún agente trabaja en el embudo "{oportunidad.embudo}".', False
    if not agente.activo:
        return False, f'El agente {agente} está apagado.', False
    contacto = oportunidad.contacto
    if not contacto.puede_recibir_mensajes:
        return False, 'El contacto no acepta mensajes.', False
    otro = otro_agente_en_contacto(contacto, agente)
    if otro is not None:
        return False, f'Ya está en contacto con el agente {otro}.', False
    linea = lineas.elegir_para_iniciar(contacto, agente)
    if linea is None:
        return False, 'Sin cupo hoy en las líneas del agente: se reintenta mañana.', True
    conv = wa.conversacion_para_contacto(contacto, linea)
    if not conv.bot_activo and conv.mensajes.exists():
        return False, 'Ese chat ya lo atiende una persona.', False
    lineas.reservar_inicio(linea)
    Conversacion.objects.filter(pk=conv.pk).update(bot_activo=True, bot_derivada=False)
    conv_pk = conv.pk
    adj = list(adjunto) if adjunto else None
    transaction.on_commit(lambda: tasks.atender_modo.delay(conv_pk, 'inicio', objetivo, destinatario_difusion, adj))
    return True, f'El agente le escribe desde {linea}.', False
