import json
from decimal import Decimal

from rest_framework.views import APIView
from rest_framework.parsers import JSONParser, MultiPartParser, FormParser
from rest_framework.response import Response
from rest_framework import status, viewsets, filters
from rest_framework.permissions import IsAuthenticated

from .serializers import (
    PedidoCreateSerializer,
    PedidoOutSerializer,
    PedidoDetailSerializer,
    PedidoUpdateSerializer,
)
from pedidos.services import crear_pedido_y_alquiler, cancelar_pedido
from alquileres.serializers import AlquilerSerializer
from .models import Pedido


# =========================================================
# CREAR PEDIDO
# =========================================================
class PedidoCreateView(APIView):
    parser_classes = [JSONParser, MultiPartParser, FormParser]
    permission_classes = [IsAuthenticated]

    def post(self, request):
        # ============================================
        # 1. VERIFICAR CAJA ABIERTA
        # ============================================
        from caja.models import Caja
        caja_abierta = Caja.objects.filter(estado='ABIERTA').first()
        if not caja_abierta:
            return Response(
                {
                    "error": "No se pueden crear pedidos sin una caja abierta",
                    "detail": "Por favor, abre una caja antes de crear pedidos. Ve a Gestión de Caja."
                },
                status=status.HTTP_400_BAD_REQUEST
            )

        # ============================================
        # 2. PREPARAR DATOS
        # ============================================
        data = request.data.copy()

        # Convertir items JSON string
        if isinstance(data.get("items"), str):
            try:
                data["items"] = json.loads(data["items"])
            except Exception:
                return Response(
                    {"detail": "Formato inválido de 'items'."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        # ============================================
        # 3. VALIDAR DATOS
        # ============================================
        s = PedidoCreateSerializer(data=data)
        s.is_valid(raise_exception=True)

        # ============================================
        # 4. EXTRAER DATOS DE PAGO
        # ============================================
        senia = s.validated_data.get("senia")
        forma_pago = (s.validated_data.get("forma_pago") or "").upper()
        comprobante_url = s.validated_data.get("comprobante_url") or ""
        comprobante_file = request.FILES.get("comprobante_file")

        # Convertir monto de seña
        try:
            monto_senia = Decimal(str(senia)) if senia not in (None, "", 0) else Decimal("0")
        except (ValueError, TypeError, Exception):
            monto_senia = Decimal("0")

        # ============================================
        # 5. CREAR PEDIDO + ALQUILER
        # ============================================
        # Pasamos los datos de seña para compatibilidad, 
        # pero NO se guardarán en pedido.senia
        ped, alq = crear_pedido_y_alquiler(
            cliente_id=s.validated_data["cliente_id"],
            items=s.validated_data["items"],
            fecha_hora_evento=s.validated_data["fecha_hora_evento"],
            fecha_hora_devolucion=s.validated_data["fecha_hora_devolucion"],
            senia=senia,  # Solo para referencia
            forma_pago=forma_pago,
            comprobante_url=comprobante_url,
            comprobante_file=comprobante_file,
        )

        # ============================================
        # 6. COMPLETAR GARANTÍA
        # ============================================
        for field in [
            "garantia_monto",
            "garantia_tipo",
            "garantia_estado",
            "garantia_dni_url",
            "garantia_serv_url",
            "garantia_otro_url",
        ]:
            val = s.validated_data.get(field, None)
            if val not in (None, ""):
                setattr(ped, field, val)

        # Archivos garantía
        files = {
            "garantia_dni_file": request.FILES.get("garantia_dni_file"),
            "garantia_serv_file": request.FILES.get("garantia_serv_file"),
            "garantia_otro_file": request.FILES.get("garantia_otro_file"),
        }
        for model_field, f in files.items():
            if f:
                setattr(ped, model_field, f)

        # ============================================
        # 7. ENTREGA Y FLETE
        # ============================================
        ped.tipo_entrega = s.validated_data.get("tipo_entrega", "retiro")
        ped.direccion_evento = s.validated_data.get("direccion_evento", "")
        ped.referencia_entrega = s.validated_data.get("referencia_entrega", "")
        ped.costo_flete = s.validated_data.get("costo_flete", 0)

        ped.save()

        # ============================================
        # 8. VALIDAR Y REGISTRAR SEÑA EN MODELO PAGO
        # ============================================
        from pagos.models import Pago

        # Determinar método de pago
        if "TRANS" in forma_pago:
            metodo_pago = "TRANSFERENCIA"
        else:
            metodo_pago = "EFECTIVO"

        # Validar que la seña no sea mayor al total
        if monto_senia > ped.total_a_pagar:
            # Si ya se creó el pedido, habría que manejarlo
            # Por ahora solo devolvemos error
            return Response(
                {
                    "error": "La seña no puede ser mayor al total a pagar",
                    "detail": f"Total a pagar: ${ped.total_a_pagar}, Seña: ${monto_senia}",
                    "pedido_id": ped.id
                },
                status=status.HTTP_400_BAD_REQUEST
            )

        # Crear registro de pago si hay seña
        if monto_senia > 0:
            pago_senia = Pago.objects.create(
                pedido=ped,
                cliente=ped.cliente,
                caja=caja_abierta,
                tipo_pago="SENIA",
                sentido="INGRESO",
                monto=monto_senia,
                metodo_pago=metodo_pago,
                comprobante_pago=comprobante_url,
                notas="Seña registrada al crear el pedido",
            )

        # ============================================
        # 9. RETORNAR RESPUESTA
        # ============================================
        return Response(
            {
                "pedido": PedidoDetailSerializer(
                    ped, context={"request": request}
                ).data,
                "alquiler": AlquilerSerializer(
                    alq, context={"request": request}
                ).data,
            },
            status=status.HTTP_201_CREATED,
        )


# =========================================================
# REGISTRAR PAGO ADICIONAL (NUEVO)
# =========================================================
class PedidoRegistrarPagoView(APIView):
    """
    Endpoint para registrar pagos adicionales a un pedido.
    Útil para pagar saldo, garantía, o cualquier pago posterior.
    
    POST /api/pedidos/{id}/registrar-pago/
    {
        "tipo_pago": "SALDO",  // o "GARANTIA"
        "monto": 500,
        "metodo_pago": "EFECTIVO",  // o "TRANSFERENCIA"
        "comprobante_pago": "...",
        "notas": "Pago de saldo"
    }
    """
    permission_classes = [IsAuthenticated]

    def post(self, request, pk):
        from pagos.models import Pago
        from caja.models import Caja

        # Verificar que existe el pedido
        try:
            pedido = Pedido.objects.get(pk=pk)
        except Pedido.DoesNotExist:
            return Response(
                {"error": "Pedido no encontrado"},
                status=status.HTTP_404_NOT_FOUND
            )

        # Verificar caja abierta
        caja_abierta = Caja.objects.filter(estado='ABIERTA').first()
        if not caja_abierta:
            return Response(
                {
                    "error": "No hay una caja abierta",
                    "detail": "Debes abrir una caja para registrar pagos"
                },
                status=status.HTTP_400_BAD_REQUEST
            )

        # Validar datos
        tipo_pago = request.data.get("tipo_pago")
        monto = request.data.get("monto")
        metodo_pago = request.data.get("metodo_pago", "EFECTIVO")
        comprobante = request.data.get("comprobante_pago", "")
        notas = request.data.get("notas", "")

        if not tipo_pago or tipo_pago not in ["SALDO", "GARANTIA"]:
            return Response(
                {"error": "tipo_pago debe ser 'SALDO' o 'GARANTIA'"},
                status=status.HTTP_400_BAD_REQUEST
            )

        try:
            monto = Decimal(str(monto))
            if monto <= 0:
                raise ValueError
        except (ValueError, TypeError):
            return Response(
                {"error": "El monto debe ser un número positivo"},
                status=status.HTTP_400_BAD_REQUEST
            )

        # Validar que no se pague de más
        if tipo_pago == "SALDO":
            if monto > pedido.saldo_pendiente:
                return Response(
                    {
                        "error": "El monto excede el saldo pendiente del pedido",
                        "saldo_pendiente": str(pedido.saldo_pendiente),
                        "monto_recibido": str(monto)
                    },
                    status=status.HTTP_400_BAD_REQUEST
                )
        elif tipo_pago == "GARANTIA":
            if monto > pedido.garantia_saldo_pendiente:
                return Response(
                    {
                        "error": "El monto excede el saldo pendiente de la garantía",
                        "garantia_pendiente": str(pedido.garantia_saldo_pendiente),
                        "monto_recibido": str(monto)
                    },
                    status=status.HTTP_400_BAD_REQUEST
                )

        # Crear el pago
        pago = Pago.objects.create(
            pedido=pedido,
            cliente=pedido.cliente,
            caja=caja_abierta,
            tipo_pago=tipo_pago,
            sentido="INGRESO",
            monto=monto,
            metodo_pago=metodo_pago,
            comprobante_pago=comprobante,
            notas=notas or f"Pago de {tipo_pago.lower()} registrado manualmente"
        )

        # Actualizar estado de garantía si está completa
        if tipo_pago == "GARANTIA" and pedido.garantia_saldo_pendiente == 0:
            pedido.garantia_estado = "recibida"
            pedido.save()

        return Response(
            {
                "success": True,
                "pago_id": pago.id_pago,
                "mensaje": f"Pago de ${monto} registrado correctamente",
                "saldo_pendiente": str(pedido.saldo_pendiente),
                "garantia_pendiente": str(pedido.garantia_saldo_pendiente),
                "saldo_total_pendiente": str(pedido.saldo_total_pendiente),
                "pedido": PedidoDetailSerializer(pedido, context={"request": request}).data
            },
            status=status.HTTP_201_CREATED
        )


# =========================================================
# CANCELAR PEDIDO
# =========================================================
class PedidoCancelarView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, pk):
        ped = cancelar_pedido(pk)
        return Response(
            PedidoDetailSerializer(ped, context={"request": request}).data
        )


# =========================================================
# CRUD COMPLETO DE PEDIDOS
# =========================================================
class PedidoViewSet(viewsets.ModelViewSet):
    permission_classes = [IsAuthenticated]
    parser_classes = [JSONParser, MultiPartParser, FormParser]

    queryset = (
        Pedido.objects
        .select_related("cliente")
        .prefetch_related("detalles__producto", "pagos")
        .order_by("-id")
    )

    filter_backends = [filters.OrderingFilter, filters.SearchFilter]
    ordering_fields = ["id", "fecha_hora_evento", "fecha_hora_devolucion", "creado_en"]
    search_fields = ["cliente__nombre", "cliente__apellido", "estado"]

    def get_serializer_class(self):
        if self.action == "retrieve":
            return PedidoDetailSerializer
        elif self.action in ("update", "partial_update"):
            return PedidoUpdateSerializer
        return PedidoOutSerializer

    def get_serializer_context(self):
        context = super().get_serializer_context()
        context["request"] = self.request
        return context

    def update(self, request, *args, **kwargs):
        return self._actualizar_y_devolver_detalle(
            request, partial=False, *args, **kwargs
        )

    def partial_update(self, request, *args, **kwargs):
        return self._actualizar_y_devolver_detalle(
            request, partial=True, *args, **kwargs
        )

    def _actualizar_y_devolver_detalle(self, request, partial, *args, **kwargs):
        instance = self.get_object()
        serializer = PedidoUpdateSerializer(
            instance, data=request.data, partial=partial
        )
        serializer.is_valid(raise_exception=True)
        serializer.save()

        detalle = PedidoDetailSerializer(
            instance, context={"request": request}
        ).data
        return Response(detalle, status=status.HTTP_200_OK)

    def destroy(self, request, *args, **kwargs):
        pedido = self.get_object()

        if not pedido.can_delete():
            return Response(
                {
                    "detail": "Este pedido no puede eliminarse. Solo los pedidos cancelados o entregados pueden borrarse."
                },
                status=status.HTTP_405_METHOD_NOT_ALLOWED,
            )

        pedido_id = pedido.id
        pedido.delete()
        return Response(
            {"detail": f"Pedido #{pedido_id} eliminado correctamente."},
            status=status.HTTP_204_NO_CONTENT,
        )