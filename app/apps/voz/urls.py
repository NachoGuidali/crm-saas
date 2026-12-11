from django.urls import path

from . import views

app_name = 'voz'

urlpatterns = [
    path('', views.AgentesView.as_view(), name='agentes'),
    path('agentes/nuevo/', views.AgenteView.as_view(), name='agente_nuevo'),
    path('agentes/<int:pk>/', views.AgenteView.as_view(), name='agente'),
    path('agentes/<int:pk>/guion/', views.GuionView.as_view(), name='guion'),
    path('agentes/<int:pk>/prompt/', views.PromptView.as_view(), name='prompt'),
    path('numeros/', views.NumerosView.as_view(), name='numeros'),
    path('campanias/', views.CampaniasView.as_view(), name='campanias'),
    path('campanias/nueva/', views.CampaniaEditarView.as_view(), name='campania_nueva'),
    path('campanias/<int:pk>/', views.CampaniaDetalleView.as_view(), name='campania'),
    path('campanias/<int:pk>/editar/', views.CampaniaEditarView.as_view(), name='campania_editar'),
    path('llamadas/', views.LlamadasView.as_view(), name='llamadas'),
    path('llamadas/<int:pk>/', views.LlamadaView.as_view(), name='llamada'),
    path('oportunidad/<int:pk>/llamar/', views.LlamarOportunidadView.as_view(), name='llamar_oportunidad'),
    path('config/', views.ConfigView.as_view(), name='config'),
    path('vapi/<str:token>/', views.WebhookView.as_view(), name='webhook'),
]
