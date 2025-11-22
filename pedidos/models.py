from django.db import models
from decimal import Decimal
from datetime import timedelta, datetime, timezone
from django.db.models import Sum
from clientes.models import Cliente
from productos.models import Producto


class Pedido(models.Model):
    # ------------------- Pedido / estados -------------------
    ESTADOS = (
        ('pendiente', 'pendiente'),
        ('confirmado', 'confirmado'),
        ('cancelado', 'cancelado'),
        ('entregado', 'entregado'),
    )

    # Tipo de entrega
    TIPO_ENTREGA = (
        ('retiro', 'Retira en el local'),
        ('envio', 'Envío a domicilio'),
    )

    # Costo del flete (el admin lo escribirá a mano)
    costo_flete = models.DecimalField(max_digits=12, decimal_places=2, default=0)

    cliente = models.ForeignKey(
        Cliente,
        on_delete=models.PROTECT,
        related_name='pedidos'
    )
    estado = models.CharField(
        max_length=20,
        choices=ESTADOS,
        default='pendiente'
    )

    fecha_hora_evento = models.DateTimeField(null=True, blank=True)
    fecha_hora_devolucion = models.DateTimeField(null=True, blank=True)

    # CAMPOS DE ENTREGA
    tipo_entrega = models.CharField(
        max_length=20,
        choices=TIPO_ENTREGA,
        default='retiro',
        help_text="Si el cliente retira o se entrega a domicilio"
    )
    direccion_evento = models.CharField(
        max_length=255,
        blank=True,
        help_text="Dirección donde se hace el evento / entrega"
    )
    referencia_entrega = models.CharField(
        max_length=255,
        blank=True,
        help_text="Referencia adicional para la entrega (piso, depto, etc.)"
    )

    # ------------------- Montos base -------------------
    total = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    
    # ⚠️ DEPRECADO - Estos campos ya NO se usan, los pagos están en modelo Pago
    # Se mantienen por compatibilidad pero NO grabar datos nuevos acá
    senia = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    forma_pago = models.CharField(max_length=40, blank=True)
    comprobante_url = models.URLField(blank=True)
    comprobante_file = models.ImageField(
        upload_to='comprobantes/senia/',
        null=True,
        blank=True
    )

    # ------------------- Ítems -------------------
    productos = models.ManyToManyField(
        Producto,
        through='DetPedido',
        related_name='pedidos',
        blank=True
    )

    # ------------------- GARANTÍA -------------------
    garantia_monto = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=0
    )
    garantia_tipo = models.CharField(
        max_length=20,
        choices=(
            ('dni', 'dni'),
            ('servicio', 'servicio'),
            ('otro', 'otro')
        ),
        default='dni'
    )
    garantia_estado = models.CharField(
        max_length=20,
        choices=(
            ('pendiente', 'pendiente'),
            ('devuelta', 'devuelta'),
            ('descontada', 'descontada'),
            ('recibida', 'recibida')
        ),
        default='pendiente'
    )

    garantia_dni_url = models.URLField(blank=True)
    garantia_dni_file = models.ImageField(
        upload_to='comprobantes/garantia/dni/',
        null=True,
        blank=True
    )
    garantia_serv_url = models.URLField(blank=True)
    garantia_serv_file = models.ImageField(
        upload_to='comprobantes/garantia/servicio/',
        null=True,
        blank=True
    )
    garantia_otro_url = models.URLField(blank=True)
    garantia_otro_file = models.ImageField(
        upload_to='comprobantes/garantia/otro/',
        null=True,
        blank=True
    )

    garantia_descuento = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=0
    )
    garantia_motivo = models.CharField(max_length=255, blank=True)

    creado_en = models.DateTimeField(auto_now_add=True)

    # ------------------- PROPIEDADES DE PAGOS (NUEVAS) -------------------
    
    @property
    def total_pagos(self):
        """
        Suma TODOS los pagos de tipo SENIA y SALDO asociados a este pedido.
        Consulta la tabla Pago en lugar del campo obsoleto 'senia'.
        """
        pagos = self.pagos.filter(
            tipo_pago__in=['SENIA', 'SALDO'],
            sentido='INGRESO'
        ).aggregate(total=Sum('monto'))['total']
        return pagos or Decimal('0')

    @property
    def saldo_pendiente(self):
        """
        Saldo pendiente = Total del pedido - Pagos realizados
        NO incluye la garantía porque es un concepto aparte.
        
        Ejemplo:
        - Pedido: $1000
        - Pagó seña: $300
        - Saldo pendiente: $700
        """
        return max(
            self.total - self.total_pagos,
            Decimal('0')
        )

    @property
    def saldo(self):
        """Alias por compatibilidad con código existente"""
        return self.saldo_pendiente

    @property
    def garantia_pagada(self):
        """Cuánto se ha pagado de la garantía"""
        pagos = self.pagos.filter(
            tipo_pago='GARANTIA',
            sentido='INGRESO'
        ).aggregate(total=Sum('monto'))['total']
        return pagos or Decimal('0')

    @property
    def garantia_saldo_pendiente(self):
        """
        Cuánto falta pagar de la garantía.
        
        Ejemplo:
        - Garantía: $150
        - Pagó: $100
        - Falta: $50
        """
        if self.garantia_monto == 0:
            return Decimal('0')
        
        return max(
            self.garantia_monto - self.garantia_pagada,
            Decimal('0')
        )

    @property
    def total_a_pagar(self):
        """
        Total que el cliente debe pagar = Pedido + Garantía.
        
        Ejemplo:
        - Pedido: $1000
        - Garantía: $150
        - Total a pagar: $1150
        """
        return self.total + self.garantia_monto

    @property
    def saldo_total_pendiente(self):
        """
        Saldo pendiente total incluyendo pedido Y garantía.
        Este es el número que debe mostrarse en Caja/Pagos.
        
        Ejemplo:
        - Pedido: $1000, pagó $300 → falta $700
        - Garantía: $150, pagó $0 → falta $150
        - Saldo total pendiente: $850
        """
        return self.saldo_pendiente + self.garantia_saldo_pendiente

    @property
    def esta_totalmente_pagado(self):
        """True si el pedido y la garantía están 100% pagados"""
        return self.saldo_total_pendiente == 0

    @property
    def porcentaje_pagado(self):
        """Porcentaje del total que se ha pagado (pedido + garantía)"""
        if self.total_a_pagar == 0:
            return Decimal('100')
        
        pagado = self.total_pagos + self.garantia_pagada
        return (pagado / self.total_a_pagar * 100).quantize(Decimal('0.01'))

    # ------------------- Propiedades útiles (existentes) -------------------
    
    @property
    def total_cargos(self):
        """Cargos adicionales (ej: flete, extras)"""
        return self.costo_flete

    @property
    def garantia_comprobante_provisto(self) -> bool:
        return any([
            self.garantia_dni_url, self.garantia_dni_file,
            self.garantia_serv_url, self.garantia_serv_file,
            self.garantia_otro_url, self.garantia_otro_file,
        ])

    def can_delete(self) -> bool:
        return self.estado in ('entregado', 'cancelado')

    def can_edit(self) -> bool:
        if not self.fecha_hora_evento:
            return True
        now = datetime.now(timezone.utc) if self.fecha_hora_evento.tzinfo else datetime.utcnow()
        return (self.fecha_hora_evento - now) >= timedelta(hours=72)

    def __str__(self):
        return f"Pedido #{self.pk} — {self.cliente}"

    def calcular_garantia(self):
        """Calcula automáticamente la garantía como 15% del total"""
        if self.garantia_monto == 0:
            self.garantia_monto = self.total * Decimal('0.15')
        self.save()


class DetPedido(models.Model):
    pedido = models.ForeignKey(
        Pedido,
        on_delete=models.CASCADE,
        related_name='detalles'
    )
    producto = models.ForeignKey(Producto, on_delete=models.PROTECT)
    cantidad = models.PositiveIntegerField()
    precio_unit = models.DecimalField(max_digits=10, decimal_places=2)

    @property
    def subtotal(self):
        return self.cantidad * self.precio_unit

    def __str__(self):
        return f"DetPedido #{self.pk} ({self.producto}) x{self.cantidad}"