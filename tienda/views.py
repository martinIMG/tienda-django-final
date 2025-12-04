from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth import login, logout
from django.contrib.auth.decorators import login_required
from django.conf import settings
from django.db.models import Q, F
import operator
from functools import reduce
import mercadopago 

from .models import Producto, Carrito, CarritoProducto, Pedido, DetallePedido, Categoria
from .forms import LoginUsuarioForm, RegistroUsuarioForm

# ---------------------------------------------------
#  VISTAS PÚBLICAS (Catálogo y Detalles)
# ---------------------------------------------------

def catalogo(request):
    query = request.GET.get('q')
    productos = Producto.objects.all()

    if query:
        palabras = query.split()
        filtros = []
        for palabra in palabras:
            filtros.append(
                Q(nombre__icontains=palabra) | 
                Q(descripcion__icontains=palabra) |
                Q(categoria__nombre__icontains=palabra)
            )
        if filtros:
            productos = productos.filter(reduce(operator.and_, filtros))
    
    return render(request, 'catalogo.html', {'productos': productos})

def catalogo_por_categoria(request, categoria_id):
    categoria = get_object_or_404(Categoria, id=categoria_id)
    productos = Producto.objects.filter(categoria=categoria)
    return render(request, 'catalogo.html', {'productos': productos})

def detalle_producto(request, producto_id):
    producto = get_object_or_404(Producto, id=producto_id)
    return render(request, 'detalle_producto.html', {'p': producto})

# ---------------------------------------------------
#  GESTIÓN DEL CARRITO
# ---------------------------------------------------

def agregar_al_carrito(request, producto_id):
    producto = get_object_or_404(Producto, id=producto_id)

    try:
        if request.user.is_authenticated:
            carrito, created = Carrito.objects.get_or_create(usuario=request.user)
        else:
            if not request.session.session_key:
                request.session.create()
            session_id = request.session.session_key
            carrito, created = Carrito.objects.get_or_create(id_sesion=session_id)
        
        # Lógica: Si ya existe, no lo duplica (para ropa única)
        item, created = CarritoProducto.objects.get_or_create(
            carrito=carrito,
            producto=producto
        )
    except Exception as e:
        print(f"Error crítico agregando al carrito: {e}")

    return redirect('catalogo')

def ver_carrito(request):
    try:
        if request.user.is_authenticated:
            carrito = Carrito.objects.get(usuario=request.user)
        else:
            session_id = request.session.session_key
            carrito = Carrito.objects.get(id_sesion=session_id)
        
        items = carrito.carritoproducto_set.all()
        total = sum(item.producto.precio * item.cantidad for item in items)
    
    except Carrito.DoesNotExist:
        items = []
        total = 0

    return render(request, 'carrito.html', {'items': items, 'total': total})

def eliminar_item(request, producto_id):
    try:
        if request.user.is_authenticated:
            carrito = Carrito.objects.get(usuario=request.user)
        else:
            carrito = Carrito.objects.get(id_sesion=request.session.session_key)
        
        producto = get_object_or_404(Producto, id=producto_id)
        item = CarritoProducto.objects.get(carrito=carrito, producto=producto)
        item.delete()
    except Exception as e:
        print(f"Error eliminando item: {e}")

    return redirect('ver_carrito')

# ---------------------------------------------------
#  FLUJO DE PAGO (Checkout -> MP -> Éxito)
# ---------------------------------------------------

def checkout(request):
    """
    Paso 1 del pago: Formulario de Dirección.
    Guarda los datos en la sesión temporalmente.
    """
    if request.method == 'POST':
        request.session['datos_envio'] = {
            'direccion': request.POST.get('direccion'),
            'telefono': request.POST.get('telefono')
        }
        return redirect('procesar_compra')
    
    return render(request, 'checkout.html')

