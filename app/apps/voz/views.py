import json
import secrets
from datetime import timedelta

from django import forms
from django.contrib import messages
from django.db.models import Count, Q, Sum
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.csrf import csrf_exempt

from core.permisos import PermisoRequeridoMixin
from core.phone import normalizar_telefono
from core.utils import paginar, query_sin_page

from . import asistente as asis
from . import services, vapi
from .models import (CAMPOS_BASE, RESULTADOS, TECNICOS, AgenteVoz, CampaniaVoz, ConfigVoz, ContactoCampaniaVoz,
                     LlamadaVoz, NumeroVoz, PreguntaVoz)


class ModuloMixin(PermisoRequeridoMixin):
    permiso = 'agente_voz'

    def dispatch(self, request, *args, **kwargs):
        if not services.habilitado():
            raise Http404('El módulo Agente de voz no está habilitado.')
        return super().dispatch(request, *args, **kwargs)


def _bootstrap(form):
    for f in form.fields.values():
        w = f.widget
        if isinstance(w, (forms.CheckboxInput,)):
            w.attrs['class'] = 'form-check-input'
        elif isinstance(w, forms.CheckboxSelectMultiple):
            continue
        elif isinstance(w, forms.Select):
            w.attrs['class'] = 'form-select form-select-sm'
        else:
            w.attrs['class'] = 'form-control form-control-sm'
    return form


def _ctx(tab, **kw):
    return {'seccion': 'voz', 'tab': tab, **kw}


# ── Agentes ────────────────────────────────────────────────────────────────

class AgentesView(ModuloMixin, View):
    def get(self, request):
        agentes = AgenteVoz.objects.select_related('numero', 'embudo').annotate(
            n_llamadas=Count('llamadas'), n_preguntas=Count('preguntas', distinct=True))
        hoy = timezone.localtime().replace(hour=0, minute=0, second=0, microsecond=0)
        hoy_qs = LlamadaVoz.objects.filter(created_at__gte=hoy)
        config = ConfigVoz.get()
        try:
            _, origen_key = vapi.clave()
        except vapi.SinClave as e:
            origen_key = None
            messages.warning(request, str(e))
        return render(request, 'voz/agentes.html', _ctx(
            'agentes', agentes=agentes, config=config, origen_key=origen_key,
            hoy={'llamadas': hoy_qs.count(), 'atendidas': hoy_qs.filter(estado='finalizada', resultado_tecnico='').count(),
                 'gasto': hoy_qs.aggregate(t=Sum('costo'))['t'] or 0},
            sin_numero=not NumeroVoz.objects.exists()))


