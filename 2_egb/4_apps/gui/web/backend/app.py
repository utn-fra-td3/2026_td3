"""
Servidor web de la carga electronica programable.

Expone dos cosas:
  - Los archivos estaticos del frontend (Vue + uPlot).
  - Un canal Socket.IO con telemetria en vivo y comandos de control.

Arquitectura:

    Navegador (Vue + uPlot)
        | Socket.IO (WebSocket)
    app.py  --- hilo de muestreo ---> carga.py --- ioctl ---> /dev/carga
                                                                  | UART
                                                              ESP32-S3

El hilo de muestreo es la reaparicion de la concurrencia en espacio de usuario
del Modulo 3: un productor (el hilo que consulta la carga) y N consumidores
(los navegadores conectados). Aca si tiene sentido, a diferencia de la CLI,
donde se habia quitado por no aportar nada.

Correr:
    venv/bin/python app.py

TD3 - UTN FRA - Evaluacion Globalizadora B
"""

import threading
import time

from flask import Flask, jsonify, send_from_directory
from flask_socketio import SocketIO

from carga import (
    Carga,
    CargaError,
    CargaNoDisponible,
    CargaRechazo,
    CargaSinRespuesta,
)

# Intervalo de muestreo por defecto. Con ~7 ms de ida y vuelta, 50 ms usa el
# 14 % del enlace. Se puede bajar a 20 ms desde la interfaz para capturar la
# respuesta al escalon (ahi coincide con el periodo del PID del firmware).
PERIODO_MS_DEFECTO = 50
PERIODO_MS_MIN = 20
PERIODO_MS_MAX = 1000

FRONTEND = "../frontend"

app = Flask(__name__, static_folder=FRONTEND, static_url_path="")
socketio = SocketIO(app, cors_allowed_origins="*", async_mode="threading")


# ===================== estado compartido =====================

class Muestreador:
    """Hilo que consulta la carga a intervalo fijo y difunde la telemetria.

    Solo muestrea mientras haya al menos un navegador conectado: no tiene
    sentido ocupar el UART si no hay nadie mirando.
    """

    def __init__(self):
        self.periodo_ms = PERIODO_MS_DEFECTO
        self.clientes = 0
        self.carga = None
        self._lock = threading.Lock()
        self._corriendo = False
        # Para no inundar los logs ni la interfaz repitiendo el mismo fallo.
        self._ultimo_error = None

    # ---- conexion al device ----

    def conectar(self):
        """Abre /dev/carga. Devuelve None si tuvo exito, o el mensaje de error."""
        with self._lock:
            if self.carga is not None:
                return None
            try:
                self.carga = Carga()
                return None
            except CargaNoDisponible as e:
                return str(e)

    def cerrar(self):
        with self._lock:
            if self.carga is not None:
                self.carga.close()
                self.carga = None

    # ---- comandos (desde los eventos del socket) ----

    def status(self):
        with self._lock:
            if self.carga is None:
                raise CargaNoDisponible("dispositivo no abierto")
            return self.carga.status()

    def get(self, param):
        with self._lock:
            if self.carga is None:
                raise CargaNoDisponible("dispositivo no abierto")
            return self.carga.get(param)

    def set(self, param, valor):
        with self._lock:
            if self.carga is None:
                raise CargaNoDisponible("dispositivo no abierto")
            return self.carga.set(param, valor)

    # ---- el lazo de muestreo ----

    def arrancar(self):
        if self._corriendo:
            return
        self._corriendo = True
        socketio.start_background_task(self._lazo)

    def _lazo(self):
        # El periodo se cuenta contra un vencimiento, no durmiendo el intervalo
        # completo despues de cada consulta: si no, el periodo real seria
        # (intervalo + los ~7 ms que tarda el STATUS) y el ritmo quedaria por
        # debajo del pedido, deformando el eje de tiempo del grafico.
        proximo = time.monotonic()

        while self._corriendo:
            if self.clientes <= 0:
                socketio.sleep(0.2)
                proximo = time.monotonic()
                continue

            try:
                datos = self.status()
            except CargaSinRespuesta as e:
                self._emitir_error("sin_respuesta", str(e))
                socketio.sleep(0.5)   # no martillar si esta desconectada
                proximo = time.monotonic()
                continue
            except CargaError as e:
                self._emitir_error("error", str(e))
                socketio.sleep(0.5)
                proximo = time.monotonic()
                continue

            if self._ultimo_error is not None:
                self._ultimo_error = None
                socketio.emit("estado", {"conectado": True, "mensaje": "comunicacion restablecida"})

            socketio.emit("telemetria", datos)

            proximo += self.periodo_ms / 1000.0
            espera = proximo - time.monotonic()
            if espera <= 0:
                # No llegamos al ritmo pedido (o cambio el periodo): se
                # resincroniza en vez de acumular atraso indefinidamente.
                proximo = time.monotonic()
                espera = 0.001
            socketio.sleep(espera)

    def _emitir_error(self, clase, mensaje):
        if self._ultimo_error != mensaje:
            self._ultimo_error = mensaje
            socketio.emit("estado", {"conectado": False, "mensaje": mensaje, "clase": clase})


