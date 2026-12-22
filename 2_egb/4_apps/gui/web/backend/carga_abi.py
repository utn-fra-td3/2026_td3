# Generado por carga_abi.c -- NO EDITAR A MANO.
# Regenerar con: make abi
#
# Los numeros de ioctl y el layout de las structs salen compilados
# desde carga.h, el mismo header que usa el modulo de kernel.

DEVICE = "/dev/carga"

# --- Comandos ioctl ---
CARGA_SET    = 0xc0306b01
CARGA_GET    = 0xc0306b02
CARGA_STATUS = 0x809c6b03

# --- Escala de punto fijo ---
# El kernel no usa punto flotante: los valores viajan en
# mili-unidades. 1.234 A <-> 1234
ESCALA = 1000

# --- Tamanios de los buffers ---
NOMBRE_MAX = 8
TEXTO_MAX  = 8
ERR_MAX    = 24
LINEA_MAX  = 128

# --- Layout de struct carga_param ---
# nombre[8] @0, valor @8, texto[8] @12, status @20, err[24] @24
PARAM_FMT  = "@8si8si24s"
PARAM_SIZE = 48

# --- Layout de struct carga_status ---
# linea[128] @0, status @128, err[24] @132
STATUS_FMT  = "@128si24s"
STATUS_SIZE = 156

# --- Codigos de estado devueltos por la EGA ---
OK               = 0
ERR_PARAM        = -1
ERR_SINTAXIS     = -2
ERR_MODO         = -3
ERR_EXCIT        = -4
ERR_OCUPADO      = -5
ERR_COMANDO      = -6
ERR_LINEA        = -7
ERR_DESCONOCIDO  = -99

TEXTO_ESTADO = {
    0: "OK",
    -1: "parametro inexistente",
    -2: "sintaxis invalida",
    -3: "modo invalido (use CC o CR)",
    -4: "excitacion invalida (use STEP o RAMP)",
    -5: "la carga esta ocupada, reintente",
    -6: "comando desconocido",
    -7: "linea demasiado larga",
    -99: "error desconocido",
}

# --- Verificacion en tiempo de import ---
# Si el layout que calcula Python no coincide con el que compilo C,
# falla aca y no leyendo basura mas adelante.
import struct as _struct
assert _struct.calcsize(PARAM_FMT) == PARAM_SIZE, \
    f"carga_param: Python {_struct.calcsize(PARAM_FMT)} != C {PARAM_SIZE}"
assert _struct.calcsize(STATUS_FMT) == STATUS_SIZE, \
    f"carga_status: Python {_struct.calcsize(STATUS_FMT)} != C {STATUS_SIZE}"
del _struct
