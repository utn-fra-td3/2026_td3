"""
Acceso a la carga electronica programable a traves de /dev/carga.

Es el equivalente Python de carga_ctl.c: usa los mismos tres ioctl y el mismo
contrato binario (carga.h), pero expuesto como objetos Python para que lo
consuma la aplicacion web.

A diferencia de Node, Python puede llamar a ioctl() directamente desde la
biblioteca estandar (fcntl), asi que no hace falta ningun proceso puente:
este modulo habla con el driver sin intermediarios.

TD3 - UTN FRA - Evaluacion Globalizadora B
"""

import errno
import fcntl
import struct
import time

import carga_abi as abi


# ===================== errores =====================

class CargaError(Exception):
    """Base de todos los errores de la carga."""


class CargaNoDisponible(CargaError):
    """No se pudo abrir /dev/carga (modulo sin cargar, o sin permisos)."""


class CargaSinRespuesta(CargaError):
    """La carga no contesto dentro del timeout del driver (-ETIMEDOUT).

    Causas tipicas: cable suelto, la placa sin alimentar, o el firmware colgado.
    """


class CargaProtocolo(CargaError):
    """La carga contesto algo que no respeta el protocolo (-EPROTO).

    El driver lo detecta y lo loguea en dmesg con la linea cruda recibida.
    """


class CargaRechazo(CargaError):
    """La carga recibio el comando y lo rechazo.

    No es un error de comunicacion: el dialogo funciono y la EGA respondio con
    su codigo de error. Es el 'codigo de error/estado' que exige la consigna.
    """

    def __init__(self, status, err_crudo):
        self.status = status
        self.err_crudo = err_crudo
        self.texto = abi.TEXTO_ESTADO.get(status, "error desconocido")
        super().__init__(f"{self.texto} ({err_crudo}, codigo {status})")


# ===================== utilidades =====================

def _cstr(raw):
    """Convierte un char[] de C (rellenado con ceros) a str de Python."""
    return raw.split(b"\x00", 1)[0].decode("ascii", "replace")


def _es_simbolico(nombre):
    """True si el parametro viaja como texto y no como numero escalado.

    Misma regla que aplica el driver en carga_ioctl_set().
    """
    return nombre.upper() in ("MODE", "EXCIT")


# Campos de la linea CSV del STATUS que son numericos. El resto es texto.
_STATUS_NUMERICOS = ("I", "V", "P", "T", "SP")


def _parsear_status(linea):
    """Convierte la linea CSV cruda de la EGA en un dict.

    El driver la entrega tal cual la mando el firmware, sin interpretar: el
    kernel no usa punto flotante, asi que el parseo de los decimales ocurre
    aca, en espacio de usuario.

        "I=0.000,V=12.05,P=0.00,T=24.0,MODE=CC,SP=1.50,PROT=OK"
    """
    datos = {}
    for campo in linea.split(","):
        if "=" not in campo:
            continue
        clave, _, valor = campo.partition("=")
        clave = clave.strip().upper()
        valor = valor.strip()
        if clave in _STATUS_NUMERICOS:
            try:
                datos[clave] = float(valor)
            except ValueError:
                datos[clave] = None
        else:
            datos[clave] = valor
    return datos


# ===================== la carga =====================

class Carga:
    """Conexion abierta al char device.

    El driver serializa internamente las transacciones con un mutex, asi que
    varias instancias (o varios hilos) pueden convivir: se intercalan, no se
    corrompen. Aun asi conviene compartir una sola instancia.
    """

    def __init__(self, device=None):
        self.device = device or abi.DEVICE
        try:
            self._fd = open(self.device, "r+b", buffering=0)
        except OSError as e:
            raise CargaNoDisponible(
                f"no se pudo abrir {self.device}: {e.strerror}. "
                f"Esta cargado el modulo? (lsmod | grep carga_link)"
            ) from e

    def close(self):
        if self._fd is not None:
            self._fd.close()
            self._fd = None

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    # ---- traduccion de errores de transporte ----

    def _ioctl(self, cmd, buf, que):
        """Ejecuta el ioctl traduciendo los errno del driver a excepciones."""
        try:
            fcntl.ioctl(self._fd, cmd, buf, True)
        except OSError as e:
            if e.errno == errno.ETIMEDOUT:
                raise CargaSinRespuesta(
                    f"{que}: la carga no respondio"
                ) from e
            if e.errno == errno.EPROTO:
                raise CargaProtocolo(
                    f"{que}: respuesta fuera de protocolo (ver dmesg)"
                ) from e
            raise CargaError(f"{que}: {e.strerror}") from e
        return buf

    # ---- operaciones ----

    def status(self):
        """Lectura completa: corriente, tension, potencia, temperatura, etc.

        Devuelve un dict con los campos parseados mas 't' (timestamp UNIX en
        segundos, float) para poder graficar contra tiempo.
        """
        buf = bytearray(abi.STATUS_SIZE)
        self._ioctl(abi.CARGA_STATUS, buf, "STATUS")

        linea, status, err = struct.unpack(abi.STATUS_FMT, buf)
        if status != abi.OK:
            raise CargaRechazo(status, _cstr(err))

        datos = _parsear_status(_cstr(linea))
        datos["t"] = time.time()
        return datos

    def get(self, nombre):
        """Lee un parametro. Devuelve float, o str si es MODE/EXCIT."""
        nombre = nombre.upper()
        buf = bytearray(
            struct.pack(abi.PARAM_FMT, nombre.encode("ascii"), 0, b"", 0, b"")
        )
        self._ioctl(abi.CARGA_GET, buf, f"GET {nombre}")

        _, valor, texto, status, err = struct.unpack(abi.PARAM_FMT, buf)
        if status != abi.OK:
            raise CargaRechazo(status, _cstr(err))

        if _es_simbolico(nombre):
            return _cstr(texto)
        return valor / abi.ESCALA

    def set(self, nombre, valor):
        """Escribe un parametro. 'valor' puede ser numero o texto.

        Espera la confirmacion de la EGA: si el firmware lo rechaza, levanta
        CargaRechazo con el codigo de estado correspondiente.
        """
        nombre = nombre.upper()

        if _es_simbolico(nombre):
            texto = str(valor).upper().encode("ascii")
            escalado = 0
        else:
            texto = b""
            # round() y no int(): int() trunca, y 1.2345 -> 1234 en vez de 1235
            escalado = int(round(float(valor) * abi.ESCALA))

        buf = bytearray(
            struct.pack(abi.PARAM_FMT, nombre.encode("ascii"),
                        escalado, texto, 0, b"")
        )
        self._ioctl(abi.CARGA_SET, buf, f"SET {nombre} {valor}")

        _, _, _, status, err = struct.unpack(abi.PARAM_FMT, buf)
        if status != abi.OK:
            raise CargaRechazo(status, _cstr(err))


# ===================== prueba manual =====================

if __name__ == "__main__":
    import sys

    with Carga() as c:
        if len(sys.argv) == 1 or sys.argv[1] == "status":
            for k, v in c.status().items():
                print(f"  {k:6} {v}")
        elif sys.argv[1] == "get":
            print(c.get(sys.argv[2]))
        elif sys.argv[1] == "set":
            c.set(sys.argv[2], sys.argv[3])
            print("OK")
        else:
            print("uso: carga.py [status | get <param> | set <param> <valor>]")
            sys.exit(1)