class AgenteForm(forms.ModelForm):
    vocabulario = forms.CharField(required=False, widget=forms.Textarea(attrs={'rows': 3}),
                                  help_text=AgenteVoz._meta.get_field('vocabulario').help_text)
    config_avanzada = forms.CharField(required=False, widget=forms.Textarea(attrs={'rows': 4, 'class': 'font-monospace'}),
                                      label='Configuración avanzada (JSON)',
                                      help_text=AgenteVoz._meta.get_field('config_avanzada').help_text)

    class Meta:
        model = AgenteVoz
        fields = ['activo', 'nombre', 'objetivo_tipo', 'nombre_bot', 'rol', 'empresa', 'tratamiento', 'personalidad',
                  'objetivo', 'info_adicional', 'instrucciones_extra', 'prompt_personalizado', 'saludo_saliente',
                  'saludo_entrante', 'inicio_saliente', 'despedida', 'mensaje_buzon', 'voz_proveedor', 'voz_id',
                  'voz_modelo', 'voz_velocidad', 'voz_estabilidad', 'llm_proveedor', 'modelo_llm', 'temperatura',
                  'turno_paciencia', 'interrupciones', 'silencio_aviso_seg', 'silencio_corte_seg', 'max_duracion_seg',
                  'ruido_fondo', 'vocabulario', 'config_avanzada', 'numero', 'atiende_entrantes', 'embudo',
                  'tipificacion_cierre', 'marcar_no_contactar']
        widgets = {k: forms.Textarea(attrs={'rows': r}) for k, r in (
            ('personalidad', 2), ('objetivo', 3), ('info_adicional', 6), ('instrucciones_extra', 3),
            ('prompt_personalizado', 4))}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        from apps.crm.models import Embudo, Etapa, Tipificacion
        self.fields['numero'].queryset = NumeroVoz.objects.filter(activo=True)
        self.fields['embudo'].queryset = Embudo.objects.filter(activo=True)
        self.fields['tipificacion_cierre'].queryset = Tipificacion.objects.filter(activa=True)
        self.initial['config_avanzada'] = json.dumps(self.instance.config_avanzada, ensure_ascii=False, indent=2) \
            if self.instance.config_avanzada else ''
        etapas = Etapa.objects.select_related('embudo').order_by('embudo__nombre', 'orden')
        actuales = self.instance.etapas_resultado or {}
        for clave, nombre in RESULTADOS + [(k, v) for k, v in TECNICOS if k and k != 'buzon']:
            f = forms.ModelChoiceField(queryset=etapas, required=False, label=nombre)
            f.label_from_instance = lambda e: f'{e.embudo} · {e}'
            self.fields[f'etapa_{clave}'] = f
            self.initial[f'etapa_{clave}'] = actuales.get(clave)
        _bootstrap(self)

    @property
    def campos_etapas(self):
        return [self[k] for k in self.fields if k.startswith('etapa_')]

    def clean_config_avanzada(self):
        t = (self.cleaned_data.get('config_avanzada') or '').strip()
        if not t:
            return {}
        try:
            v = json.loads(t)
        except ValueError as e:
            raise forms.ValidationError(f'No es un JSON válido: {e}')
        if not isinstance(v, dict):
            raise forms.ValidationError('Tiene que ser un objeto JSON ({...}).')
        return v

    def clean(self):
        d = super().clean()
        emb = d.get('embudo')
        etapas = {}
        for k in list(d):
            if k.startswith('etapa_') and d[k] is not None:
                if emb is None or d[k].embudo_id != emb.pk:
                    self.add_error(k, 'Tiene que ser una etapa del embudo del agente.')
                else:
                    etapas[k[6:]] = d[k].pk
        d['etapas_resultado'] = etapas
        if d.get('atiende_entrantes') and d.get('numero'):
            otro = AgenteVoz.objects.filter(numero=d['numero'], atiende_entrantes=True).exclude(pk=self.instance.pk).first()
            if otro:
                self.add_error('atiende_entrantes', f'Las entrantes de ese número ya las atiende «{otro}».')
        return d

    def save(self, commit=True):
        self.instance.etapas_resultado = self.cleaned_data['etapas_resultado']
        self.instance.cambios_sin_publicar = True
        return super().save(commit)


class AgenteView(ModuloMixin, View):
    def _render(self, request, form, agente):
        return render(request, 'voz/agente.html', _ctx('agentes', form=form, agente=agente))

    def get(self, request, pk=None):
        agente = get_object_or_404(AgenteVoz, pk=pk) if pk else None
        return self._render(request, AgenteForm(instance=agente), agente)

    def post(self, request, pk=None):
        agente = get_object_or_404(AgenteVoz, pk=pk) if pk else None
        accion = request.POST.get('accion', 'guardar')
        if agente and accion == 'probar':
            tel = normalizar_telefono(request.POST.get('telefono', ''))
            if not tel:
                messages.error(request, 'Poné un teléfono válido para la prueba.')
            else:
                try:
                    ll = services.llamar(agente, tel, origen='prueba', indicaciones=request.POST.get('indicaciones', ''))
                except services.NoSePuedeLlamar as e:
                    messages.error(request, str(e))
                else:
                    if ll.estado == LlamadaVoz.ERROR:
                        messages.error(request, ll.error)
                    else:
                        messages.success(request, f'Llamando al {tel}… El resultado aparece en Llamadas en cuanto corte.')
            return redirect('voz:agente', pk=agente.pk)
        form = AgenteForm(request.POST, instance=agente)
        if not form.is_valid():
            messages.error(request, 'Revisá los campos marcados.')
            return self._render(request, form, agente)
        agente = form.save()
        if accion == 'publicar':
            ok, msg = services.publicar(agente)
            (messages.success if ok else messages.error)(request, msg)
        else:
            messages.success(request, 'Guardado. Publicalo para que Vapi use los cambios.')
        return redirect('voz:agente', pk=agente.pk)


