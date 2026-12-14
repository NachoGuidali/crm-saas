import json
from datetime import timedelta
from decimal import Decimal

from django import forms
from django.contrib import messages
from django.db import transaction
from django.db.models import Count, Q, Sum
from django.http import Http404, HttpResponse, HttpResponseRedirect, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views import View

from core.permisos import PermisoRequeridoMixin
from core.utils import error, json_body, ok

from . import cartilla, conocimiento, lineas, motor, services
from .models import CAMPOS_BASE_AGENTE, ConfigAgente, DocumentoAgente, EnlaceRotativo, Prestador, TurnoAgente


class ModuloMixin(PermisoRequeridoMixin):
    permiso = 'agente_ia'

    def dispatch(self, request, *args, **kwargs):
        if not services.habilitado():
            raise Http404('El módulo Agente IA no está habilitado.')
        if not request.user.is_authenticated:
            return super().dispatch(request, *args, **kwargs)
        # Qué agente se está viendo: ?agente= (va en la URL para no guardar en otro si hay dos pestañas abiertas).
        self.agentes = list(ConfigAgente.objects.select_related('embudo')) or [ConfigAgente.get()]
        pedido = request.GET.get('agente', '')
        por_pk = {str(a.pk): a for a in self.agentes}
        self.cfg = por_pk.get(pedido) or por_pk.get(str(request.session.get('agente_ia', ''))) or self.agentes[0]
        if len(self.agentes) > 1:
            if request.method == 'GET' and pedido != str(self.cfg.pk):
                q = request.GET.copy()
                q['agente'] = self.cfg.pk
                return HttpResponseRedirect(f'{request.path}?{q.urlencode()}')
            if request.session.get('agente_ia') != self.cfg.pk:
                request.session['agente_ia'] = self.cfg.pk
        request.agentes_ia, request.agente_ia = self.agentes, self.cfg  # para las pestañas
        return super().dispatch(request, *args, **kwargs)


def _bootstrap(form):
    for f in form.fields.values():
        w = f.widget
        if isinstance(w, forms.CheckboxInput):
            w.attrs['class'] = 'form-check-input'
        elif isinstance(w, forms.CheckboxSelectMultiple):
            continue
        elif isinstance(w, forms.Select):
            w.attrs['class'] = 'form-select'
        else:
            w.attrs['class'] = 'form-control'
    return form


# ── Configuración general ──────────────────────────────────────────────────

