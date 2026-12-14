"""
Agente IA de ventas: atiende los chats de WhatsApp de las líneas donde está prendido, califica, cotiza con la
tabla de precios, junta datos y deriva al cerrador (CRM externo por webhook). Función extra 'agente_ia'.
"""
import secrets

from django.db import models
from django.utils import timezone

from core.cifrado import CampoCifrado

MODELOS = [
    ('Anthropic (Claude)', [
        ('claude-opus-5-5', 'Claude Opus 5.5 (el más capaz)'),
        ('claude-sonnet-5-5', 'Claude Sonnet 5.5 (equilibrado)'),
        ('claude-haiku-5-5', 'Claude Haiku 5.5 (el más económico)'),
    ]),
    ('OpenAI', [
        ('gpt-6-astra', 'GPT-6 Astra (el más capaz de OpenAI)'),
        ('gpt-6.1-sol', 'GPT-6.1 Sol (equilibrado)'),
        ('gpt-6-luna', 'GPT-6 Luna (el más económico)'),
        ('gpt-5.1', 'GPT-5.1 (deprecado: OpenAI lo apaga el 1/4/2027)'),
    ]),
]
# US$ por millón de tokens: entrada, salida, lectura de caché, escritura de caché
PRECIOS_MODELO = {
    'claude-opus-5-5': (4.00, 20.00, 0.20, 5.00),
    'claude-sonnet-5-5': (2.00, 10.00, 0.10, 2.50),
    'claude-haiku-5-5': (0.10, 0.50, 0.01, 0.125),
    # OpenAI (tarifa estándar, contexto corto; la caché no cobra escritura)
    'gpt-6-astra': (10.00, 50.00, 1.00, 10.00),
    'gpt-6.1-sol': (2.00, 10.00, 0.10, 2.00),
    'gpt-6-luna': (0.10, 0.50, 0.01, 0.10),
    'gpt-5.1': (1.25, 10.00, 0.125, 1.25),
}


def proveedor_de(modelo):
    return 'openai' if (modelo or '').startswith('gpt-') else 'anthropic'
ESFUERZOS = [('low', 'Bajo (más rápido y barato)'), ('medium', 'Medio (recomendado)'), ('high', 'Alto')]

# Datos del contacto que el agente puede completar además de los campos personalizados.
CAMPOS_BASE_AGENTE = [
    ('nombre', 'Nombre y apellido'), ('email', 'Email'), ('dni', 'DNI'),
    ('fecha_nacimiento', 'Fecha de nacimiento'), ('localidad', 'Localidad'), ('provincia', 'Provincia'),
]


