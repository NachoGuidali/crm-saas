"""Pantallas de email: plantillas, configuración del servidor de correo, difusiones y baja de suscripción."""
from datetime import datetime

from django import forms
from django.contrib import messages
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views import View

from core.permisos import PermisoRequeridoMixin
from core.utils import paginar

from . import difusiones
from .models import ConfigEmail, Difusion, DifusionDestinatario, EmailEnviado, ImagenEmail, PlantillaEmail


def _estilizar(form):
    for f in form.fields.values():
        w = f.widget
        w.attrs['class'] = ('form-check-input' if isinstance(w, forms.CheckboxInput)
                            else 'form-select' if isinstance(w, forms.Select) else 'form-control')
    return form


class PlantillaEmailForm(forms.ModelForm):
    class Meta:
        model = PlantillaEmail
        fields = ['nombre', 'asunto', 'cuerpo', 'es_html', 'activa']
        widgets = {'cuerpo': forms.Textarea(attrs={'rows': 12})}

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        _estilizar(self)


class PlantillasEmailView(PermisoRequeridoMixin, View):
    permiso = ('automatizaciones', 'difusiones', 'plantillas')

    def get(self, request, pk=None):
        p = get_object_or_404(PlantillaEmail, pk=pk) if pk else None
        return self._render(request, p, PlantillaEmailForm(instance=p))

    def post(self, request, pk=None):
        p = get_object_or_404(PlantillaEmail, pk=pk) if pk else None
        if p and request.POST.get('eliminar'):
            p.delete()
            messages.success(request, 'Plantilla eliminada.')
            return redirect('automatizaciones:plantillas_email')
        form = PlantillaEmailForm(request.POST, instance=p)
        if not form.is_valid():
            return self._render(request, p, form)
        p = form.save()
        messages.success(request, f'Plantilla "{p}" guardada.')
        return redirect('automatizaciones:plantilla_email', pk=p.pk)

    def _render(self, request, p, form):
        return render(request, 'automatizaciones/plantillas_email.html',
                      {'plantilla': p, 'form': form, 'plantillas': PlantillaEmail.objects.all(),
                       'imagenes': ImagenEmail.objects.all()[:60]})


class ImagenesEmailView(PermisoRequeridoMixin, View):
    """Sube/borra imágenes públicas (flyers) para pegar en los emails. Devuelve la URL lista para el HTML."""
    permiso = ('automatizaciones', 'difusiones', 'plantillas')
    MAX_BYTES = 5 * 1024 * 1024

    def post(self, request):
        from django.http import JsonResponse
        archivo = request.FILES.get('imagen')
        if archivo is None:
            return JsonResponse({'error': 'Elegí una imagen.'}, status=400)
        if not (archivo.content_type or '').startswith('image/'):
            return JsonResponse({'error': 'El archivo tiene que ser una imagen.'}, status=400)
        if archivo.size > self.MAX_BYTES:
            return JsonResponse({'error': 'La imagen no puede superar los 5 MB.'}, status=400)
        img = ImagenEmail.objects.create(nombre=archivo.name[:160], archivo=archivo, creada_por=request.user)
        return JsonResponse({'id': img.pk, 'nombre': img.nombre, 'url': img.url,
                             'snippet': f'<img src="{img.url}" width="600" style="max-width:100%" alt="">'})

    def delete(self, request, pk):
        img = get_object_or_404(ImagenEmail, pk=pk)
        img.archivo.delete(save=False)
        img.delete()
        from django.http import JsonResponse
        return JsonResponse({'ok': True})


class ConfigEmailForm(forms.ModelForm):
    password = forms.CharField(required=False, widget=forms.PasswordInput(render_value=False), label='Contraseña',
                               help_text='Vacío = deja la que estaba.')

    class Meta:
        model = ConfigEmail
        fields = ['activo', 'host', 'puerto', 'seguridad', 'usuario', 'password', 'remitente', 'por_minuto']

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        _estilizar(self)
        # Que el navegador no rellene la casilla SMTP con el usuario/contraseña del CRM.
        self.fields['usuario'].widget.attrs['autocomplete'] = 'off'
        self.fields['password'].widget.attrs['autocomplete'] = 'new-password'

    def save(self, commit=True):
        nueva = self.cleaned_data.get('password')
        if not nueva:
            self.instance.password = ConfigEmail.get().password
        return super().save(commit)