class ConfigForm(forms.ModelForm):
    # Las keys no se muestran nunca: vacío = dejar la que está; "borrar" = quitarla.
    nueva_anthropic = forms.CharField(required=False, label='API key de Anthropic', widget=forms.PasswordInput,
                                      help_text='Dejala vacía para mantener la actual.')
    nueva_openai = forms.CharField(required=False, label='API key de OpenAI', widget=forms.PasswordInput,
                                   help_text='Dejala vacía para mantener la actual.')
    borrar_keys = forms.MultipleChoiceField(required=False, choices=[('anthropic', 'Anthropic'), ('openai', 'OpenAI')],
                                            widget=forms.CheckboxSelectMultiple, label='Borrar key propia')
    campos_base = forms.MultipleChoiceField(choices=[c for c in CAMPOS_BASE_AGENTE if c[0] != 'nombre'], required=False,
                                            widget=forms.CheckboxSelectMultiple, label='Datos del contacto a completar')
    campos_obligatorios = forms.MultipleChoiceField(required=False, widget=forms.CheckboxSelectMultiple,
                                                    label='Obligatorios para derivar')

    class Meta:
        model = ConfigAgente
        fields = ['activo', 'nombre', 'empresa', 'modelo', 'esfuerzo', 'instrucciones', 'criterios', 'campos_base',
                  'campos', 'campos_obligatorios', 'leer_recibos', 'embudo', 'etapa_calificando', 'etapa_derivado', 'etapa_pendiente', 'etapa_descartado',
                  'tipificacion_descartado', 'derivar_destino', 'derivar_url', 'derivar_token', 'rescatar_chats', 'rescate_dias', 'mensaje_rescate', 'mensaje_derivacion', 'demora_segundos',
                  'max_turnos', 'presupuesto_diario']
        widgets = {'instrucciones': forms.Textarea(attrs={'rows': 9}), 'criterios': forms.Textarea(attrs={'rows': 5}),
                   'mensaje_rescate': forms.Textarea(attrs={'rows': 3}),
                   'mensaje_derivacion': forms.Textarea(attrs={'rows': 2}), 'campos': forms.CheckboxSelectMultiple,
                   'derivar_token': forms.PasswordInput(render_value=True)}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        from apps.crm.models import CampoPersonalizado, Etapa, Tipificacion
        self.fields['campos'].queryset = CampoPersonalizado.objects.filter(activo=True).exclude(
            tipo=CampoPersonalizado.TIPO_ARCHIVO).order_by('nombre')
        etapas = Etapa.objects.select_related('embudo').order_by('embudo__nombre', 'orden')
        self.fields['campos_obligatorios'].choices = CAMPOS_BASE_AGENTE + [
            (c.slug, c.nombre) for c in self.fields['campos'].queryset]
        for k in ('etapa_calificando', 'etapa_derivado', 'etapa_pendiente', 'etapa_descartado'):
            self.fields[k].queryset = etapas
            self.fields[k].label_from_instance = lambda e: f'{e.embudo} · {e}'
        self.fields['tipificacion_descartado'].queryset = Tipificacion.objects.all()
        self.fields['rescate_dias'].required = False
        self.fields['mensaje_rescate'].required = False
        _bootstrap(self)

    def clean(self):
        d = super().clean()
        d['rescate_dias'] = d.get('rescate_dias') or 7
        if not (d.get('mensaje_rescate') or '').strip():
            d['mensaje_rescate'] = ConfigAgente._meta.get_field('mensaje_rescate').default
        emb = d.get('embudo')
        otros = ConfigAgente.objects.exclude(pk=self.instance.pk)
        if otros.exists():
            if emb is None:
                self.add_error('embudo', 'Con más de un agente, cada uno necesita su embudo.')
            elif otros.filter(embudo=emb).exists():
                self.add_error('embudo', f'En ese embudo ya trabaja {otros.filter(embudo=emb).first()}.')
        for k in ('etapa_calificando', 'etapa_derivado', 'etapa_pendiente', 'etapa_descartado'):
            if d.get(k) and emb and d[k].embudo_id != emb.pk:
                self.add_error(k, 'Tiene que ser una etapa del embudo elegido.')
        # Un dato obligatorio tiene que estar entre los que junta el agente
        elegidos = {'nombre'} | set(d.get('campos_base') or []) | {c.slug for c in (d.get('campos') or [])}
        sueltos = [k for k in d.get('campos_obligatorios') or [] if k not in elegidos]
        if sueltos:
            nombres = dict(self.fields['campos_obligatorios'].choices)
            self.add_error('campos_obligatorios', 'Para que sea obligatorio, tildalo también arriba como dato a completar: '
                           + ', '.join(nombres.get(k, k) for k in sueltos))
        return d