class ConfigAgente(models.Model):
    """
    Un agente: su marca, guion, conocimiento, embudo y líneas. Con más de uno, cada agente trabaja solo en su embudo
    (ver services.agente_de_linea / agente_de_embudo). Las API keys se guardan en el principal y las usan todos.
    """
    activo = models.BooleanField(default=False, help_text='Interruptor general: apagado, el agente no responde a nadie.')
    nombre = models.CharField(max_length=60, default='Clara', verbose_name='Nombre del agente')
    empresa = models.CharField(max_length=120, blank=True, verbose_name='Empresa / marca que representa')
    modelo = models.CharField(max_length=40, choices=MODELOS, default='claude-opus-5-5')
    esfuerzo = models.CharField(max_length=10, choices=ESFUERZOS, default='medium',
                                help_text='Cuánto "piensa" antes de responder. Más esfuerzo = mejor en objeciones, más caro.')
    instrucciones = models.TextField(
        blank=True, verbose_name='Guion y tono',
        help_text='Cómo habla, cómo saluda, qué ofrece primero, cómo maneja objeciones, qué nunca debe decir.')
    criterios = models.TextField(
        blank=True, verbose_name='Criterios de calificación',
        help_text='Cuándo un lead está listo para pasar al asesor y cuándo descartarlo. Ej: "Tiene recibo de sueldo, '
                  'entre 18 y 64 años, vive en AMBA → derivar".')
    campos_base = models.JSONField(default=list, blank=True, verbose_name='Datos del contacto a completar')
    campos = models.ManyToManyField('crm.CampoPersonalizado', blank=True, related_name='+',
                                    verbose_name='Campos personalizados a completar')
    leer_recibos = models.BooleanField(
        default=False, verbose_name='Leer recibos de sueldo',
        help_text='El agente lee los recibos que manda el lead (foto o PDF) y completa los campos "Recibo: …" de la ficha.')
    campos_obligatorios = models.JSONField(
        default=list, blank=True, verbose_name='Obligatorios para derivar',
        help_text='Claves de los datos sin los cuales el agente no puede derivar (los pide antes).')

    embudo = models.ForeignKey('crm.Embudo', null=True, blank=True, on_delete=models.SET_NULL, related_name='+',
                               help_text='Embudo donde trabaja el agente (para mover etapas).')
    etapa_calificando = models.ForeignKey('crm.Etapa', null=True, blank=True, on_delete=models.SET_NULL,
                                          related_name='+', verbose_name='Etapa mientras conversa')
    etapa_derivado = models.ForeignKey('crm.Etapa', null=True, blank=True, on_delete=models.SET_NULL,
                                       related_name='+', verbose_name='Etapa al derivar al asesor')
    etapa_pendiente = models.ForeignKey('crm.Etapa', null=True, blank=True, on_delete=models.SET_NULL,
                                        related_name='+', verbose_name='Etapa "Pendiente / Nutrición"',
                                        help_text='Le interesa pero todavía no (ej. "escribime la semana que viene").')
    etapa_descartado = models.ForeignKey('crm.Etapa', null=True, blank=True, on_delete=models.SET_NULL,
                                         related_name='+', verbose_name='Etapa al descartar')
    tipificacion_descartado = models.ForeignKey('crm.Tipificacion', null=True, blank=True, on_delete=models.SET_NULL,
                                                related_name='+', verbose_name='Motivo de cierre al descartar',
                                                help_text='Si la etapa de descarte es un cierre, hace falta un motivo.')

    derivar_destino = models.ForeignKey('integraciones.WebhookDestino', null=True, blank=True, on_delete=models.SET_NULL,
                                        related_name='+', verbose_name='Sistema externo al derivar',
                                        help_text='Se carga en Integraciones → Webhooks (con reintentos y registro).')
    derivar_url = models.CharField(max_length=500, blank=True, verbose_name='Webhook del CRM externo',
                                   help_text='Al derivar se le manda el lead por POST (JSON). Vacío = solo queda en este CRM.')
    derivar_token = CampoCifrado(blank=True, verbose_name='Token del webhook',
                                 help_text='Se manda como "Authorization: Bearer …".')
    mensaje_derivacion = models.TextField(
        blank=True, default='¡Genial! Ya le pasé tus datos a un asesor, en breve se comunica con vos 🙌',
        verbose_name='Mensaje al derivar', help_text='Lo que el agente le dice al lead cuando lo pasa al asesor.')

    rescatar_chats = models.BooleanField(
        default=True, verbose_name='Retomar los chats si se cae una línea',
        help_text='Si una línea del agente se desconecta (ej. la bloquean), el agente les escribe desde otra línea a los '
                  'chats que estaba atendiendo, con todo el historial.')
    rescate_dias = models.PositiveSmallIntegerField(
        default=7, verbose_name='Chats activos en los últimos (días)',
        help_text='Solo se retoman los chats con mensajes en estos días.')
    mensaje_rescate = models.TextField(
        blank=True, verbose_name='Objetivo del mensaje al retomar',
        default='Le escribís desde un número nuevo porque el anterior dejó de funcionar. Contáselo en una línea, '
                'con naturalidad, y retomá la charla donde quedó (tenés el historial completo).')
    demora_segundos = models.PositiveSmallIntegerField(
        default=12, verbose_name='Espera antes de responder (seg)',
        help_text='Junta los mensajes seguidos del lead antes de contestar, como haría una persona.')
    max_turnos = models.PositiveSmallIntegerField(
        default=40, verbose_name='Máximo de respuestas por chat',
        help_text='Al llegar, pasa el chat a una persona (evita charlas eternas).')
    factor_en_mano = models.DecimalField(
        max_digits=4, decimal_places=2, default=0.83, verbose_name='Sueldo en mano / bruto',
        help_text='Para estimar el bruto cuando la persona solo sabe lo que cobra en mano (bruto = en mano ÷ este número).')
    descuentos_monotributo = models.JSONField(
        default=dict, blank=True, verbose_name='Descuento del monotributo por categoría',
        help_text='Lo que se le descuenta a la cuota a un monotributista según su categoría, ej. {"A": 22500}.')
    presupuesto_diario = models.DecimalField(max_digits=8, decimal_places=2, default=20,
                                             verbose_name='Tope de gasto por día (US$)',
                                             help_text='Al llegar, el agente deja de responder hasta el día siguiente.')
    anthropic_api_key = CampoCifrado(blank=True, verbose_name='API key de Anthropic',
                                     help_text='Opcional: la key propia de esta empresa (si el plan lo permite).')
    openai_api_key = CampoCifrado(blank=True, verbose_name='API key de OpenAI',
                                  help_text='Opcional: para modelos GPT y para transcribir audios.')
    precios_columnas = models.JSONField(default=list, blank=True)
    precios_filas = models.JSONField(default=list, blank=True)
    precios_url = models.CharField(max_length=500, blank=True, verbose_name='Link de Google Sheets',
                                   help_text='Compartido como "cualquiera con el link". Se sincroniza cada 30 minutos.')
    precios_actualizado_at = models.DateTimeField(null=True, blank=True)
    precios_error = models.CharField(max_length=300, blank=True)

    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['pk']
        verbose_name = 'Agente IA'

    def __str__(self):
        return f'{self.nombre} · {self.empresa}' if self.empresa else self.nombre

    @classmethod
    def get(cls):
        """El agente principal (el primero). Se crea solo."""
        obj = cls.objects.first()
        return obj or cls.objects.create()

    @classmethod
    def unico(cls):
        """El agente, si hay uno solo. None si hay varios (hay que saber cuál corresponde)."""
        dos = list(cls.objects.all()[:2])
        return None if len(dos) == 2 else (dos[0] if dos else cls.get())

    @property
    def proveedor(self):
        return proveedor_de(self.modelo)

    @property
    def precios(self):
        return PRECIOS_MODELO.get(self.modelo, PRECIOS_MODELO['claude-opus-5-5'])