class ConfigEmailView(PermisoRequeridoMixin, View):
    permiso = 'integraciones'

    def get(self, request):
        return render(request, 'automatizaciones/config_email.html', {'form': ConfigEmailForm(instance=ConfigEmail.get())})

    def post(self, request):
        if request.POST.get('accion') == 'probar':
            from django.core.mail import EmailMessage
            from .services import conexion_email
            destino = request.POST.get('destino') or request.user.email
            if not destino:
                messages.error(request, 'Indicá a qué email mandar la prueba.')
                return redirect('automatizaciones:config_email')
            try:
                con, remitente = conexion_email()
                EmailMessage('Prueba del CRM', 'Si te llegó este email, la configuración funciona.', remitente,
                             [destino], connection=con).send(fail_silently=False)
                messages.success(request, f'Email de prueba enviado a {destino}. Revisá también la carpeta de spam.')
            except Exception as e:
                messages.error(request, f'No se pudo enviar: {e}')
            return redirect('automatizaciones:config_email')
        form = ConfigEmailForm(request.POST, instance=ConfigEmail.get())
        if not form.is_valid():
            return render(request, 'automatizaciones/config_email.html', {'form': form})
        form.save()
        messages.success(request, 'Configuración de email guardada. Probala con "Enviar email de prueba".')
        return redirect('automatizaciones:config_email')


class DifusionForm(forms.ModelForm):
    class Meta:
        model = Difusion
        fields = ['nombre', 'canal', 'plantilla_email', 'plantilla_wa', 'texto_wa', 'adjunto', 'linea']
        widgets = {'texto_wa': forms.Textarea(attrs={'rows': 4})}

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        from apps.whatsapp.models import LineaWhatsApp, Plantilla
        self.fields['plantilla_email'].queryset = PlantillaEmail.objects.filter(activa=True)
        self.fields['plantilla_wa'].queryset = Plantilla.objects.filter(activa=True)
        self.fields['linea'].queryset = LineaWhatsApp.objects.filter(activa=True)
        from apps.agente.services import habilitado as agente_habilitado
        if not agente_habilitado() and (self.instance.canal != Difusion.CANAL_AGENTE):
            self.fields['canal'].choices = [c for c in self.fields['canal'].choices if c[0] != Difusion.CANAL_AGENTE]
        _estilizar(self)

    def clean_adjunto(self):
        f = self.cleaned_data.get('adjunto')
        if f and hasattr(f, 'size') and not isinstance(getattr(f, 'url', None), str):
            ext = f.name.lower().rsplit('.', 1)[-1] if '.' in f.name else ''
            if ext not in ('jpg', 'jpeg', 'png', 'webp', 'pdf'):
                raise forms.ValidationError('Subí una imagen (JPG, PNG, WEBP) o un PDF.')
            limite = 10 if ext == 'pdf' else 5
            if f.size > limite * 1024 * 1024:
                raise forms.ValidationError(f'Máximo {limite} MB.')
        return f


class DifusionListView(PermisoRequeridoMixin, View):
    permiso = 'difusiones'

    def get(self, request):
        lista = list(Difusion.objects.select_related('creada_por', 'plantilla_email', 'plantilla_wa')[:100])
        for d in lista:
            d.r = difusiones.resultados(d)
        return render(request, 'automatizaciones/difusiones.html', {'difusiones': lista})


class DifusionDetalleView(PermisoRequeridoMixin, View):
    permiso = 'difusiones'

    def get(self, request, pk):
        dif = get_object_or_404(Difusion, pk=pk)
        return self._render(request, dif, DifusionForm(instance=dif))

    def post(self, request, pk):
        dif = get_object_or_404(Difusion, pk=pk)
        accion = request.POST.get('accion', 'guardar')
        if accion == 'cancelar' and dif.estado in (Difusion.BORRADOR, Difusion.PROGRAMADA, Difusion.ENVIANDO):
            dif.estado = Difusion.CANCELADA
            dif.save(update_fields=['estado'])
            dif.destinatarios.filter(estado=DifusionDestinatario.PENDIENTE).update(
                estado=DifusionDestinatario.OMITIDO, detalle='Difusión cancelada')
            messages.success(request, 'Difusión cancelada: no se envía nada más.')
            return redirect('automatizaciones:difusion', pk=dif.pk)
        if dif.estado != Difusion.BORRADOR:
            messages.error(request, 'La difusión ya se programó o envió: no se puede editar.')
            return redirect('automatizaciones:difusion', pk=dif.pk)
        form = DifusionForm(request.POST, request.FILES, instance=dif)
        if not form.is_valid():
            return self._render(request, dif, form)
        dif = form.save()
        if accion in ('enviar', 'programar'):
            cuando = None
            if accion == 'programar':
                try:
                    cuando = timezone.make_aware(datetime.strptime(request.POST.get('cuando', ''), '%Y-%m-%dT%H:%M'))
                except ValueError:
                    messages.error(request, 'Indicá fecha y hora para programar.')
                    return self._render(request, dif, form)
            try:
                difusiones.iniciar(dif, cuando)
            except ValueError as e:
                messages.error(request, str(e))
                return self._render(request, dif, form)
            messages.success(request, 'Difusión en marcha: se envía de a tandas, podés seguir el avance acá.'
                             if accion == 'enviar' else f'Difusión programada para el {timezone.localtime(cuando):%d/%m %H:%M}.')
        else:
            messages.success(request, 'Borrador guardado.')
        return redirect('automatizaciones:difusion', pk=dif.pk)

    def _render(self, request, dif, form):
        dest = destinatarios_filtrados(dif, request.GET)
        page = paginar(request, dest, 50)
        for d in page:
            d.resultado_txt = difusiones.resultado_texto(d, dif)
        return render(request, 'automatizaciones/difusion.html', {
            'dif': dif, 'form': form, 'r': difusiones.resultados(dif), 'page': page,
            'esperando_horario': difusiones.esperando_horario(dif),
            'omitidos_previstos': difusiones.omitidos_previstos(dif) if dif.estado == Difusion.BORRADOR else 0,
            'estados': DifusionDestinatario.ESTADOS, 'resultados': difusiones.resultados_de(dif),
            'puede_exportar': request.user.tiene_permiso('exportar'),
        })