class ConfigView(ModuloMixin, View):
    def get(self, request):
        return self._render(request, ConfigForm(instance=self.cfg), self.cfg)

    def post(self, request):
        cfg = self.cfg
        form = ConfigForm(request.POST, instance=cfg)
        if request.POST.get('probar') in ('anthropic', 'openai'):
            from .claves import SinClave, clave, probar
            prov = request.POST['probar']
            nueva = request.POST.get(f'nueva_{prov}', '').strip()
            try:
                key, origen = (nueva, 'nueva') if nueva else clave(prov, cfg)
            except SinClave as e:
                messages.error(request, str(e))
                return redirect('agente:config')
            ok_, msg = probar(prov, key)
            (messages.success if ok_ else messages.error)(request, f'{msg} (key {"de la plataforma" if origen == "plataforma" else "de la empresa" if origen == "cliente" else "nueva, sin guardar"})')
            return redirect('agente:config')
        if not form.is_valid():
            return self._render(request, form, cfg)
        cfg = form.save(commit=False)
        d = form.cleaned_data
        cfg.save()
        titular = ConfigAgente.get()  # las keys son de la empresa: se guardan una sola vez, en el principal
        for prov in ('anthropic', 'openai'):
            if prov in d.get('borrar_keys', []):
                setattr(titular, f'{prov}_api_key', '')
            elif d.get(f'nueva_{prov}', '').strip():
                setattr(titular, f'{prov}_api_key', d[f'nueva_{prov}'].strip())
        titular.save(update_fields=['anthropic_api_key', 'openai_api_key'])
        form.save_m2m()
        if cfg.leer_recibos:
            from .herramientas import asegurar_campos_recibo
            asegurar_campos_recibo()
        messages.success(request, 'Agente guardado.' + ('' if cfg.activo else ' Está APAGADO: prendelo para que responda.'))
        return redirect('agente:config')

    def _render(self, request, form, cfg):
        from django.conf import settings
        from . import claves
        pol, titular = claves.politica(), ConfigAgente.get()
        keys = []
        for prov in ('anthropic', 'openai'):
            propia = getattr(titular, f'{prov}_api_key')
            keys.append({'prov': prov, 'nombre': claves.NOMBRES[prov], 'campo': form[f'nueva_{prov}'],
                         'propia': f'…{propia[-4:]}' if propia else '', 'plataforma': bool(claves._de_plataforma(prov)),
                         'disponible': claves.disponible(prov, cfg)})
        return render(request, 'agente/config.html', {
            'form': form, 'cfg': cfg, 'seccion': 'agente', 'tab': 'config', 'keys': keys, 'politica': pol,
            'puede_propia': pol in ('propia', 'ambas'),
            'falta_key': not claves.disponible(cfg.proveedor, cfg), 'falta_openai': not claves.disponible('openai', cfg),
            'proveedor_nombre': claves.NOMBRES[cfg.proveedor],
        })


class AgentesView(ModuloMixin, View):
    """Crear o borrar agentes (uno por marca o producto, cada uno con su embudo y sus números)."""
    HEREDA = ['modelo', 'esfuerzo', 'campos_base', 'demora_segundos', 'max_turnos', 'presupuesto_diario', 'leer_recibos',
              'rescatar_chats', 'rescate_dias', 'mensaje_rescate']

    def get(self, request):
        from apps.crm.models import Embudo
        ocupados = [a.embudo_id for a in self.agentes if a.embudo_id]
        return render(request, 'agente/agentes.html', {
            'seccion': 'agente', 'tab': 'agentes', 'cfg': self.cfg, 'agentes': [
                {'a': a, 'lineas': a.lineas.filter(activa=True), 'gasto': motor.gasto_hoy(a)} for a in self.agentes],
            'embudos': Embudo.objects.exclude(pk__in=ocupados), 'sin_embudo': [a for a in self.agentes if not a.embudo_id]})

    def post(self, request):
        return self._borrar(request) if request.POST.get('accion') == 'borrar' else self._crear(request)

    def _crear(self, request):
        from apps.crm.models import Embudo
        from apps.whatsapp.models import LineaWhatsApp
        sin = [a for a in self.agentes if not a.embudo_id]
        if sin:
            messages.error(request, f'Primero elegí el embudo de {sin[0]} en Configuración: con más de un agente, cada uno trabaja en el suyo.')
            return redirect('agente:agentes')
        pk = request.POST.get('embudo', '')
        embudo = Embudo.objects.filter(pk=pk).first() if pk.isdigit() else None
        nombre = request.POST.get('nombre', '').strip()[:60]
        if embudo is None or not nombre or any(a.embudo_id == embudo.pk for a in self.agentes):
            messages.error(request, 'Poné el nombre y elegí un embudo que no use otro agente.')
            return redirect('agente:agentes')
        base = self.agentes[0]
        with transaction.atomic():
            nuevo = ConfigAgente.objects.create(
                nombre=nombre, empresa=request.POST.get('empresa', '').strip()[:120], embudo=embudo, activo=False,
                **{k: getattr(base, k) for k in self.HEREDA})
            if len(self.agentes) == 1:  # con uno solo, las líneas sin asignar eran suyas
                LineaWhatsApp.objects.filter(agente_ia_activo=True, agente_ia=None).update(agente_ia=base)
        request.session['agente_ia'] = nuevo.pk
        messages.success(request, f'Agente {nuevo} creado, apagado. Cargale el guion, el conocimiento y sus líneas, y después prendelo.')
        return redirect('agente:config')

    def _borrar(self, request):
        from apps.whatsapp.models import LineaWhatsApp
        agente = get_object_or_404(ConfigAgente, pk=request.POST.get('borrar'))
        if len(self.agentes) < 2:
            messages.error(request, 'Es el único agente: si no lo querés usar, apagalo.')
            return redirect('agente:agentes')
        nombre = str(agente)
        with transaction.atomic():
            # Sus números quedan sin agente: no pasan solos a otra marca.
            LineaWhatsApp.objects.filter(agente_ia=agente).update(agente_ia_activo=False, reserva=False)
            keys = {k: getattr(agente, k) for k in ('anthropic_api_key', 'openai_api_key')}
            era_titular = agente.pk == self.agentes[0].pk
            agente.delete()
            if era_titular:
                titular = ConfigAgente.get()
                for k, v in keys.items():
                    setattr(titular, k, v)
                titular.save(update_fields=list(keys))
        request.session.pop('agente_ia', None)
        messages.success(request, f'Agente {nombre} borrado. Sus líneas quedaron sin agente.')
        return redirect('agente:agentes')


