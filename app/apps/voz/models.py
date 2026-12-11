"""
Agente IA de voz (función extra 'agente_voz'): agentes telefónicos sobre Vapi que llaman (campañas, automatizaciones)
y atienden. Cada agente tiene un objetivo (ventas, auditoría, encuesta o libre) y un guion de preguntas; al terminar
cada llamada se guardan transcripción, grabación y datos extraídos en la ficha del contacto, y se mueve la etapa
según el resultado. Los números son de Vapi o de Anura (troncal SIP registrada en Vapi).
"""
import secrets
from datetime import time

from django.db import models
from django.utils import timezone

from core.cifrado import CampoCifrado


def _token():
    return secrets.token_urlsafe(24)


class ConfigVoz(models.Model):
    """Configuración única del módulo en cada cliente."""
    vapi_api_key = CampoCifrado(blank=True, verbose_name='API key privada de Vapi',
                                help_text='Opcional: la cuenta de Vapi propia de esta empresa (si el plan lo permite).')
    openai_api_key = CampoCifrado(blank=True, verbose_name='API key de OpenAI (respaldo)',
                                  help_text='Opcional: si Vapi no devuelve los datos de una llamada, se extraen con OpenAI.')
    webhook_token = models.CharField(max_length=64, default=_token, editable=False)
    presupuesto_diario = models.DecimalField(
        max_digits=8, decimal_places=2, default=30, verbose_name='Tope de gasto por día (US$)',
        help_text='Al llegar, no se hacen más llamadas salientes hasta el día siguiente. 0 = sin tope.')
    modelo_extraccion = models.CharField(max_length=40, default='gpt-4.1-mini', verbose_name='Modelo de respaldo',
                                         help_text='Modelo de OpenAI para extraer los datos si Vapi no los trae.')
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Configuración del agente de voz'

    def save(self, *args, **kwargs):
        self.pk = 1
        super().save(*args, **kwargs)

    @classmethod
    def get(cls):
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj


