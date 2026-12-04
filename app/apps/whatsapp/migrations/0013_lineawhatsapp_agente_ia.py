import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [('agente', '0009_varios_agentes'), ('whatsapp', '0012_conversacion_continua_de')]

    operations = [
        migrations.AddField('lineawhatsapp', 'agente_ia', models.ForeignKey(
            blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='lineas',
            to='agente.configagente', verbose_name='Qué agente la atiende')),
    ]