# ── Conocimiento y precios ─────────────────────────────────────────────────

class DocumentoForm(forms.ModelForm):
    class Meta:
        model = DocumentoAgente
        fields = ['titulo', 'texto', 'archivo', 'enviable', 'activo', 'orden']
        widgets = {'texto': forms.Textarea(attrs={'rows': 10})}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        _bootstrap(self)

    def clean(self):
        d = super().clean()
        archivo = d.get('archivo')
        if archivo and hasattr(archivo, 'read') and not (d.get('texto') or '').strip():
            if archivo.size > 15 * 1024 * 1024:
                self.add_error('archivo', 'Máximo 15 MB.')
                return d
            try:
                d['texto'] = conocimiento.extraer_texto(archivo.name, archivo.read())
            except conocimiento.ErrorConocimiento as e:
                if not d.get('enviable'):
                    self.add_error('archivo', str(e))
            archivo.seek(0)
        if not (d.get('texto') or '').strip() and not d.get('enviable'):
            self.add_error('texto', 'Escribí el texto o subí un archivo (PDF, Word o TXT).')
        return d


class ConocimientoView(ModuloMixin, View):
    def get(self, request):
        return self._render(request)

    def post(self, request):
        cfg = self.cfg
        accion = request.POST.get('accion')
        try:
            if accion == 'precios_archivo' and request.FILES.get('planilla'):
                f = request.FILES['planilla']
                conocimiento.guardar_precios(cfg, *conocimiento.leer_planilla(f.name, f.read()))
                cfg.precios_url = ''
                cfg.save(update_fields=['precios_url'])
                messages.success(request, f'Precios cargados: {len(cfg.precios_filas)} filas.')
            elif accion == 'precios_google':
                cfg.precios_url = request.POST.get('precios_url', '').strip()
                conocimiento.url_csv_google(cfg.precios_url)
                cfg.save(update_fields=['precios_url'])
                conocimiento.sincronizar_google(cfg)
                messages.success(request, f'Planilla de Google enlazada: {len(cfg.precios_filas)} filas. Se actualiza cada 30 min.')
            elif accion == 'precios_borrar':
                cfg.precios_url, cfg.precios_columnas, cfg.precios_filas = '', [], []
                cfg.save(update_fields=['precios_url', 'precios_columnas', 'precios_filas'])
                messages.success(request, 'Tabla de precios borrada.')
            elif accion == 'plan_guardar':
                self._guardar_plan(request, cfg)
            elif accion == 'plan_borrar':
                cfg.planes_aporte.filter(pk=request.POST.get('plan')).delete()
                messages.success(request, 'Plan borrado.')
            elif accion == 'descuentos_monotributo':
                from .aportes import leer_descuentos_monotributo
                try:
                    cfg.descuentos_monotributo = leer_descuentos_monotributo(request.POST.get('descuentos_monotributo'))
                except ValueError as e:
                    raise conocimiento.ErrorConocimiento(str(e))
                cfg.save(update_fields=['descuentos_monotributo'])
                messages.success(request, 'Descuentos del monotributo guardados.')
            elif accion == 'factor_en_mano':
                from .aportes import _d
                f = _d(request.POST.get('factor_en_mano', '').replace(',', '.'))
                if not Decimal('0.3') <= f <= 1:
                    raise conocimiento.ErrorConocimiento('El factor tiene que estar entre 0,30 y 1 (ej. 0,83).')
                cfg.factor_en_mano = f
                cfg.save(update_fields=['factor_en_mano'])
                messages.success(request, 'Factor guardado.')
            elif accion == 'doc_borrar':
                cfg.documentos.filter(pk=request.POST.get('doc')).delete()
                messages.success(request, 'Documento borrado.')
        except conocimiento.ErrorConocimiento as e:
            messages.error(request, str(e))
        return redirect('agente:conocimiento')

    @staticmethod
    def _guardar_plan(request, cfg):
        from .aportes import _d
        from .models import PlanAporte
        pk = request.POST.get('plan')
        plan = get_object_or_404(cfg.planes_aporte, pk=pk) if pk else PlanAporte(agente=cfg)
        num = lambda k: _d((request.POST.get(k) or '').replace(',', '.'))  # los inputs son type=number
        plan.nombre = (request.POST.get('nombre') or '').strip()[:60]
        plan.minimo_por_persona, plan.coeficiente = num('minimo_por_persona'), num('coeficiente')
        try:
            plan.edad_min, plan.edad_max = int(request.POST.get('edad_min') or 18), int(request.POST.get('edad_max') or 99)
            plan.orden = int(request.POST.get('orden') or 0)
        except ValueError:
            raise conocimiento.ErrorConocimiento('Edad y orden van en números enteros.')
        plan.solo_amba, plan.activo = bool(request.POST.get('solo_amba')), bool(request.POST.get('activo'))
        plan.nota = (request.POST.get('nota') or '').strip()[:200]
        if not plan.nombre or plan.minimo_por_persona <= 0 or not 0 < plan.coeficiente < 100:
            raise conocimiento.ErrorConocimiento('Completá el nombre, el mínimo por persona y el coeficiente (ej. 7,65).')
        plan.save()
        messages.success(request, f'Plan "{plan}" guardado.')

    def _prueba_aporte(self, request, cfg):
        from .aportes import ZONAS, calcular
        g = request.GET
        if not g.get('aporte_monto'):
            return None
        try:
            personas, edad = int(g.get('aporte_personas') or 1), int(g.get('aporte_edad') or 0)
        except ValueError:
            personas, edad = 1, 0
        ingresos = [(g.get('aporte_tipo'), g.get('aporte_monto', '').replace(',', '.'))]
        if g.get('aporte_monto2'):
            ingresos.append((g.get('aporte_tipo2'), g.get('aporte_monto2', '').replace(',', '.')))
        zona = g.get('aporte_zona') if g.get('aporte_zona') in ZONAS else 'no_se'
        return calcular(cfg, ingresos, personas, edad, zona)[0]

    def _render(self, request):
        cfg = self.cfg
        docs = cfg.documentos.all()
        total = sum(len(d.texto) for d in docs if d.activo)
        return render(request, 'agente/conocimiento.html', {
            'cfg': cfg, 'docs': docs, 'seccion': 'agente', 'tab': 'conocimiento', 'total_chars': total,
            'tokens_aprox': total // 4, 'muestra': cfg.precios_filas[:15],
            'monotributo_txt': ', '.join(f'{k}={v}' for k, v in (cfg.descuentos_monotributo or {}).items()),
            'planes_aporte': cfg.planes_aporte.all(), 'tipos_ingreso': [
                ('descuento_obra_social', 'Descuento "Obra social 3%"'), ('sueldo_bruto', 'Sueldo bruto'),
                ('sueldo_en_mano', 'Sueldo en mano')], 'prueba_aporte': self._prueba_aporte(request, cfg), 'g': request.GET,
        })