class NumeroVoz(models.Model):
    """Número desde el que llama (y en el que atiende) un agente. Siempre termina siendo un phone number de Vapi."""
    PROV_VAPI, PROV_ANURA = 'vapi', 'anura'
    PROVEEDORES = [(PROV_VAPI, 'Vapi (número comprado o importado en Vapi: Twilio, Vonage, Telnyx…)'),
                   (PROV_ANURA, 'Anura (troncal SIP de la central)')]
    FORMATO_E164, FORMATO_SIN_MAS, FORMATO_NACIONAL = 'e164', 'sin_mas', 'nacional'
    FORMATOS = [(FORMATO_E164, 'Internacional con + (+5491123456789)'),
                (FORMATO_SIN_MAS, 'Internacional sin + (5491123456789)'),
                (FORMATO_NACIONAL, 'Nacional (01123456789 / 011 15…)')]
    TRANSPORTES = [('udp', 'UDP'), ('tcp', 'TCP'), ('tls', 'TLS')]

    nombre = models.CharField(max_length=80, help_text='Ej.: "Línea ventas CABA".')
    numero = models.CharField(max_length=30, help_text='El número, como se muestra (ej. +54 11 5555-0000).')
    proveedor = models.CharField(max_length=10, choices=PROVEEDORES, default=PROV_VAPI)
    vapi_phone_number_id = models.CharField(max_length=80, blank=True, verbose_name='ID del número en Vapi')
    # Anura (troncal SIP): se registra en Vapi como credencial "byo-sip-trunk" + número "byo-phone-number"
    sip_host = models.CharField(max_length=200, blank=True, verbose_name='Servidor SIP de Anura',
                                help_text='El host o IP de la troncal que te da Anura.')
    sip_puerto = models.PositiveIntegerField(null=True, blank=True, default=5060, verbose_name='Puerto')
    sip_transporte = models.CharField(max_length=5, choices=TRANSPORTES, default='udp', verbose_name='Transporte')
    sip_usuario = models.CharField(max_length=120, blank=True, verbose_name='Usuario SIP')
    sip_password = CampoCifrado(blank=True, verbose_name='Contraseña SIP')
    vapi_credential_id = models.CharField(max_length=80, blank=True, editable=False)
    formato_marcado = models.CharField(max_length=10, choices=FORMATOS, default=FORMATO_E164,
                                       verbose_name='Cómo se marca el número del contacto',
                                       help_text='Con Anura suele ser nacional; con Vapi/Twilio, internacional con +.')
    activo = models.BooleanField(default=True)
    error = models.CharField(max_length=300, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['nombre']
        verbose_name = 'Número del agente de voz'
        verbose_name_plural = 'Números del agente de voz'

    def __str__(self):
        return f'{self.nombre} ({self.numero})'

    @property
    def listo(self):
        return self.activo and bool(self.vapi_phone_number_id)


OBJETIVOS = [
    ('ventas', 'Ventas: prospectar, calificar y pasar al vendedor'),
    ('auditoria', 'Auditoría / verificación de datos (ej. control de una venta o declaración)'),
    ('encuesta', 'Encuesta / satisfacción'),
    ('cobranza', 'Recordatorio / cobranza'),
    ('libre', 'Otro (lo definís en el objetivo)'),
]
RESULTADOS = [
    ('completada', 'Completó el guion'),
    ('interesado', 'Interesado: pasar a una persona'),
    ('parcial', 'Quedó a mitad'),
    ('no_interesado', 'No le interesa'),
    ('volver_a_llamar', 'Pidió que lo llamen en otro momento'),
    ('numero_equivocado', 'Número equivocado'),
    ('buzon', 'Contestador'),
]
TECNICOS = [
    ('', 'Habló'), ('buzon', 'Contestador'), ('ocupado', 'Ocupado'), ('no_contesta', 'No contesta'),
    ('sin_conversacion', 'Atendió pero no habló'), ('error', 'Error de la llamada'),
]


class AgenteVoz(models.Model):
    TRATO = [('vos', 'De vos (voseo rioplatense)'), ('usted', 'De usted')]
    INICIO = [('espera', 'Espera que la persona diga "hola" y saluda'), ('habla', 'Habla primero apenas atienden')]
    VOCES = [('11labs', 'ElevenLabs'), ('cartesia', 'Cartesia')]
    PACIENCIA = [('agil', 'Ágil (responde rápido)'), ('normal', 'Normal'), ('paciente', 'Paciente (espera más)')]
    INTERRUPCIONES = [('sensible', 'Se deja interrumpir fácil'), ('normal', 'Normal'),
                      ('tolerante', 'Tolerante (no corta por un "ajá")')]
    PROVEEDORES_LLM = [('openai', 'OpenAI'), ('anthropic', 'Anthropic'), ('google', 'Google')]
    FONDOS = [('office', 'Oficina'), ('off', 'Sin ruido de fondo')]

    activo = models.BooleanField(default=True, help_text='Apagado: no sale ninguna llamada de este agente.')
    nombre = models.CharField(max_length=80, verbose_name='Nombre interno', help_text='Ej.: "Auditoría de ventas".')
    objetivo_tipo = models.CharField(max_length=12, choices=OBJETIVOS, default='ventas', verbose_name='Para qué es')
    nombre_bot = models.CharField(max_length=40, default='Sofía', verbose_name='Nombre con el que se presenta')
    rol = models.CharField(max_length=60, default='asesora', verbose_name='Rol',
                           help_text='Ej.: asesora, auditora, del equipo de atención.')
    empresa = models.CharField(max_length=120, blank=True, verbose_name='Empresa que representa')
    tratamiento = models.CharField(max_length=6, choices=TRATO, default='vos')
    personalidad = models.TextField(blank=True, help_text='Cómo es: cálida, ejecutiva, paciente… (una o dos líneas).')
    objetivo = models.TextField(verbose_name='Objetivo de la llamada', blank=True,
                                help_text='Qué tiene que lograr en la llamada, en tus palabras.')
    info_adicional = models.TextField(blank=True, verbose_name='Información de referencia',
                                      help_text='Lo que el agente puede responder: planes, precios, requisitos, FAQ.')
    instrucciones_extra = models.TextField(blank=True, verbose_name='Instrucciones adicionales')
    prompt_personalizado = models.TextField(
        blank=True, verbose_name='Prompt propio (avanzado)',
        help_text='Si lo completás, reemplaza al prompt que se arma solo con todo lo de arriba y el guion.')

    saludo_saliente = models.CharField(
        max_length=300, verbose_name='Saludo al llamar',
        default='¡Hola{{ nombre_coma }}! Te habla {{nombre_bot}}, de {{empresa}}. ¿Cómo estás?',
        help_text='Variables: {{nombre}} {{primer_nombre}} {{nombre_coma}} {{nombre_bot}} {{empresa}} {{saludo_hora}} y '
                  'cualquier campo del contacto. [[texto]] se omite si alguna variable adentro está vacía.')
    saludo_entrante = models.CharField(max_length=300, verbose_name='Saludo al atender',
                                       default='¡Hola! Te habla {{nombre_bot}}, de {{empresa}}. ¿En qué te puedo ayudar?')
    inicio_saliente = models.CharField(max_length=6, choices=INICIO, default='espera',
                                       verbose_name='Al llamar')
    despedida = models.CharField(max_length=200, blank=True, verbose_name='Despedida final',
                                 help_text='Lo último que dice al cortar. Vacío = "¡Chau, que andes muy bien!".')
    mensaje_buzon = models.CharField(max_length=300, blank=True, verbose_name='Mensaje si atiende el contestador',
                                     help_text='Vacío = corta sin dejar mensaje.')

    voz_proveedor = models.CharField(max_length=10, choices=VOCES, default='11labs', verbose_name='Proveedor de voz')
    voz_id = models.CharField(max_length=80, verbose_name='ID de la voz', blank=True,
                              help_text='El ID de la voz en ElevenLabs o Cartesia (se prueba en Vapi → Voice Library).')
    voz_modelo = models.CharField(max_length=60, blank=True, verbose_name='Modelo de voz',
                                  help_text='Vacío = eleven_multilingual_v2 / sonic-3.6.')
    voz_velocidad = models.DecimalField(max_digits=3, decimal_places=2, default=1.05, verbose_name='Velocidad')
    voz_estabilidad = models.DecimalField(max_digits=3, decimal_places=2, default=0.5, verbose_name='Estabilidad')
    llm_proveedor = models.CharField(max_length=10, choices=PROVEEDORES_LLM, default='openai',
                                     verbose_name='Proveedor del modelo')
    modelo_llm = models.CharField(max_length=60, default='gpt-4.1', verbose_name='Modelo',
                                  help_text='Tal como lo nombra Vapi. Probado: gpt-4.1.')
    temperatura = models.DecimalField(max_digits=3, decimal_places=2, default=0.5)
    turno_paciencia = models.CharField(max_length=10, choices=PACIENCIA, default='normal',
                                       verbose_name='Cuánto espera antes de responder')
    interrupciones = models.CharField(max_length=10, choices=INTERRUPCIONES, default='normal')
    silencio_aviso_seg = models.PositiveSmallIntegerField(default=10, verbose_name='Pregunta "¿seguís ahí?" a los (seg)')
    silencio_corte_seg = models.PositiveSmallIntegerField(default=40, verbose_name='Corta por silencio a los (seg)')
    max_duracion_seg = models.PositiveIntegerField(default=600, verbose_name='Duración máxima (seg)')
    ruido_fondo = models.CharField(max_length=10, choices=FONDOS, default='office', verbose_name='Ruido de fondo')
    vocabulario = models.TextField(blank=True, help_text='Palabras difíciles para el transcriptor (marcas, planes), '
                                                         'una por línea.')
    config_avanzada = models.JSONField(default=dict, blank=True, verbose_name='Configuración avanzada (JSON)',
                                       help_text='Se fusiona encima del asistente de Vapi. null borra una clave.')

    numero = models.ForeignKey(NumeroVoz, null=True, blank=True, on_delete=models.SET_NULL, related_name='agentes',
                               verbose_name='Número')
    atiende_entrantes = models.BooleanField(default=False, verbose_name='Atiende las llamadas que entran a ese número')

    # Con el CRM
    embudo = models.ForeignKey('crm.Embudo', null=True, blank=True, on_delete=models.SET_NULL, related_name='+',
                               verbose_name='Embudo',
                               help_text='Donde entran los que llaman y no están en el CRM, y donde se mueven las etapas.')
    etapas_resultado = models.JSONField(default=dict, blank=True,
                                        help_text='{resultado: etapa_id}: a qué etapa pasa según cómo terminó.')
    tipificacion_cierre = models.ForeignKey('crm.Tipificacion', null=True, blank=True, on_delete=models.SET_NULL,
                                            related_name='+', verbose_name='Motivo si la etapa es un cierre')
    marcar_no_contactar = models.BooleanField(default=True, verbose_name='Si pide que no lo llamen, marcar "No contactar"')

    # Publicación en Vapi
    vapi_assistant_id = models.CharField(max_length=80, blank=True, editable=False)
    publicado_at = models.DateTimeField(null=True, blank=True, editable=False)
    cambios_sin_publicar = models.BooleanField(default=True, editable=False)
    esquema = models.JSONField(default=dict, blank=True, editable=False)
    prompt_publicado = models.TextField(blank=True, editable=False)
    error_publicacion = models.TextField(blank=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['nombre']
        verbose_name = 'Agente de voz'
        verbose_name_plural = 'Agentes de voz'

    def __str__(self):
        return self.nombre

    @property
    def publicado(self):
        return bool(self.vapi_assistant_id)

    def etapa_para(self, resultado):
        from apps.crm.models import Etapa
        pk = (self.etapas_resultado or {}).get(resultado)
        return Etapa.objects.filter(pk=pk, embudo_id=self.embudo_id).first() if pk and self.embudo_id else None


# Datos del contacto donde se puede guardar una respuesta (además de los campos personalizados)
CAMPOS_BASE = [('nombre', 'Nombre y apellido'), ('email', 'Email'), ('dni', 'DNI'),
               ('fecha_nacimiento', 'Fecha de nacimiento'), ('localidad', 'Localidad'), ('provincia', 'Provincia'),
               ('telefono_alternativo', 'Teléfono alternativo')]


class PreguntaVoz(models.Model):
    """Una pregunta del guion. Lo que responde la persona se extrae al final y se puede guardar en el contacto."""
    TIPOS = [('texto', 'Respuesta libre'), ('numero', 'Número'), ('si_no', 'Sí / No'), ('opcion', 'Una opción'),
             ('opciones_multiples', 'Varias opciones'), ('fecha', 'Fecha'), ('email', 'Email'), ('telefono', 'Teléfono')]
    OPERADORES = [('', '—'), ('=', 'es'), ('!=', 'no es'), ('>', 'es mayor que'), ('>=', 'es mayor o igual a'),
                  ('<', 'es menor que'), ('<=', 'es menor o igual a'), ('incluye', 'incluye'),
                  ('respondida', 'fue respondida'), ('no_respondida', 'no fue respondida')]

    agente = models.ForeignKey(AgenteVoz, on_delete=models.CASCADE, related_name='preguntas')
    orden = models.PositiveSmallIntegerField(default=0)
    campo = models.SlugField(max_length=50, help_text='Clave del dato (sin espacios), ej. "edad" o "le_interesa".')
    texto = models.CharField(max_length=400, verbose_name='Pregunta')
    tipo = models.CharField(max_length=20, choices=TIPOS, default='texto')
    opciones = models.CharField(max_length=500, blank=True, help_text='Para opciones: separadas por coma.')
    obligatoria = models.BooleanField(default=True)
    ayuda = models.TextField(blank=True, verbose_name='Indicaciones', help_text='Cómo preguntarla, qué aclarar, qué anotar.')
    cond_campo = models.CharField(max_length=50, blank=True, verbose_name='Solo si (campo)')
    cond_op = models.CharField(max_length=15, choices=OPERADORES, blank=True, verbose_name='Operador')
    cond_valor = models.CharField(max_length=200, blank=True, verbose_name='Valor')
    fin_op = models.CharField(max_length=15, choices=OPERADORES, blank=True, verbose_name='Termina si la respuesta')
    fin_valor = models.CharField(max_length=200, blank=True, verbose_name='Valor (termina)')
    guardar_en = models.CharField(max_length=60, blank=True, verbose_name='Guardar en el contacto',
                                  help_text='Dato del contacto o campo personalizado. Vacío = queda solo en la llamada.')

    class Meta:
        ordering = ['orden', 'pk']
        unique_together = [('agente', 'campo')]

    def __str__(self):
        return self.texto

    @property
    def lista_opciones(self):
        return [o.strip() for o in (self.opciones or '').split(',') if o.strip()]


class CampaniaVoz(models.Model):
    """Lista de contactos que el agente llama solo, en un horario, con reintentos."""
    BORRADOR, ACTIVA, PAUSADA, FINALIZADA = 'borrador', 'activa', 'pausada', 'finalizada'
    ESTADOS = [(BORRADOR, 'Borrador'), (ACTIVA, 'Activa'), (PAUSADA, 'Pausada'), (FINALIZADA, 'Finalizada')]

    nombre = models.CharField(max_length=120)
    agente = models.ForeignKey(AgenteVoz, on_delete=models.PROTECT, related_name='campanias')
    estado = models.CharField(max_length=10, choices=ESTADOS, default=BORRADOR)
    hora_desde = models.TimeField(default=time(9, 0))
    hora_hasta = models.TimeField(default=time(20, 0))
    dias = models.JSONField(default=list, blank=True, help_text='0=lunes … 6=domingo. Vacío = lunes a viernes.')
    simultaneas = models.PositiveSmallIntegerField(default=2, verbose_name='Llamadas a la vez')
    max_intentos = models.PositiveSmallIntegerField(default=3, verbose_name='Intentos por contacto')
    minutos_entre_intentos = models.PositiveIntegerField(default=180, verbose_name='Minutos entre intentos')
    creada_por = models.ForeignKey('users.User', null=True, blank=True, on_delete=models.SET_NULL, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
        verbose_name = 'Campaña del agente de voz'
        verbose_name_plural = 'Campañas del agente de voz'

    def __str__(self):
        return self.nombre

    def en_horario(self, momento=None):
        momento = timezone.localtime(momento or timezone.now())
        dias = self.dias or [0, 1, 2, 3, 4]
        return momento.weekday() in dias and self.hora_desde <= momento.time() < self.hora_hasta

    def resumen(self):
        from django.db.models import Count
        data = dict(self.contactos.values_list('estado').annotate(n=Count('pk')).values_list('estado', 'n'))
        data['total'] = sum(data.values())
        return data


class ContactoCampaniaVoz(models.Model):
    PENDIENTE, EN_CURSO, REINTENTAR, PROGRAMADO = 'pendiente', 'en_curso', 'reintentar', 'programado'
    TERMINADO, AGOTADO, DESCARTADO = 'terminado', 'agotado', 'descartado'
    ESTADOS = [(PENDIENTE, 'Pendiente'), (EN_CURSO, 'Llamando'), (REINTENTAR, 'A reintentar'),
               (PROGRAMADO, 'Pidió que lo llamen'), (TERMINADO, 'Terminado'), (AGOTADO, 'Sin respuesta (agotó intentos)'),
               (DESCARTADO, 'Descartado / no llamar')]
    A_LLAMAR = (PENDIENTE, REINTENTAR, PROGRAMADO)

    campania = models.ForeignKey(CampaniaVoz, on_delete=models.CASCADE, related_name='contactos')
    contacto = models.ForeignKey('crm.Contacto', on_delete=models.CASCADE, related_name='+')
    oportunidad = models.ForeignKey('crm.Oportunidad', null=True, blank=True, on_delete=models.SET_NULL, related_name='+')
    telefono = models.CharField(max_length=20)
    estado = models.CharField(max_length=12, choices=ESTADOS, default=PENDIENTE, db_index=True)
    intentos = models.PositiveSmallIntegerField(default=0)
    proximo_intento_at = models.DateTimeField(null=True, blank=True)
    ultimo_resultado = models.CharField(max_length=40, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['pk']
        unique_together = [('campania', 'telefono')]
        indexes = [models.Index(fields=['campania', 'estado', 'proximo_intento_at'])]


class LlamadaVoz(models.Model):
    INICIADA, SONANDO, EN_CURSO, FINALIZADA, ERROR = 'iniciada', 'sonando', 'en_curso', 'finalizada', 'error'
    ESTADOS = [(INICIADA, 'Iniciada'), (SONANDO, 'Sonando'), (EN_CURSO, 'En curso'), (FINALIZADA, 'Finalizada'),
               (ERROR, 'No salió')]
    VIVAS = (INICIADA, SONANDO, EN_CURSO)
    DIRECCIONES = [('saliente', 'Saliente'), ('entrante', 'Entrante')]
    ORIGENES = [('campania', 'Campaña'), ('automatizacion', 'Automatización'), ('manual', 'Desde la ficha'),
                ('prueba', 'Prueba'), ('entrante', 'Entrante')]

    agente = models.ForeignKey(AgenteVoz, null=True, on_delete=models.SET_NULL, related_name='llamadas')
    numero = models.ForeignKey(NumeroVoz, null=True, blank=True, on_delete=models.SET_NULL, related_name='+')
    campania_contacto = models.ForeignKey(ContactoCampaniaVoz, null=True, blank=True, on_delete=models.SET_NULL,
                                          related_name='llamadas')
    contacto = models.ForeignKey('crm.Contacto', null=True, blank=True, on_delete=models.SET_NULL,
                                 related_name='llamadas_voz')
    oportunidad = models.ForeignKey('crm.Oportunidad', null=True, blank=True, on_delete=models.SET_NULL,
                                    related_name='llamadas_voz')
    vapi_call_id = models.CharField(max_length=80, unique=True, null=True, blank=True)
    direccion = models.CharField(max_length=10, choices=DIRECCIONES, default='saliente')
    origen = models.CharField(max_length=15, choices=ORIGENES, default='campania')
    telefono = models.CharField(max_length=30, blank=True, db_index=True)
    estado = models.CharField(max_length=12, choices=ESTADOS, default=INICIADA, db_index=True)
    resultado_tecnico = models.CharField(max_length=20, choices=TECNICOS, blank=True)
    resultado = models.CharField(max_length=20, choices=RESULTADOS, blank=True, db_index=True)
    motivo_fin = models.CharField(max_length=120, blank=True)
    inicio_at = models.DateTimeField(null=True, blank=True)
    fin_at = models.DateTimeField(null=True, blank=True)
    duracion_seg = models.PositiveIntegerField(default=0)
    costo = models.DecimalField(max_digits=10, decimal_places=4, default=0)
    grabacion_url = models.URLField(max_length=1000, blank=True)
    transcripcion = models.TextField(blank=True)
    mensajes = models.JSONField(default=list, blank=True)
    resumen = models.TextField(blank=True)
    datos = models.JSONField(default=dict, blank=True)
    extraccion_origen = models.CharField(max_length=10, blank=True)
    sentimiento = models.CharField(max_length=10, blank=True)
    volver_a_llamar_at = models.DateTimeField(null=True, blank=True)
    pidio_no_llamar = models.BooleanField(default=False)
    procesada = models.BooleanField(default=False, help_text='Se aplicó el resultado en el CRM.')
    error = models.TextField(blank=True)
    objetivo_extra = models.TextField(blank=True, help_text='Indicaciones puntuales para esta llamada (automatización).')
    created_at = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        ordering = ['-created_at']
        verbose_name = 'Llamada del agente de voz'
        verbose_name_plural = 'Llamadas del agente de voz'

    def __str__(self):
        return f'{self.get_direccion_display()} {self.telefono} ({self.get_estado_display()})'

    @property
    def viva(self):
        return self.estado in self.VIVAS

    @property
    def resultado_display(self):
        if self.resultado:
            return self.get_resultado_display()
        if self.resultado_tecnico:
            return self.get_resultado_tecnico_display()
        return self.get_estado_display()
