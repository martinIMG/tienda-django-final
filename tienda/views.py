from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth import login, logout
from django.contrib.auth.decorators import login_required
from django.conf import settings
from django.db.models import Q, F  # Importamos F para el stock seguro
import operator
from functools import reduce
import mercadopago 

# Importamos tus modelos y formularios
from .models import Producto, Carrito, CarritoProducto, Pedido, DetallePedido, Categoria
from .forms import LoginUsuarioForm, RegistroUsuarioForm # Asumo que tienes este form

# --- VISTAS DEL CATÁLOGO ---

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

# --- VISTAS DEL CARRITO ---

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
        
        item, created = CarritoProducto.objects.get_or_create(
            carrito=carrito,
            producto=producto
        )
        # Si quisieras sumar cantidad: item.cantidad += 1; item.save()

    except Exception as e:
        print(f"Error al agregar al carrito: {e}")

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
        print(f"Error al eliminar: {e}")

    return redirect('ver_carrito')

# --- LÓGICA DE MERCADO PAGO Y PAGOS ---

def procesar_compra(request):
    # 1. Obtener el carrito
    try:
        if request.user.is_authenticated:
            carrito = Carrito.objects.get(usuario=request.user)
        else:
            carrito = Carrito.objects.get(id_sesion=request.session.session_key)
    except Carrito.DoesNotExist:
        return redirect('catalogo')

    items = carrito.carritoproducto_set.all()
    if not items:
        return redirect('catalogo')

    # 2. Iniciar Mercado Pago
    sdk = mercadopago.SDK(settings.MERCADO_PAGO_TOKEN)
    
    # 3. Preparar productos
    items_mp = []
    for item in items:
        items_mp.append({
            "title": item.producto.nombre,
            "quantity": int(item.cantidad),
            "currency_id": "CLP",
            "unit_price": float(item.producto.precio)
        })

# 4. Configurar URLs de retorno (DINÁMICAS PARA PRODUCCIÓN)
    preference_data = {
        "items": items_mp,
        "back_urls": {
            "success": request.build_absolute_uri('/pago-exitoso/'),
            "failure": request.build_absolute_uri('/pago-fallido/'),
            "pending": request.build_absolute_uri('/pago-fallido/')
        },
        "auto_return": "approved",  # <--- En producción esto SÍ funcionará
    }

    # 5. Crear la preferencia y obtener el link
    try:
        preference_response = sdk.preference().create(preference_data)
        preference = preference_response["response"]
        
        # --- DEBUG: Verificamos si funcionó ---
        if "init_point" not in preference:
             print("❌ ERROR MP:", preference_response)
             return redirect('catalogo')

        return redirect(preference["init_point"])
        
    except Exception as e:
        print(f"Error Mercado Pago: {e}")
        return redirect('catalogo')

def pago_exitoso(request):
    try:
        if request.user.is_authenticated:
            carrito = Carrito.objects.get(usuario=request.user)
        else:
            carrito = Carrito.objects.get(id_sesion=request.session.session_key)
            
        items = carrito.carritoproducto_set.all()
        
        # Si el carrito ya estaba vacío (por si el usuario recarga la página de éxito)
        if not items:
             # Solo mostramos el éxito sin volver a procesar nada
             # (Opcional: podrías pasar el último pedido si lo guardaras en sesión)
             return render(request, 'exito.html', {'id_pedido': 'N/A'})

        total_venta = sum(item.producto.precio * item.cantidad for item in items)

        # 1. Crear el Pedido
        pedido = Pedido.objects.create(
            usuario=request.user if request.user.is_authenticated else None,
            total=total_venta,
            estado='PAGADO'
        )

        # 2. Mover items y BAJAR STOCK
        for item in items:
            DetallePedido.objects.create(
                pedido=pedido,
                producto=item.producto,
                cantidad=item.cantidad,
                precio_unitario=item.producto.precio
            )
            
            # Bajar stock con F()
            producto_a_actualizar = item.producto
            producto_a_actualizar.stock = F('stock') - item.cantidad
            producto_a_actualizar.save()

        # 3. VACIAR EL CARRITO (CORREGIDO)
        # Borramos explícitamente los productos de la base de datos
        carrito.carritoproducto_set.all().delete()
        
        # Opcional: Imprimir en terminal para que tú lo veas
        print(f"✅ PEDIDO #{pedido.id} CREADO Y CARRITO VACIADO.")
        
        return render(request, 'exito.html', {'id_pedido': pedido.id})

    except Exception as e:
        print(f"Error al procesar retorno: {e}")
        return redirect('catalogo')

def pago_fallido(request):
    return render(request, 'catalogo.html', {'mensaje': 'El pago fue rechazado o cancelado.'})    

# --- VISTAS DE USUARIO ---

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