class DocumentoView(ModuloMixin, View):
    def get(self, request, pk=None):
        doc = get_object_or_404(self.cfg.documentos, pk=pk) if pk else None
        return render(request, 'agente/documento.html', {'form': DocumentoForm(instance=doc), 'doc': doc,
                                                         'seccion': 'agente', 'tab': 'conocimiento'})

    def post(self, request, pk=None):
        doc = get_object_or_404(self.cfg.documentos, pk=pk) if pk else None
        form = DocumentoForm(request.POST, request.FILES, instance=doc)
        if not form.is_valid():
            return render(request, 'agente/documento.html', {'form': form, 'doc': doc, 'seccion': 'agente',
                                                             'tab': 'conocimiento'})
        doc = form.save(commit=False)
        doc.agente = self.cfg
        doc.texto = form.cleaned_data.get('texto', doc.texto)
        doc.save()
        messages.success(request, f'"{doc.titulo}" guardado.')
        return redirect('agente:conocimiento')


# ── Prestadores cercanos ───────────────────────────────────────────────────

class PrestadoresView(ModuloMixin, View):
    """Cartilla con mapa: subir la planilla, corregir puntos y probar qué le ofrece el agente a cada localidad."""

    def get(self, request):
        filtro = request.GET.get('ver', '')
        qs = self.cfg.prestadores.all()
        total, revisar = qs.count(), qs.filter(ubicacion__in=Prestador.A_REVISAR).count()
        pendientes = qs.filter(ubicacion=Prestador.PENDIENTE).count()
        if filtro == 'revisar':
            qs = qs.filter(ubicacion__in=Prestador.A_REVISAR)
        q = request.GET.get('q', '').strip()
        if q:
            qs = qs.filter(Q(nombre__icontains=q) | Q(localidad__icontains=q) | Q(direccion__icontains=q))
        prueba = {k: request.GET.get(k, '').strip() for k in ('localidad', 'partido', 'plan')}
        planes = cartilla.planes_disponibles(self.cfg)
        if prueba['plan'] not in planes:
            prueba['plan'] = ''
        return render(request, 'agente/prestadores.html', {
            'seccion': 'agente', 'tab': 'prestadores', 'cfg': self.cfg, 'prestadores': qs[:1000],
            'total': total, 'revisar': revisar, 'pendientes': pendientes, 'filtro': filtro, 'q': q, 'planes': planes,
            'prueba': prueba, 'resultado': cartilla.cercanos(self.cfg, **prueba) if prueba['localidad'] and total else '',
        })

    def post(self, request):
        from .tasks import ubicar_prestadores
        accion = request.POST.get('accion')
        volver = redirect('agente:prestadores')
        try:
            if accion == 'importar' and request.FILES.get('planilla'):
                f = request.FILES['planilla']
                n, pendientes = cartilla.importar(self.cfg, f.name, f.read())
                messages.success(request, f'Cartilla cargada: {n} prestadores.' + (
                    f' Estoy ubicando {pendientes} en el mapa: actualizá la página en un par de minutos.' if pendientes else ''))
            elif accion == 'punto':
                p = get_object_or_404(self.cfg.prestadores, pk=request.POST.get('prestador'))
                lat, lon = cartilla.leer_punto(request.POST.get('punto'))
                # Mismo lugar cargado varias veces (consultorios + guardia): se corrigen juntos
                n = self.cfg.prestadores.filter(direccion=p.direccion, localidad=p.localidad, provincia=p.provincia).update(
                    lat=lat, lon=lon, ubicacion=Prestador.MANUAL)
                messages.success(request, f'Ubicación de "{p.nombre}" corregida{f" ({n} registros)" if n > 1 else ""}.')
                if request.POST.get('ver') == 'revisar':
                    volver = HttpResponseRedirect(volver.url + '?ver=revisar')
            elif accion == 'reintentar':
                ubicar_prestadores.delay()
                messages.success(request, 'Buscando los que faltan: actualizá la página en un par de minutos.')
            elif accion == 'borrar':
                self.cfg.prestadores.all().delete()
                messages.success(request, 'Cartilla borrada: el agente vuelve a usar solo el texto de Conocimiento.')
        except conocimiento.ErrorConocimiento as e:
            messages.error(request, str(e))
        return volver