class DocumentoAgente(models.Model):
    """Información que el agente conoce (planes, coberturas, requisitos, FAQ, objeciones)."""
    agente = models.ForeignKey(ConfigAgente, on_delete=models.CASCADE, related_name='documentos')
    titulo = models.CharField(max_length=150)
    texto = models.TextField(blank=True, help_text='Texto que lee el agente. Si subís un archivo, se completa solo.')
    archivo = models.FileField(upload_to='agente/documentos/', blank=True)
    enviable = models.BooleanField(default=False, verbose_name='El agente puede mandar el archivo al lead',
                                   help_text='Ej: folleto o cartilla en PDF.')
    activo = models.BooleanField(default=True)
    orden = models.PositiveSmallIntegerField(default=0)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['orden', 'titulo']
        verbose_name = 'Documento del agente'

    def __str__(self):
        return self.titulo


class Prestador(models.Model):
    """Centro de la cartilla con su punto en el mapa: el agente busca los más cercanos al lead (ver cartilla.py)."""
    PENDIENTE, EXACTA, DUDOSA, APROX, MANUAL, SIN = 'pendiente', 'exacta', 'dudosa', 'aprox', 'manual', 'sin'
    UBICACION_CHOICES = [
        (PENDIENTE, 'Buscando…'), (EXACTA, 'Dirección encontrada'), (DUDOSA, 'Dudosa: revisar'),
        (APROX, 'Solo el centro de la localidad'), (MANUAL, 'Corregida a mano'), (SIN, 'Sin ubicar')]
    A_REVISAR = (DUDOSA, APROX, SIN)

    agente = models.ForeignKey(ConfigAgente, on_delete=models.CASCADE, related_name='prestadores')
    nombre = models.CharField(max_length=200)
    tipo = models.CharField(max_length=100, blank=True)
    direccion = models.CharField(max_length=200, blank=True)
    localidad = models.CharField(max_length=100, blank=True)
    provincia = models.CharField(max_length=60, blank=True)
    telefono = models.CharField(max_length=200, blank=True)
    planes = models.JSONField(default=list, blank=True)
    propio = models.BooleanField(default=False)
    lat = models.FloatField(null=True, blank=True)
    lon = models.FloatField(null=True, blank=True)
    ubicacion = models.CharField(max_length=10, choices=UBICACION_CHOICES, default=PENDIENTE)

    class Meta:
        ordering = ['-propio', 'localidad', 'nombre']
        verbose_name = 'Prestador'
        verbose_name_plural = 'Prestadores'

    def __str__(self):
        return self.nombre

    @property
    def revisar(self):
        return self.ubicacion in self.A_REVISAR

    @property
    def url_mapa(self):
        from urllib.parse import quote_plus
        if self.ubicacion == self.MANUAL:
            destino = f'{self.lat},{self.lon}'
        else:
            destino = ', '.join(x for x in (self.direccion, self.localidad, self.provincia) if x)
        return 'https://www.google.com/maps/search/?api=1&query=' + quote_plus(destino)

    @property
    def url_punto(self):
        """El punto que usa el sistema para medir (para revisarlo en pantalla)."""
        return f'https://www.google.com/maps?q={self.lat},{self.lon}' if self.lat is not None else ''