class PreguntaForm(forms.ModelForm):
    class Meta:
        model = PreguntaVoz
        fields = ['orden', 'campo', 'texto', 'tipo', 'opciones', 'obligatoria', 'ayuda', 'cond_campo', 'cond_op',
                  'cond_valor', 'fin_op', 'fin_valor', 'guardar_en']
        widgets = {'ayuda': forms.Textarea(attrs={'rows': 2})}

    def __init__(self, *args, destinos=(), **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['guardar_en'] = forms.ChoiceField(choices=[('', '— Solo en la llamada')] + list(destinos),
                                                      required=False, label='Guardar en el contacto')
        _bootstrap(self)


def _destinos():
    from apps.crm.models import CampoPersonalizado
    return CAMPOS_BASE + [(c.slug, f'Campo: {c.nombre}') for c in
                          CampoPersonalizado.objects.filter(activo=True).exclude(tipo='archivo').order_by('nombre')]


class GuionView(ModuloMixin, View):
    def _formset(self, agente, data=None):
        FS = forms.modelformset_factory(PreguntaVoz, form=PreguntaForm, extra=1, can_delete=True)
        ultimo = max([q.orden for q in agente.preguntas.all()] or [0])
        return FS(data, queryset=agente.preguntas.all(), prefix='p', form_kwargs={'destinos': _destinos()},
                  initial=[{'orden': ultimo + 1, 'obligatoria': True}])

    def get(self, request, pk):
        agente = get_object_or_404(AgenteVoz, pk=pk)
        return render(request, 'voz/guion.html', _ctx('agentes', agente=agente, formset=self._formset(agente)))

    def post(self, request, pk):
        agente = get_object_or_404(AgenteVoz, pk=pk)
        fs = self._formset(agente, request.POST)
        if not fs.is_valid():
            messages.error(request, 'Revisá las preguntas marcadas.')
            return render(request, 'voz/guion.html', _ctx('agentes', agente=agente, formset=fs))
        campos = set()
        for f in fs.forms:
            if not f.has_changed() and not f.instance.pk:
                continue
            if f in fs.deleted_forms:
                continue
            c = f.cleaned_data.get('campo')
            if c in campos:
                messages.error(request, f'La clave «{c}» está repetida: cada pregunta necesita una distinta.')
                return render(request, 'voz/guion.html', _ctx('agentes', agente=agente, formset=fs))
            campos.add(c)
        for obj in fs.save(commit=False):
            obj.agente = agente
            obj.save()
        for obj in fs.deleted_objects:
            obj.delete()
        services.marcar_cambios(agente)
        messages.success(request, 'Guion guardado. Publicá el agente para que Vapi lo use.')
        return redirect('voz:guion', pk=agente.pk)


class PromptView(ModuloMixin, View):
    def get(self, request, pk):
        agente = get_object_or_404(AgenteVoz, pk=pk)
        preguntas = list(agente.preguntas.all())
        prompt = (agente.prompt_personalizado or '').strip() or asis.armar_prompt(agente, preguntas)
        esquema = json.dumps(asis.armar_esquema(preguntas), ensure_ascii=False, indent=2)
        return render(request, 'voz/prompt.html', _ctx('agentes', agente=agente, prompt=prompt, esquema=esquema))


# ── Números ────────────────────────────────────────────────────────────────

class NumeroForm(forms.ModelForm):
    nueva_password = forms.CharField(required=False, widget=forms.PasswordInput, label='Contraseña SIP',
                                     help_text='Vacía = mantener la actual.')

    class Meta:
        model = NumeroVoz
        fields = ['nombre', 'numero', 'proveedor', 'vapi_phone_number_id', 'sip_host', 'sip_puerto', 'sip_transporte',
                  'sip_usuario', 'formato_marcado', 'activo']

    def __init__(self, *args, vapi_numeros=(), **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['vapi_phone_number_id'].required = False
        if vapi_numeros:
            self.fields['vapi_phone_number_id'] = forms.ChoiceField(
                required=False, label='Número en Vapi',
                choices=[('', '—')] + [(n['id'], f"{n['numero']} · {n['nombre'] or n['proveedor']}") for n in vapi_numeros])
        _bootstrap(self)

    def clean(self):
        d = super().clean()
        if d.get('proveedor') == NumeroVoz.PROV_VAPI and not d.get('vapi_phone_number_id'):
            self.add_error('vapi_phone_number_id', 'Elegí el número de tu cuenta de Vapi.')
        if d.get('proveedor') == NumeroVoz.PROV_ANURA and not d.get('sip_host'):
            self.add_error('sip_host', 'Falta el servidor SIP que te da Anura.')
        return d

    def save(self, commit=True):
        if self.cleaned_data.get('nueva_password'):
            self.instance.sip_password = self.cleaned_data['nueva_password']
        return super().save(commit)


class NumerosView(ModuloMixin, View):
    def _vapi_numeros(self, request):
        try:
            return vapi.listar_numeros(), ''
        except vapi.ErrorVapi as e:
            return [], str(e)

    def _render(self, request, form=None, editar=None):
        lista, error = self._vapi_numeros(request)
        form = form or NumeroForm(instance=editar, vapi_numeros=lista)
        return render(request, 'voz/numeros.html', _ctx(
            'numeros', numeros=NumeroVoz.objects.annotate(n_agentes=Count('agentes')), form=form, editar=editar,
            vapi_numeros=lista, error_vapi=error))

    def get(self, request):
        editar = get_object_or_404(NumeroVoz, pk=request.GET['editar']) if request.GET.get('editar') else None
        return self._render(request, editar=editar)

    def post(self, request):
        if request.POST.get('accion') == 'registrar':
            n = get_object_or_404(NumeroVoz, pk=request.POST.get('pk'))
            try:
                vapi.registrar_troncal_anura(n)
                messages.success(request, f'{n} quedó registrado en Vapi.')
            except vapi.ErrorVapi as e:
                NumeroVoz.objects.filter(pk=n.pk).update(error=str(e)[:300])
                messages.error(request, f'No se pudo registrar en Vapi: {e}')
            return redirect('voz:numeros')
        if request.POST.get('accion') == 'borrar':
            n = get_object_or_404(NumeroVoz, pk=request.POST.get('pk'))
            if n.agentes.exists():
                messages.error(request, 'Ese número lo usa un agente: cambiáselo antes de borrarlo.')
            else:
                n.delete()
                messages.success(request, 'Número borrado del CRM (en Vapi queda como está).')
            return redirect('voz:numeros')
        editar = get_object_or_404(NumeroVoz, pk=request.POST['pk']) if request.POST.get('pk') else None
        lista, _ = self._vapi_numeros(request)
        form = NumeroForm(request.POST, instance=editar, vapi_numeros=lista)
        if not form.is_valid():
            return self._render(request, form=form, editar=editar)
        n = form.save()
        if n.proveedor == NumeroVoz.PROV_ANURA and not n.vapi_phone_number_id:
            messages.info(request, 'Guardado. Ahora tocá "Registrar en Vapi" para que se pueda llamar por Anura.')
        else:
            messages.success(request, 'Número guardado.')
        return redirect('voz:numeros')


# ── Campañas ───────────────────────────────────────────────────────────────

class CampaniaForm(forms.ModelForm):
    DIAS = [(0, 'Lun'), (1, 'Mar'), (2, 'Mié'), (3, 'Jue'), (4, 'Vie'), (5, 'Sáb'), (6, 'Dom')]
    dias = forms.TypedMultipleChoiceField(choices=DIAS, coerce=int, required=False, widget=forms.CheckboxSelectMultiple)

    class Meta:
        model = CampaniaVoz
        fields = ['nombre', 'agente', 'hora_desde', 'hora_hasta', 'simultaneas', 'max_intentos',
                  'minutos_entre_intentos']
        widgets = {'hora_desde': forms.TimeInput(attrs={'type': 'time'}, format='%H:%M'),
                   'hora_hasta': forms.TimeInput(attrs={'type': 'time'}, format='%H:%M')}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['dias'].initial = self.instance.dias or [0, 1, 2, 3, 4]
        self.fields['simultaneas'].help_text = 'Cuántas llamadas en paralelo (lo limita también tu plan de Vapi).'
        _bootstrap(self)

    def clean(self):
        d = super().clean()
        if d.get('hora_desde') and d.get('hora_hasta') and d['hora_desde'] >= d['hora_hasta']:
            self.add_error('hora_hasta', 'Tiene que ser después de la hora de inicio (no cruza la medianoche).')
        if d.get('simultaneas') == 0:
            self.add_error('simultaneas', 'Al menos una.')
        return d

    def save(self, commit=True):
        self.instance.dias = self.cleaned_data.get('dias') or []
        return super().save(commit)


class CampaniasView(ModuloMixin, View):
    def get(self, request):
        campanias = CampaniaVoz.objects.select_related('agente').annotate(
            total=Count('contactos'), terminados=Count('contactos', filter=Q(contactos__estado='terminado')))
        return render(request, 'voz/campanias.html', _ctx('campanias', campanias=campanias))


class CampaniaEditarView(ModuloMixin, View):
    def get(self, request, pk=None):
        c = get_object_or_404(CampaniaVoz, pk=pk) if pk else None
        return render(request, 'voz/campania_form.html', _ctx('campanias', c=c, form=CampaniaForm(instance=c)))

    def post(self, request, pk=None):
        c = get_object_or_404(CampaniaVoz, pk=pk) if pk else None
        form = CampaniaForm(request.POST, instance=c)
        if not form.is_valid():
            return render(request, 'voz/campania_form.html', _ctx('campanias', c=c, form=form))
        c = form.save(commit=False)
        if not c.pk:
            c.creada_por = request.user
        c.save()
        messages.success(request, 'Campaña guardada. Cargá los contactos y activala.')
        return redirect('voz:campania', pk=c.pk)


class CampaniaDetalleView(ModuloMixin, View):
    def get(self, request, pk):
        from apps.crm.models import Embudo, Etapa, Etiqueta
        c = get_object_or_404(CampaniaVoz.objects.select_related('agente__numero'), pk=pk)
        contactos = c.contactos.select_related('contacto', 'oportunidad')
        if request.GET.get('estado'):
            contactos = contactos.filter(estado=request.GET['estado'])
        if request.GET.get('json'):
            return JsonResponse({'resumen': c.resumen(), 'estado': c.estado})
        return render(request, 'voz/campania_detalle.html', _ctx(
            'campanias', c=c, resumen=c.resumen(), estados=ContactoCampaniaVoz.ESTADOS,
            page=paginar(request, contactos.order_by('estado', 'proximo_intento_at', 'pk'), 50),
            filtros=request.GET, query=query_sin_page(request), en_horario=c.en_horario(),
            no_puede=services.motivo_no_puede(c.agente),
            embudos=Embudo.objects.filter(activo=True),
            etapas=Etapa.objects.filter(tipo='normal').select_related('embudo').order_by('embudo__nombre', 'orden'),
            etiquetas=Etiqueta.objects.all()))

    def post(self, request, pk):
        from apps.crm.models import Oportunidad
        c = get_object_or_404(CampaniaVoz, pk=pk)
        accion = request.POST.get('accion')
        if accion in ('activar', 'pausar', 'finalizar'):
            if accion == 'activar':
                motivo = services.motivo_no_puede(c.agente)
                if motivo:
                    messages.warning(request, f'Quedó activa, pero no va a llamar todavía: {motivo}')
            c.estado = {'activar': CampaniaVoz.ACTIVA, 'pausar': CampaniaVoz.PAUSADA,
                        'finalizar': CampaniaVoz.FINALIZADA}[accion]
            c.save(update_fields=['estado'])
            messages.success(request, f'Campaña {c.get_estado_display().lower()}.')
        elif accion == 'cargar':
            ops = Oportunidad.objects.filter(estado=Oportunidad.ESTADO_ABIERTA)
            if request.POST.get('embudo'):
                ops = ops.filter(embudo_id=request.POST['embudo'])
            if request.POST.get('etapa'):
                ops = ops.filter(etapa_id=request.POST['etapa'])
            if request.POST.get('etiqueta'):
                ops = ops.filter(contacto__etiquetas__id=request.POST['etiqueta'])
            if request.POST.get('sin_contacto'):
                ops = ops.filter(contacto_efectivo_at__isnull=True)
            if request.POST.get('sin_llamada_voz'):
                ops = ops.exclude(contacto__llamadas_voz__isnull=False)
            n, omitidos = services.cargar_en_campania(c, ops.distinct(), usuario=request.user)
            messages.success(request, f'{n} contactos cargados ({omitidos} omitidos: repetidos, sin teléfono o "no contactar").')
        elif accion == 'reintentar':
            n = c.contactos.filter(estado=ContactoCampaniaVoz.AGOTADO).update(
                estado=ContactoCampaniaVoz.REINTENTAR, intentos=0, proximo_intento_at=timezone.now())
            if n and c.estado == CampaniaVoz.FINALIZADA:
                c.estado = CampaniaVoz.PAUSADA
                c.save(update_fields=['estado'])
            messages.success(request, f'{n} contactos vuelven a la cola.')
        elif accion == 'quitar':
            n, _ = c.contactos.filter(estado__in=ContactoCampaniaVoz.A_LLAMAR).delete()
            messages.success(request, f'{n} contactos pendientes quitados de la campaña.')
        return redirect('voz:campania', pk=c.pk)


# ── Llamadas ───────────────────────────────────────────────────────────────

class LlamadasView(ModuloMixin, View):
    def get(self, request):
        qs = LlamadaVoz.objects.select_related('agente', 'contacto', 'oportunidad', 'campania_contacto__campania')
        f = request.GET
        if f.get('agente'):
            qs = qs.filter(agente_id=f['agente'])
        if f.get('resultado'):
            qs = qs.filter(Q(resultado=f['resultado']) | Q(resultado='', resultado_tecnico=f['resultado']))
        if f.get('origen'):
            qs = qs.filter(origen=f['origen'])
        if f.get('campania'):
            qs = qs.filter(campania_contacto__campania_id=f['campania'])
        if f.get('q'):
            qs = qs.filter(Q(telefono__icontains=f['q']) | Q(contacto__nombre__icontains=f['q']))
        dias = int(f.get('dias') or 7) if str(f.get('dias') or '7').isdigit() else 7
        qs = qs.filter(created_at__gte=timezone.now() - timedelta(days=dias))
        tot = qs.aggregate(n=Count('pk'), costo=Sum('costo'), seg=Sum('duracion_seg'))
        por_res = {}
        for r in qs.values('resultado', 'resultado_tecnico', 'estado'):
            k = r['resultado'] or r['resultado_tecnico'] or r['estado']
            por_res[k] = por_res.get(k, 0) + 1
        nombres = {**dict(TECNICOS[1:]), **dict(RESULTADOS), **dict(LlamadaVoz.ESTADOS)}
        return render(request, 'voz/llamadas.html', _ctx(
            'llamadas', page=paginar(request, qs, 50), query=query_sin_page(request), filtros=f, dias=dias,
            agentes=AgenteVoz.objects.all(), campanias=CampaniaVoz.objects.all()[:50], tot=tot,
            resultados=RESULTADOS + [t for t in TECNICOS if t[0]], origenes=LlamadaVoz.ORIGENES,
            por_resultado=sorted(((nombres.get(k, k), n) for k, n in por_res.items()), key=lambda x: -x[1])))


class LlamadaView(ModuloMixin, View):
    def get(self, request, pk):
        ll = get_object_or_404(LlamadaVoz.objects.select_related('agente', 'contacto', 'oportunidad'), pk=pk)
        etiquetas = {q.campo: q.texto for q in ll.agente.preguntas.all()} if ll.agente else {}
        def txt(v):
            if isinstance(v, bool):
                return 'Sí' if v else 'No'
            if isinstance(v, list):
                return ', '.join(str(x) for x in v)
            return '' if v is None else str(v)
        datos = [(etiquetas.get(k, k), txt(v)) for k, v in (ll.datos or {}).items() if not k.startswith('_')]
        return render(request, 'voz/llamada.html', _ctx('llamadas', ll=ll, datos=datos))


class LlamarOportunidadView(PermisoRequeridoMixin, View):
    """Botón "Llamar con el agente de voz" desde la ficha de la oportunidad."""
    permiso = None

    def post(self, request, pk):
        from apps.crm.models import Oportunidad
        if not services.habilitado():
            raise Http404
        op = get_object_or_404(Oportunidad.objects.visibles_para(request.user).select_related('contacto'), pk=pk)
        agente = get_object_or_404(AgenteVoz, pk=request.POST.get('agente'))
        try:
            ll = services.llamar(agente, op.contacto.telefono, contacto=op.contacto, oportunidad=op, origen='manual',
                                 indicaciones=request.POST.get('indicaciones', ''))
        except services.NoSePuedeLlamar as e:
            messages.error(request, str(e))
        else:
            if ll.estado == LlamadaVoz.ERROR:
                messages.error(request, f'Vapi no pudo hacer la llamada: {ll.error[:200]}')
            else:
                messages.success(request, f'{agente.nombre_bot} está llamando a {op.contacto}. El resultado queda en la actividad.')
        return redirect(op.get_absolute_url())


# ── Configuración ──────────────────────────────────────────────────────────

class ConfigForm(forms.ModelForm):
    nueva_vapi = forms.CharField(required=False, widget=forms.PasswordInput, label='API key privada de Vapi',
                                 help_text='Vacía = mantener la actual.')
    nueva_openai = forms.CharField(required=False, widget=forms.PasswordInput, label='API key de OpenAI (respaldo)',
                                   help_text='Vacía = mantener la actual.')
    borrar = forms.MultipleChoiceField(required=False, choices=[('vapi', 'Vapi'), ('openai', 'OpenAI')],
                                       widget=forms.CheckboxSelectMultiple, label='Borrar key propia')

    class Meta:
        model = ConfigVoz
        fields = ['presupuesto_diario', 'modelo_extraccion']

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        _bootstrap(self)

    def save(self, commit=True):
        d = self.cleaned_data
        if d.get('nueva_vapi'):
            self.instance.vapi_api_key = d['nueva_vapi'].strip()
        if d.get('nueva_openai'):
            self.instance.openai_api_key = d['nueva_openai'].strip()
        if 'vapi' in (d.get('borrar') or []):
            self.instance.vapi_api_key = ''
        if 'openai' in (d.get('borrar') or []):
            self.instance.openai_api_key = ''
        return super().save(commit)


class ConfigView(ModuloMixin, View):
    def _render(self, request, form, config):
        from core.tenancy import cliente_actual
        cliente = cliente_actual()
        return render(request, 'voz/config.html', _ctx(
            'config', form=form, config=config, url_eventos=asis.url_eventos(config),
            politica=cliente.politica_ia_keys if cliente else 'ambas', gasto_hoy=services.gasto_hoy()))

    def get(self, request):
        config = ConfigVoz.get()
        return self._render(request, ConfigForm(instance=config), config)

    def post(self, request):
        config = ConfigVoz.get()
        form = ConfigForm(request.POST, instance=config)
        if request.POST.get('accion') == 'probar':
            key = request.POST.get('nueva_vapi', '').strip()
            try:
                key = key or vapi.clave()[0]
            except vapi.SinClave as e:
                messages.error(request, str(e))
                return redirect('voz:config')
            ok, msg = vapi.probar(key)
            (messages.success if ok else messages.error)(request, msg)
            return redirect('voz:config')
        if not form.is_valid():
            return self._render(request, form, config)
        form.save()
        messages.success(request, 'Configuración guardada.')
        return redirect('voz:config')


# ── Eventos de Vapi ────────────────────────────────────────────────────────

@method_decorator(csrf_exempt, name='dispatch')
class WebhookView(View):
    """
    Vapi manda acá los cambios de estado y el informe de fin de cada llamada (server.url del asistente).
    El token va en la URL y también en "Authorization: Bearer". Responde enseguida y procesa en segundo plano.
    """

    def post(self, request, token):
        config = ConfigVoz.get()
        if not secrets.compare_digest(str(token), config.webhook_token):
            return HttpResponse('Token inválido', status=403)
        if not services.habilitado():
            return HttpResponse('Módulo deshabilitado', status=404)
        try:
            body = json.loads(request.body or b'{}')
        except ValueError:
            return HttpResponse('JSON inválido', status=400)
        tipo = ((body or {}).get('message') or {}).get('type')
        if tipo in ('status-update', 'end-of-call-report'):
            from .tasks import procesar_evento
            procesar_evento.delay(body)
        return JsonResponse({'ok': True})