# ── Líneas y links rotativos ───────────────────────────────────────────────

class LineasView(ModuloMixin, View):
    def get(self, request):
        from apps.whatsapp.models import LineaWhatsApp
        lista = list(LineaWhatsApp.objects.filter(activa=True).order_by('orden', 'nombre'))
        for l in lista:
            l.cupo_hoy = lineas.cupo_dia(l)
            l.iniciados = lineas.iniciados_hoy(l)
        from core import tenancy
        return render(request, 'agente/lineas.html', {
            'lineas': lista, 'enlaces': self.cfg.enlaces.prefetch_related('lineas'), 'seccion': 'agente',
            'lineas_enlace': [l for l in lista if len(self.agentes) == 1 or l.agente_ia_id == self.cfg.pk],
            'tab': 'lineas', 'cfg': self.cfg, 'base': tenancy.url_sitio(),
        })

    def post(self, request):
        from apps.whatsapp.models import LineaWhatsApp
        accion = request.POST.get('accion')
        if accion == 'linea':
            l = get_object_or_404(LineaWhatsApp, pk=request.POST.get('linea'))
            if len(self.agentes) > 1:
                l.agente_ia = next((a for a in self.agentes if str(a.pk) == request.POST.get('agente_ia')), None)
                l.agente_ia_activo = l.agente_ia is not None
            else:
                l.agente_ia_activo = bool(request.POST.get('agente_ia_activo'))
                l.agente_ia = self.cfg if l.agente_ia_activo or request.POST.get('reserva') else None
            saco_n8n = l.agente_ia_activo and l.bot_n8n_activo
            if saco_n8n:
                l.bot_n8n_activo = False  # uno u otro: si no, contestan los dos
            l.reserva = bool(request.POST.get('reserva'))
            l.max_salientes_dia = max(int(request.POST.get('max_salientes_dia') or 0), 0)
            cal = request.POST.get('calentamiento')
            if cal and not l.calentamiento_inicio:
                l.calentamiento_inicio = timezone.localdate()
            elif not cal:
                l.calentamiento_inicio = None
            l.save(update_fields=['agente_ia_activo', 'agente_ia', 'bot_n8n_activo', 'reserva', 'max_salientes_dia', 'calentamiento_inicio'])
            messages.success(request, f'Línea "{l}" actualizada.' + (
                ' Se apagó el bot de n8n: ahora la atiende el agente.' if saco_n8n else ''))
        elif accion == 'enlace':
            e = (get_object_or_404(self.cfg.enlaces, pk=request.POST['enlace']) if request.POST.get('enlace')
                 else EnlaceRotativo(agente=self.cfg))
            e.nombre = request.POST.get('nombre', '').strip()[:100] or 'Link'
            e.mensaje = request.POST.get('mensaje', '').strip()[:300]
            e.activo = bool(request.POST.get('activo', '1'))
            e.save()
            e.lineas.set(LineaWhatsApp.objects.filter(pk__in=request.POST.getlist('lineas')))
            messages.success(request, f'Link "{e.nombre}" guardado.')
        elif accion == 'enlace_borrar':
            self.cfg.enlaces.filter(pk=request.POST.get('enlace')).delete()
            messages.success(request, 'Link borrado.')
        return redirect('agente:lineas')