def procesar_compra(request):
    """
    Paso 2 del pago: Generar Link de Mercado Pago.
    Usa URLs dinámicas para funcionar en Local y en Producción.
    """
    # 1. Obtener Carrito
    if request.user.is_authenticated:
        carrito = Carrito.objects.get(usuario=request.user)
    else:
        if not request.session.session_key:
            return redirect('catalogo')
        carrito = Carrito.objects.get(id_sesion=request.session.session_key)

    items = carrito.carritoproducto_set.all()
    if not items:
        return redirect('catalogo')

    # 2. Configurar SDK
    sdk = mercadopago.SDK(settings.MERCADO_PAGO_TOKEN)
    
    # 3. Formatear Items para MP (Integers obligatorios)
    items_mp = []
    for item in items:
        items_mp.append({
            "title": item.producto.nombre,
            "quantity": int(item.cantidad),
            "currency_id": "CLP",
            "unit_price": int(item.producto.precio)
        })

    # 4. Datos del Comprador (Requisito Sandbox)
    if request.user.is_authenticated and request.user.email:
        email_comprador = request.user.email
    else:
        email_comprador = "cliente_generico@prueba.com"

    # 5. URLs de Retorno DINÁMICAS (La clave profesional)
    # Esto genera automáticamente https://tudominio.com/pago-exitoso/
    url_exito = request.build_absolute_uri('/pago-exitoso/')
    url_fallo = request.build_absolute_uri('/pago-fallido/')

    preference_data = {
        "items": items_mp,
        "payer": {
            "email": email_comprador
        },
        "back_urls": {
            "success": url_exito,
            "failure": url_fallo,
            "pending": url_fallo
        },
        "auto_return": "approved", # Vuelve automático al terminar
    }

    # 6. Crear Preferencia
    try:
        preference_response = sdk.preference().create(preference_data)
        preference = preference_response["response"]
        
        if "init_point" not in preference:
             # Si MP rechaza, lanzamos error visible para depurar
             raise Exception(f"MP Rechazo: {preference_response}")

        return redirect(preference["init_point"])
        
    except Exception as e:
        print(f"❌ Error generando pago: {e}")
        # En producción, podrías redirigir a una página de error amigable
        return redirect('catalogo')

def pago_exitoso(request):
    """
    Paso 3 del pago: Retorno exitoso.
    Crea el pedido, guarda dirección, baja stock y vacía carrito.
    """
    try:
        if request.user.is_authenticated:
            carrito = Carrito.objects.get(usuario=request.user)
        else:
            carrito = Carrito.objects.get(id_sesion=request.session.session_key)
            
        items = carrito.carritoproducto_set.all()
        
        # Evitar duplicar si el usuario recarga
        if not items:
             return render(request, 'exito.html', {'id_pedido': 'N/A'})

        total_venta = sum(item.producto.precio * item.cantidad for item in items)
        
        # Recuperar Dirección de la sesión
        datos_envio = request.session.get('datos_envio', {})
        
        # Crear Pedido Base
        pedido = Pedido.objects.create(
            usuario=request.user if request.user.is_authenticated else None,
            total=total_venta,
            estado='PAGADO',
            direccion=datos_envio.get('direccion', 'Retiro en Tienda'),
            telefono=datos_envio.get('telefono', 'Sin teléfono')
        )

        # Crear Detalle y Actualizar Stock (Atómico)
        for item in items:
            DetallePedido.objects.create(
                pedido=pedido,
                producto=item.producto,
                cantidad=item.cantidad,
                precio_unitario=item.producto.precio
            )
            # F() evita condiciones de carrera en el stock
            producto_a_actualizar = item.producto
            producto_a_actualizar.stock = F('stock') - item.cantidad
            producto_a_actualizar.save()

        # Limpieza Final
        carrito.carritoproducto_set.all().delete() # Vaciar carrito
        if 'datos_envio' in request.session: 
            del request.session['datos_envio'] # Borrar datos temporales
        
        return render(request, 'exito.html', {'id_pedido': pedido.id})

    except Exception as e:
        print(f"Error procesando éxito: {e}")
        return redirect('catalogo')

def pago_fallido(request):
    return render(request, 'catalogo.html', {'mensaje': 'El pago no se pudo completar.'})    

# ---------------------------------------------------
#  VISTAS DE AUTENTICACIÓN
# ---------------------------------------------------

def registro(request):
    if request.method == 'POST':
        form = RegistroUsuarioForm(request.POST)
        if form.is_valid():
            user = form.save()
            login(request, user)
            return redirect('catalogo')
    else:
        form = RegistroUsuarioForm()
    return render(request, 'registro.html', {'form': form})

def login_usuario(request):
    if request.method == 'POST':
        form = LoginUsuarioForm(request, data=request.POST)
        if form.is_valid():
            user = form.get_user()
            login(request, user)
            return redirect('catalogo')
    else:
        form = LoginUsuarioForm()
    return render(request, 'login.html', {'form': form})

def logout_usuario(request):
    logout(request)
    return redirect('catalogo')

@login_required
def mis_pedidos(request):
    pedidos = Pedido.objects.filter(usuario=request.user).order_by('-fecha')
    return render(request, 'mis_pedidos.html', {'pedidos': pedidos})