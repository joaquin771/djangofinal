from decimal import Decimal
from rest_framework import viewsets, status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework.decorators import action
from django.db.models import Count, Sum
from django.db import transaction # Importación necesaria para el nuevo método

from .models import Alquiler, DetAlquiler
from .serializers import (
    AlquilerSerializer,
    DetAlquilerSerializer,
    AlquilerGarantiaUpdateSerializer,
    CobroGarantiaSerializer, # Asumo que este serializer es necesario
)
from pedidos.services import entregar_alquiler # Asumo que este servicio existe
from pedidos.models import Pedido
from incidentes.models import Incidente
from pagos.models import Pago


class AlquilerViewSet(viewsets.ModelViewSet):
    permission_classes = [IsAuthenticated]
    serializer_class = AlquilerSerializer

    def get_queryset(self):
        qs = (
            Alquiler.objects
            .annotate(items_count=Count('items'))
            .prefetch_related('items__producto')
            .select_related('cliente_fk', 'pedido')
            .order_by('-creado_en')
        )
        estado = self.request.query_params.get('estado')
        if estado:
            qs = qs.filter(estado=estado)
        return qs

    def destroy(self, request, *args, **kwargs):
        instance = self.get_object()
        hay_abiertos = Incidente.objects.filter(
            det_alquiler__alquiler=instance,
            estado_incidente='abierto'
        ).exists()
        if hay_abiertos:
            return Response(
                {"detail": "No puede borrarse: existen incidentes abiertos."},
                status=status.HTTP_409_CONFLICT
            )
        return super().destroy(request, *args, **kwargs)

    # === Endpoint para obtener resumen del alquiler (Original) ===
    @action(detail=True, methods=['get'], url_path='resumen')
    def resumen(self, request, pk=None):
        """Obtiene un resumen completo del alquiler"""
        alq = self.get_object()
        
        # Calcular totales
        total_alquiler = Decimal('0')
        for item in alq.items.all():
            total_alquiler += Decimal(str(item.cantidad)) * Decimal(str(item.precio_unit))
        
        # ... (El resto del código de resumen, sin cambios)
        # Calcular costo de incidentes (omito para brevedad, pero mantenlo)
        
        costo_incidentes = Decimal('0')
        incidentes = Incidente.objects.filter(
            det_alquiler__alquiler=alq,
            estado_incidente='resuelto',
            resultado_final='repuesto',
        ).select_related('det_alquiler')
        
        for inc in incidentes:
            qty = Decimal(str(inc.cantidad_repuesta or inc.cantidad_afectada or 0))
            det = inc.det_alquiler
            precio = Decimal(str(
                getattr(det, 'precio_unit', getattr(det, 'precio_unitario', 0)) or 0
            ))
            costo_incidentes += qty * precio
        
        # Obtener garantía
        garantia = Decimal(str(alq.garantia_monto_cobrado or 0))
        if not garantia and alq.pedido:
            garantia = Decimal(str(getattr(alq.pedido, 'garantia_monto', 0) or 0))
        
        # Datos del pedido si existe (obtener la seña REAL desde la tabla Pago)
        senia = Decimal('0')
        forma_pago = ""
        if alq.pedido:
            senia = (
                Pago.objects.filter(
                    pedido=alq.pedido, tipo_pago='SENIA', sentido='INGRESO'
                ).aggregate(total=Sum('monto'))['total'] or Decimal('0')
            )
            forma_pago = getattr(alq.pedido, 'forma_pago', '') or ""
        
        # Calcular saldo pendiente
        saldo_pendiente = total_alquiler - senia
        
        # Verificar incidentes abiertos
        incidentes_abiertos = Incidente.objects.filter(
            det_alquiler__alquiler=alq,
            estado_incidente='abierto'
        ).count()
        
        # Puede finalizar si no está entregado/finalizado y no hay incidentes abiertos
        puede_finalizar = (
            alq.estado in ['pendiente', 'confirmado'] 
            and incidentes_abiertos == 0
        )
        
        return Response({
            'alquiler_id': alq.id,
            'cliente': alq.cliente or (alq.cliente_fk.nombre if alq.cliente_fk else "Sin cliente"),
            'estado': alq.estado,
            'garantia_estado': alq.garantia_estado,
            'totales': {
                'total_alquiler': float(total_alquiler),
                'senia_pagada': float(senia),
                'saldo_pendiente': float(saldo_pendiente),
                'garantia_cobrada': float(garantia),
                'costo_incidentes': float(costo_incidentes),
            },
            'forma_pago': forma_pago,
            'incidentes_abiertos': incidentes_abiertos,
            'puede_finalizar': puede_finalizar,
        })
        
    # --- NUEVO MÉTODO SOLUCIONADO ---
    @action(detail=True, methods=['post'], url_path='cobrar_saldo')
    def cobrar_saldo(self, request, pk=None):
        """
        Calcula el saldo pendiente (Total Alquiler - Seña) y registra el pago.
        
        Body esperado:
        {
            "metodo_pago": "EFECTIVO" | "TRANSFERENCIA",
            "monto_pagado": 123.45
        }
        """
        alq = self.get_object()
        
        # === VALIDACIONES INICIALES ===
        if not alq.pedido_id:
            return Response(
                {'detail': 'Este alquiler no está vinculado a un pedido.'},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        ESTADOS_PERMITIDOS = ['entregado', 'confirmado', 'pendiente']
        if alq.estado not in ESTADOS_PERMITIDOS:
            return Response(
                {
                    'detail': f'El alquiler ya fue finalizado o cancelado. Estado actual: {alq.estado}',
                    'estado_actual': alq.estado
                },
                status=status.HTTP_400_BAD_REQUEST
            )
        
        # === CÁLCULO DEL TOTAL Y SALDO ===
        # 1. Calcular el total del alquiler
        total_alquiler = Decimal('0')
        for item in alq.items.all():
            total_alquiler += Decimal(str(item.cantidad)) * Decimal(str(item.precio_unit))
        
        # 2. Obtener la seña pagada del pedido desde la tabla Pago
        senia_pagada = (
            Pago.objects.filter(
                pedido=alq.pedido, tipo_pago='SENIA', sentido='INGRESO'
            ).aggregate(total=Sum('monto'))['total'] or Decimal('0')
        )
        
        # 3. Calcular el saldo pendiente (AQUÍ SE APLICA EL DESCUENTO)
        saldo_a_cobrar = total_alquiler - senia_pagada
        
        if saldo_a_cobrar <= 0:
            return Response(
                {
                    'detail': 'No hay saldo pendiente por cobrar, ya fue pagado con la seña.',
                    'total_alquiler': float(total_alquiler),
                    'seña_pagada': float(senia_pagada),
                    'saldo_pendiente': float(saldo_a_cobrar)
                },
                status=status.HTTP_400_BAD_REQUEST
            )
        
        # === VALIDACIÓN DEL PAGO ===
        monto_recibido_raw = request.data.get('monto_pagado')
        metodo = request.data.get('metodo_pago', '').upper()
        
        try:
            monto_recibido = Decimal(str(monto_recibido_raw))
        except (ValueError, TypeError, Exception):
            return Response(
                {'detail': 'El monto pagado debe ser un número válido.'},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        if monto_recibido < saldo_a_cobrar:
            return Response(
                {
                    'detail': f'El monto recibido (${monto_recibido}) es menor al saldo pendiente (${saldo_a_cobrar}).',
                    'saldo_pendiente': float(saldo_a_cobrar),
                    'faltante': float(saldo_a_cobrar - monto_recibido)
                },
                status=status.HTTP_400_BAD_REQUEST
            )
        
        METODOS_VALIDOS = ['EFECTIVO', 'TRANSFERENCIA', 'TARJETA', 'DEBITO']
        if not metodo or metodo not in METODOS_VALIDOS:
            metodo = 'EFECTIVO' 
        
        # === REGISTRO DEL PAGO ===
        cliente = alq.cliente_fk if hasattr(alq, 'cliente_fk') else None
        if not cliente and hasattr(alq.pedido, 'cliente'):
            cliente = alq.pedido.cliente
        
        try:
            with transaction.atomic():
                # Crear el registro de pago SALDO (por el monto descontado de la seña)
                pago = Pago.objects.create(
                    pedido=alq.pedido,
                    alquiler=alq,
                    cliente=cliente,
                    tipo_pago="SALDO",
                    sentido="INGRESO",
                    monto=saldo_a_cobrar,  
                    metodo_pago=metodo,
                    notas=f"Cobro de saldo restante (Total: ${total_alquiler}, Seña: ${senia_pagada}) en alquiler #{alq.id}",
                )
                
                # Actualizar el estado del alquiler si es necesario (ej: listo para entrega)
                if alq.estado in ['pendiente', 'confirmado']:
                    alq.estado = 'entregado'
                    alq.save(update_fields=['estado'])
                
                vuelto = monto_recibido - saldo_a_cobrar
                
                return Response(
                    {
                        'detail': 'Saldo pendiente cobrado exitosamente.',
                        'pago_id': pago.id,
                        'total_alquiler': float(total_alquiler),
                        'seña_descontada': float(senia_pagada),
                        'saldo_cobrado': float(saldo_a_cobrar),
                        'vuelto': float(vuelto) if vuelto > 0 else 0,
                        'nuevo_estado': alq.estado,
                    },
                    status=status.HTTP_201_CREATED
                )
        
        except Exception as e:
            return Response(
                {
                    'detail': 'Error al registrar el pago.',
                    'error': str(e)
                },
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )
    # --- FIN: NUEVO MÉTODO SOLUCIONADO ---


    # === Actualizar garantía manualmente (Original) ===
    @action(detail=True, methods=['post'], url_path='actualizar_garantia')
    def actualizar_garantia(self, request, pk=None):
        # ... Tu código original ...
        alq = self.get_object()
        if not alq.pedido_id:
            return Response(
                {'detail': 'Este alquiler no está vinculado a un pedido.'},
                status=status.HTTP_400_BAD_REQUEST
            )

        ser = AlquilerGarantiaUpdateSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        nuevo_estado = ser.validated_data['garantia_estado']

        # Actualizar pedido y alquiler
        Pedido.objects.filter(pk=alq.pedido_id).update(garantia_estado=nuevo_estado)
        alq.garantia_estado = nuevo_estado
        alq.save(update_fields=['garantia_estado'])
        
        return Response(
            {'detail': f'Garantía actualizada a "{nuevo_estado}".'},
            status=status.HTTP_200_OK
        )

    # === Calcular total de incidentes con costo (Original) ===
    @action(detail=True, methods=['get'], url_path='total_incidentes')
    def total_incidentes(self, request, pk=None):
        # ... Tu código original ...
        alq = self.get_object()
        incs = (
            Incidente.objects
            .filter(
                det_alquiler__alquiler=alq,
                estado_incidente='resuelto',
                resultado_final='repuesto',
            )
            .select_related('det_alquiler')
        )

        total = Decimal('0')
        for inc in incs:
            qty = Decimal(str(inc.cantidad_repuesta or inc.cantidad_afectada or 0))
            det = inc.det_alquiler
            pu = Decimal(str(
                getattr(det, 'precio_unit', getattr(det, 'precio_unitario', 0)) or 0
            ))
            total += qty * pu

        return Response(
            {'total_incidentes': float(total)},
            status=status.HTTP_200_OK
        )

    # === Finalizar alquiler: resuelve garantía + genera pagos (Original) ===
    @action(detail=True, methods=['post'], url_path='finalizar')
    def finalizar(self, request, pk=None):
        # ... Tu código original ...
        alq = self.get_object()

        if not alq.pedido_id:
            return Response(
                {'detail': 'Este alquiler no está vinculado a un pedido.'},
                status=status.HTTP_400_BAD_REQUEST
            )

        ped = alq.pedido

        # ¿Hay incidentes abiertos?
        if Incidente.objects.filter(
            det_alquiler__alquiler=alq,
            estado_incidente='abierto'
        ).exists():
            ped.garantia_estado = 'pendiente'
            ped.save(update_fields=['garantia_estado'])
            
            alq.garantia_estado = 'pendiente'
            if alq.estado != 'entregado':
                alq.estado = 'entregado'
            alq.save(update_fields=['estado', 'garantia_estado'])

            return Response(
                {
                    'detail': 'Hay incidentes abiertos; garantía queda pendiente.',
                    'garantia_estado': 'pendiente'
                },
                status=status.HTTP_200_OK
            )

        # ------- calcular costos de incidentes resueltos -------
        incs_resueltos = (
            Incidente.objects
            .filter(
                det_alquiler__alquiler=alq,
                estado_incidente='resuelto',
                resultado_final='repuesto',
            )
            .select_related('det_alquiler')
        )

        total_incidentes = Decimal('0')
        for inc in incs_resueltos:
            qty = Decimal(str(inc.cantidad_repuesta or inc.cantidad_afectada or 0))
            det = inc.det_alquiler
            pu = Decimal(str(
                getattr(det, 'precio_unit', getattr(det, 'precio_unitario', 0)) or 0
            ))
            total_incidentes += qty * pu

        garantia_total = Decimal(str(ped.garantia_monto or 0))
        aplicado = Decimal('0')
        devuelto = Decimal('0')

        # ------- lógica de garantía -------
        if garantia_total <= 0:
            # No había garantía registrada
            if total_incidentes > 0:
                ped.garantia_estado = 'aplicada'
                alq.garantia_estado = 'aplicada'
            else:
                ped.garantia_estado = 'devuelta'
                alq.garantia_estado = 'devuelta'
        else:
            if total_incidentes <= 0:
                # Sin daños -> devolvemos todo
                devuelto = garantia_total
                ped.garantia_estado = 'devuelta'
                alq.garantia_estado = 'devuelta'
            elif total_incidentes < garantia_total:
                # Parte a daños, parte se devuelve
                aplicado = total_incidentes
                devuelto = garantia_total - total_incidentes
                ped.garantia_estado = 'aplicada'
                alq.garantia_estado = 'aplicada'
            else:
                # Daños >= garantía -> se come todo
                aplicado = garantia_total
                devuelto = Decimal('0')
                ped.garantia_estado = 'aplicada'
                alq.garantia_estado = 'aplicada'

        ped.save(update_fields=['garantia_estado'])

        # ------- generar pagos automáticos -------
        cliente = ped.cliente if getattr(ped, "cliente_id", None) else None

        # Aplicación de garantía (solo si hubo algo aplicado)
        if aplicado > 0:
            Pago.objects.create(
                pedido=ped,
                alquiler=alq,
                cliente=cliente,
                tipo_pago="APLICACION_GARANTIA",
                sentido="INGRESO",
                monto=aplicado,
                metodo_pago="EFECTIVO",
                notas=f"Garantía aplicada a incidentes en alquiler #{alq.id}",
                estado_garantia="APLICADA",
            )

        # Devolución de garantía (egreso)
        if devuelto > 0:
            Pago.objects.create(
                pedido=ped,
                alquiler=alq,
                cliente=cliente,
                tipo_pago="DEVOLUCION_GARANTIA",
                sentido="EGRESO",
                monto=devuelto,
                metodo_pago="EFECTIVO",
                notas=f"Devolución de garantía alquiler #{alq.id}",
                estado_garantia="DEVUELTA",
            )

        # ------- marcar alquiler finalizado -------
        alq.estado = 'finalizado'
        if hasattr(alq, 'finalizado_en'):
            from django.utils import timezone
            alq.finalizado_en = timezone.now()
        alq.save(update_fields=['estado', 'garantia_estado', 'finalizado_en'] if hasattr(alq, 'finalizado_en') else ['estado', 'garantia_estado'])

        return Response(
            {
                'detail': 'Alquiler finalizado y garantía resuelta.',
                'garantia_total': float(garantia_total),
                'total_incidentes': float(total_incidentes),
                'aplicado_a_incidentes': float(aplicado),
                'devuelto_al_cliente': float(devuelto),
                'garantia_estado': ped.garantia_estado,
            },
            status=status.HTTP_200_OK
        )


class DetAlquilerViewSet(viewsets.ModelViewSet):
    permission_classes = [IsAuthenticated]
    serializer_class = DetAlquilerSerializer

    def get_queryset(self):
        qs = DetAlquiler.objects.select_related('alquiler', 'producto')
        alq = self.request.query_params.get('alquiler')
        if alq:
            qs = qs.filter(alquiler_id=alq)
        return qs


class AlquilerEntregarView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, pk):
        alq = entregar_alquiler(pk)
        return Response(AlquilerSerializer(alq).data, status=status.HTTP_200_OK)