class EnlacePublicoView(View):
    """/w/<slug>/ → wa.me de la línea que toca (sin login: va en los anuncios)."""

    def get(self, request, slug):
        from urllib.parse import quote
        if not services.habilitado():
            raise Http404
        enlace = get_object_or_404(EnlaceRotativo, slug=slug, activo=True)
        linea = lineas.elegir_para_enlace(enlace)
        if linea is None:
            return HttpResponse('<p style="font-family:sans-serif;text-align:center;margin-top:20vh">En este momento no '
                                'hay asesores disponibles. Probá de nuevo en unos minutos 🙏</p>', status=503)
        EnlaceRotativo.objects.filter(pk=enlace.pk).update(clics=enlace.clics + 1)
        url = f'https://wa.me/{lineas.numero_wa(linea)}' + (f'?text={quote(enlace.mensaje)}' if enlace.mensaje else '')
        return HttpResponseRedirect(url)


# ── Simulador ──────────────────────────────────────────────────────────────

class SimuladorView(ModuloMixin, View):
    """Chatear con el agente con la configuración actual. No manda WhatsApp ni toca leads."""

    def get(self, request):
        from . import claves
        if request.GET.get('job'):
            return self.get_job(request)
        cfg = self.cfg
        return render(request, 'agente/simulador.html', {'seccion': 'agente', 'tab': 'simulador', 'cfg': cfg,
                                                         'falta_key': not claves.disponible(cfg.proveedor, cfg)})

    def get_job(self, request):
        from django.core.cache import cache
        estado = cache.get(f'agente_sim_{request.GET["job"]}')
        return ok(**(estado or {'estado': 'error', 'error': 'Se perdió la prueba: mandá el mensaje de nuevo.'}))

    def post(self, request):
        """El agente piensa en segundo plano (puede tardar más que la conexión del navegador); la pantalla consulta."""
        import uuid
        from django.core.cache import cache
        from . import tasks
        job = uuid.uuid4().hex
        cache.set(f'agente_sim_{job}', {'estado': 'pensando'}, 900)
        tasks.simular.delay(job, self.cfg.pk, json_body(request))
        return ok(job=job)