class TurnoAgente(models.Model):
    """Cada vez que el agente pensó y respondió: qué hizo y cuánto costó."""
    MODO_RESPUESTA = 'respuesta'
    MODO_INICIO = 'inicio'
    MODO_SEGUIMIENTO = 'seguimiento'
    MODO_CHOICES = [(MODO_RESPUESTA, 'Respuesta'), (MODO_INICIO, 'Primer contacto'), (MODO_SEGUIMIENTO, 'Seguimiento')]

    agente = models.ForeignKey(ConfigAgente, null=True, blank=True, on_delete=models.SET_NULL, related_name='turnos')
    conversacion = models.ForeignKey('whatsapp.Conversacion', null=True, blank=True, on_delete=models.CASCADE,
                                     related_name='turnos_agente')
    oportunidad = models.ForeignKey('crm.Oportunidad', null=True, blank=True, on_delete=models.SET_NULL,
                                    related_name='turnos_agente')
    modo = models.CharField(max_length=12, choices=MODO_CHOICES, default=MODO_RESPUESTA)
    modelo = models.CharField(max_length=40)
    respuesta = models.TextField(blank=True)
    herramientas = models.JSONField(default=list, blank=True)
    tokens_entrada = models.PositiveIntegerField(default=0)
    tokens_salida = models.PositiveIntegerField(default=0)
    tokens_cache_lectura = models.PositiveIntegerField(default=0)
    tokens_cache_escritura = models.PositiveIntegerField(default=0)
    costo = models.DecimalField(max_digits=10, decimal_places=5, default=0)
    duracion_ms = models.PositiveIntegerField(default=0)
    error = models.TextField(blank=True)
    request_id = models.CharField(max_length=100, blank=True)
    simulado = models.BooleanField(default=False)
    mensajes = models.ManyToManyField('whatsapp.Mensaje', blank=True, related_name='turnos_agente',
                                      help_text='Mensajes de WhatsApp que salieron de esta respuesta (para medir entregas).')
    created_at = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        ordering = ['-created_at']


class SeguimientoAgente(models.Model):
    """Recordatorio que se programa el agente ("le escribo mañana si no contesta"), o el retome tras una línea caída."""
    TIPO_SEGUIMIENTO, TIPO_RESCATE = 'seguimiento', 'rescate'
    tipo = models.CharField(max_length=12, default=TIPO_SEGUIMIENTO,
                            choices=[(TIPO_SEGUIMIENTO, 'Seguimiento'), (TIPO_RESCATE, 'Retomar desde otra línea')])
    conversacion = models.ForeignKey('whatsapp.Conversacion', on_delete=models.CASCADE, related_name='seguimientos_agente')
    cuando = models.DateTimeField(db_index=True)
    motivo = models.CharField(max_length=300)
    hecho = models.BooleanField(default=False)
    resultado = models.CharField(max_length=200, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['cuando']


def _slug():
    return secrets.token_urlsafe(5).lower().replace('_', '').replace('-', '')[:8]


class PlanAporte(models.Model):
    """Un plan que se paga con los aportes del recibo: el mínimo que tiene que llegar por persona."""
    agente = models.ForeignKey(ConfigAgente, on_delete=models.CASCADE, related_name='planes_aporte')
    nombre = models.CharField(max_length=60)
    minimo_por_persona = models.DecimalField(max_digits=12, decimal_places=2,
                                             help_text='Aporte mensual mínimo que tiene que llegar por cada persona cubierta.')
    coeficiente = models.DecimalField(max_digits=6, decimal_places=3, default=7.65,
                                      help_text='Qué % del sueldo bruto llega a la cobertura (ej. 7,65). '
                                                'Desde el recibo: descuento "Obra social 3%" ÷ 3 × este número.')
    edad_min = models.PositiveSmallIntegerField(default=18)
    edad_max = models.PositiveSmallIntegerField(default=99)
    solo_amba = models.BooleanField(default=False)
    nota = models.CharField(max_length=200, blank=True, help_text='Ej. "con coseguros". El agente lo menciona al ofrecerlo.')
    orden = models.PositiveSmallIntegerField(default=0, help_text='El primero que alcanza es el que se ofrece.')
    activo = models.BooleanField(default=True)

    class Meta:
        ordering = ['orden', 'pk']

    def __str__(self):
        return self.nombre


class EnlaceRotativo(models.Model):
    """Link para anuncios que reparte a los leads entre las líneas activas (si bloquean una, sigue con las otras)."""
    agente = models.ForeignKey(ConfigAgente, on_delete=models.CASCADE, related_name='enlaces')
    nombre = models.CharField(max_length=100, help_text='Ej: "Campaña Meta noviembre".')
    slug = models.SlugField(max_length=40, unique=True, default=_slug)
    mensaje = models.CharField(max_length=300, blank=True, verbose_name='Mensaje precargado',
                               help_text='Lo que el lead ve escrito al abrir WhatsApp. Ej: "Hola, quiero info de los planes".')
    lineas = models.ManyToManyField('whatsapp.LineaWhatsApp', blank=True, related_name='+',
                                    help_text='Vacío = todas las líneas de ese agente.')
    clics = models.PositiveIntegerField(default=0)
    activo = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return self.nombre