muestreador = Muestreador()


# ===================== rutas HTTP =====================

@app.route("/")
def index():
    return send_from_directory(FRONTEND, "index.html")


@app.route("/api/status")
def api_status():
    """Endpoint de conveniencia para probar con curl, sin navegador."""
    try:
        return jsonify({"ok": True, "datos": muestreador.status()})
    except CargaRechazo as e:
        return jsonify({"ok": False, "error": e.texto, "status": e.status}), 502
    except CargaError as e:
        return jsonify({"ok": False, "error": str(e)}), 503


# ===================== eventos Socket.IO =====================

@socketio.on("connect")
def on_connect():
    muestreador.clientes += 1

    error = muestreador.conectar()
    if error:
        socketio.emit("estado", {"conectado": False, "mensaje": error, "clase": "sin_device"})
    else:
        socketio.emit("estado", {"conectado": True, "mensaje": "conectado a /dev/carga"})

    socketio.emit("config", {"periodo_ms": muestreador.periodo_ms})


@socketio.on("disconnect")
def on_disconnect():
    muestreador.clientes = max(0, muestreador.clientes - 1)


@socketio.on("periodo")
def on_periodo(data):
    """Cambia el intervalo de muestreo (ms)."""
    try:
        ms = int(data.get("ms", PERIODO_MS_DEFECTO))
    except (TypeError, ValueError):
        return
    muestreador.periodo_ms = max(PERIODO_MS_MIN, min(PERIODO_MS_MAX, ms))
    socketio.emit("config", {"periodo_ms": muestreador.periodo_ms})


@socketio.on("comando")
def on_comando(data):
    """Ejecuta un SET o un GET y responde solo al cliente que lo pidio."""
    accion = (data or {}).get("accion")
    param = (data or {}).get("param")
    valor = (data or {}).get("valor")

    respuesta = {"accion": accion, "param": param}

    try:
        if accion == "set":
            muestreador.set(param, valor)
            respuesta["ok"] = True
            respuesta["valor"] = valor
        elif accion == "get":
            respuesta["ok"] = True
            respuesta["valor"] = muestreador.get(param)
        else:
            respuesta["ok"] = False
            respuesta["error"] = f"accion desconocida: {accion}"

    except CargaRechazo as e:
        # La carga recibio el comando y lo rechazo: este es el codigo de
        # error/estado que exige el punto 5.1 de la consigna.
        respuesta["ok"] = False
        respuesta["error"] = e.texto
        respuesta["status"] = e.status
        respuesta["crudo"] = e.err_crudo

    except CargaError as e:
        respuesta["ok"] = False
        respuesta["error"] = str(e)

    return respuesta


# ===================== arranque =====================

def main():
    error = muestreador.conectar()
    if error:
        print(f"[aviso] {error}")
        print("[aviso] el servidor arranca igual; se reintenta al conectarse un cliente")
    else:
        print(f"[ok] /dev/carga abierto")

    muestreador.arrancar()

    print(f"[ok] servidor en http://0.0.0.0:5000  (periodo {muestreador.periodo_ms} ms)")
    # allow_unsafe_werkzeug: es el servidor de desarrollo de Flask. Para este
    # trabajo academico, en una red local, es adecuado.
    socketio.run(app, host="0.0.0.0", port=5000, allow_unsafe_werkzeug=True)


if __name__ == "__main__":
    main()