def simular(cfg, data):
    """Un turno del simulador. Devuelve lo que muestra la pantalla."""
    historial = data.get('historial') or []
    modo = data.get('modo') or TurnoAgente.MODO_RESPUESTA
    ctx = motor.Contexto(config=cfg, simulado=True, datos=dict(data.get('datos') or {}))
    msgs = [{'role': 'user' if h.get('de') == 'lead' else 'assistant',
             'content': [{'type': 'text', 'text': str(h.get('texto', ''))[:4000] or '(vacío)'}]}
            for h in historial[-40:]]
    mensajes = motor.armar_mensajes(msgs, motor.contexto_lead(ctx, modo, data.get('motivo', '')))
    inicio = timezone.now()
    res = motor.pensar(ctx, mensajes)
    partes = motor.partir(res.textos)
    TurnoAgente.objects.create(agente=cfg, modo=modo, modelo=cfg.modelo, respuesta='\n---\n'.join(partes),
                               herramientas=res.herramientas, tokens_entrada=res.usage['entrada'],
                               tokens_salida=res.usage['salida'], tokens_cache_lectura=res.usage['cache_lectura'],
                               tokens_cache_escritura=res.usage['cache_escritura'], costo=res.costo,
                               request_id=res.request_id, simulado=True,
                               duracion_ms=int((timezone.now() - inicio).total_seconds() * 1000))
    return {'estado': 'listo', 'mensajes': partes, 'datos': ctx.datos, 'acciones': ctx.acciones,
            'resultado': ctx.resultado, 'herramientas': res.herramientas, 'costo': str(res.costo), 'rechazo': res.rechazo}


# ── Registro y métricas ────────────────────────────────────────────────────

class RegistroView(ModuloMixin, View):
    def get(self, request):
        dias = int(request.GET.get('dias') or 7)
        desde = timezone.now() - timedelta(days=dias)
        from . import metricas
        cfg = self.cfg
        reales = cfg.turnos.filter(simulado=False, created_at__gte=desde)
        resumen = reales.aggregate(costo=Sum('costo'), turnos=Count('id'), chats=Count('conversacion', distinct=True),
                                   errores=Count('id', filter=~Q(error='')))
        from apps.crm.models import Actividad
        acts = metricas.del_agente(Actividad.objects, cfg).filter(created_at__gte=desde)
        derivados = acts.filter(texto__startswith='Agente IA derivó').count()
        descartados = acts.filter(texto__startswith='Agente IA descartó').count()
        humano = acts.filter(texto__startswith='Agente IA pidió').count()
        pendientes = acts.filter(texto__startswith='Agente IA dejó pendiente').count()
        costo = resumen['costo'] or Decimal(0)
        turnos = (cfg.turnos.filter(created_at__gte=desde, simulado=request.GET.get('sim') == '1')
                  .select_related('conversacion__contacto')[:200])
        return render(request, 'agente/registro.html', {
            'mensajes': metricas.mensajes(desde, cfg), 'embudo': metricas.embudo(desde, cfg),
            'conv': metricas.conversiones(desde, costo, cfg),
            'seccion': 'agente', 'tab': 'registro', 'dias': dias, 'resumen': resumen, 'costo': costo,
            'derivados': derivados, 'descartados': descartados, 'humano': humano, 'pendientes': pendientes, 'turnos': turnos,
            'costo_derivado': (costo / derivados) if derivados else None, 'gasto_hoy': motor.gasto_hoy(cfg),
            'cfg': cfg, 'sim': request.GET.get('sim') == '1',
        })