def destinatarios_filtrados(dif, params):
    dest = dif.destinatarios.select_related('contacto', 'oportunidad__etapa', 'email', 'mensaje').order_by('pk')
    if dif.canal != Difusion.CANAL_EMAIL:
        dest = difusiones.con_respuesta(dest)
    if params.get('estado'):
        dest = dest.filter(estado=params['estado'])
    if params.get('resultado'):
        dest = difusiones.filtrar_resultado(dest, dif, params['resultado'])
    return dest


class DifusionExportarView(PermisoRequeridoMixin, View):
    """CSV (se abre en Excel) de los destinatarios, con los mismos filtros de la pantalla (ej. solo los fallidos)."""
    permiso = 'difusiones'

    def get(self, request, pk):
        import csv
        from django.core.exceptions import PermissionDenied
        from django.http import StreamingHttpResponse
        from core import tenancy
        from core.auditoria import auditar
        from apps.users.models import RegistroAuditoria
        if not request.user.tiene_permiso('exportar'):
            raise PermissionDenied
        dif = get_object_or_404(Difusion, pk=pk)
        dest = destinatarios_filtrados(dif, request.GET)
        base = tenancy.url_sitio()

        class Eco:
            def write(self, v):
                return v

        writer = csv.writer(Eco(), delimiter=';')

        def filas():
            yield '\ufeff' + writer.writerow(['Nombre', 'Teléfono', 'Email', 'Estado', 'Resultado', 'Enviado',
                                               'Etapa', 'Oportunidad', 'Ficha'])
            for d in dest.iterator(chunk_size=500):
                c, op = d.contacto, d.oportunidad
                yield writer.writerow([
                    c.nombre, c.telefono, c.email, d.get_estado_display(), difusiones.resultado_texto(d, dif),
                    timezone.localtime(d.enviado_at).strftime('%d/%m/%Y %H:%M') if d.enviado_at else '',
                    op.etapa if op else '', op.pk if op else '', f'{base}{op.get_absolute_url()}' if op else ''])

        filtro = request.GET.get('resultado') or request.GET.get('estado') or 'todos'
        auditar(RegistroAuditoria.EXPORT, request=request, objeto=f'difusión «{dif}»',
                detalle=f'{dest.count()} filas; filtro={filtro}')
        resp = StreamingHttpResponse(filas(), content_type='text/csv; charset=utf-8')
        nombre = f'difusion_{dif.pk}_{filtro}_{timezone.localdate():%Y%m%d}.csv'
        resp['Content-Disposition'] = f'attachment; filename="{nombre}"'
        return resp


def baja_email(request, token):
    """Página pública "No quiero recibir más emails" (confirmar con un botón: los antivirus abren los links solos)."""
    envio = EmailEnviado.objects.filter(token=token).select_related('contacto').first()
    if envio is None or envio.contacto is None:
        raise Http404
    hecho = False
    if request.method == 'POST':
        c = envio.contacto
        if not c.no_email:
            c.no_email, c.no_email_at = True, timezone.now()
            c.save(update_fields=['no_email', 'no_email_at'])
            from apps.crm.models import Actividad
            Actividad.objects.create(contacto=c, oportunidad=envio.oportunidad, tipo=Actividad.TIPO_CAMBIO,
                                     texto='Se dio de baja de los emails (link del email).',
                                     datos={'cambios': [{'campo': 'no_email', 'label': 'Recibir emails',
                                                         'antes': 'Sí', 'despues': 'No'}]})
        EmailEnviado.objects.filter(pk=envio.pk, baja_at__isnull=True).update(baja_at=timezone.now())
        hecho = True
    return render(request, 'automatizaciones/baja.html', {'hecho': hecho, 'email': envio.para})

