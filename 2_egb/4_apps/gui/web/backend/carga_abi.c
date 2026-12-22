/*
 * carga_abi - genera el modulo Python con la ABI exacta de carga.h
 *
 * El problema que resuelve: Python tiene que conocer los numeros de comando de
 * ioctl (que las macros _IOR/_IOWR codifican en 32 bits combinando direccion,
 * tamanio, magic y numero) y el layout binario de las structs. Copiarlos a mano
 * es una fuente silenciosa de errores: si manana cambia un campo de carga.h, el
 * codigo Python sigue compilando y empieza a leer basura.
 *
 * Aca se generan desde el propio header, compilado por el mismo toolchain que
 * compila el driver. Si carga.h cambia, se regenera y la inconsistencia es
 * imposible.
 *
 *   make abi      (ver Makefile)
 *
 * TD3 - UTN FRA - Evaluacion Globalizadora B
 */

#include <stdio.h>
#include <stddef.h>
#include "../../carga.h"

int main(void)
{
	printf("# Generado por carga_abi.c -- NO EDITAR A MANO.\n");
	printf("# Regenerar con: make abi\n");
	printf("#\n");
	printf("# Los numeros de ioctl y el layout de las structs salen compilados\n");
	printf("# desde carga.h, el mismo header que usa el modulo de kernel.\n");
	printf("\n");

	printf("DEVICE = \"/dev/carga\"\n\n");

	printf("# --- Comandos ioctl ---\n");
	printf("CARGA_SET    = 0x%08lx\n", (unsigned long)CARGA_SET);
	printf("CARGA_GET    = 0x%08lx\n", (unsigned long)CARGA_GET);
	printf("CARGA_STATUS = 0x%08lx\n", (unsigned long)CARGA_STATUS);
	printf("\n");

	printf("# --- Escala de punto fijo ---\n");
	printf("# El kernel no usa punto flotante: los valores viajan en\n");
	printf("# mili-unidades. 1.234 A <-> 1234\n");
	printf("ESCALA = %d\n\n", CARGA_ESCALA);

	printf("# --- Tamanios de los buffers ---\n");
	printf("NOMBRE_MAX = %d\n", CARGA_NOMBRE_MAX);
	printf("TEXTO_MAX  = %d\n", CARGA_TEXTO_MAX);
	printf("ERR_MAX    = %d\n", CARGA_ERR_MAX);
	printf("LINEA_MAX  = %d\n\n", CARGA_LINEA_MAX);

	printf("# --- Layout de struct carga_param ---\n");
	printf("# nombre[%d] @%zu, valor @%zu, texto[%d] @%zu, status @%zu, err[%d] @%zu\n",
	       CARGA_NOMBRE_MAX, offsetof(struct carga_param, nombre),
	       offsetof(struct carga_param, valor),
	       CARGA_TEXTO_MAX, offsetof(struct carga_param, texto),
	       offsetof(struct carga_param, status),
	       CARGA_ERR_MAX, offsetof(struct carga_param, err));
	printf("PARAM_FMT  = \"@%dsi%dsi%ds\"\n",
	       CARGA_NOMBRE_MAX, CARGA_TEXTO_MAX, CARGA_ERR_MAX);
	printf("PARAM_SIZE = %zu\n\n", sizeof(struct carga_param));

	printf("# --- Layout de struct carga_status ---\n");
	printf("# linea[%d] @%zu, status @%zu, err[%d] @%zu\n",
	       CARGA_LINEA_MAX, offsetof(struct carga_status, linea),
	       offsetof(struct carga_status, status),
	       CARGA_ERR_MAX, offsetof(struct carga_status, err));
	printf("STATUS_FMT  = \"@%dsi%ds\"\n", CARGA_LINEA_MAX, CARGA_ERR_MAX);
	printf("STATUS_SIZE = %zu\n\n", sizeof(struct carga_status));

	printf("# --- Codigos de estado devueltos por la EGA ---\n");
	printf("OK               = %d\n", CARGA_OK);
	printf("ERR_PARAM        = %d\n", CARGA_ERR_PARAM);
	printf("ERR_SINTAXIS     = %d\n", CARGA_ERR_SINTAXIS);
	printf("ERR_MODO         = %d\n", CARGA_ERR_MODO);
	printf("ERR_EXCIT        = %d\n", CARGA_ERR_EXCIT);
	printf("ERR_OCUPADO      = %d\n", CARGA_ERR_OCUPADO);
	printf("ERR_COMANDO      = %d\n", CARGA_ERR_COMANDO);
	printf("ERR_LINEA        = %d\n", CARGA_ERR_LINEA);
	printf("ERR_DESCONOCIDO  = %d\n", CARGA_ERR_DESCONOCIDO);
	printf("\n");

	printf("TEXTO_ESTADO = {\n");
	printf("    %d: \"OK\",\n", CARGA_OK);
	printf("    %d: \"parametro inexistente\",\n", CARGA_ERR_PARAM);
	printf("    %d: \"sintaxis invalida\",\n", CARGA_ERR_SINTAXIS);
	printf("    %d: \"modo invalido (use CC o CR)\",\n", CARGA_ERR_MODO);
	printf("    %d: \"excitacion invalida (use STEP o RAMP)\",\n", CARGA_ERR_EXCIT);
	printf("    %d: \"la carga esta ocupada, reintente\",\n", CARGA_ERR_OCUPADO);
	printf("    %d: \"comando desconocido\",\n", CARGA_ERR_COMANDO);
	printf("    %d: \"linea demasiado larga\",\n", CARGA_ERR_LINEA);
	printf("    %d: \"error desconocido\",\n", CARGA_ERR_DESCONOCIDO);
	printf("}\n\n");

	printf("# --- Verificacion en tiempo de import ---\n");
	printf("# Si el layout que calcula Python no coincide con el que compilo C,\n");
	printf("# falla aca y no leyendo basura mas adelante.\n");
	printf("import struct as _struct\n");
	printf("assert _struct.calcsize(PARAM_FMT) == PARAM_SIZE, \\\n");
	printf("    f\"carga_param: Python {_struct.calcsize(PARAM_FMT)} != C {PARAM_SIZE}\"\n");
	printf("assert _struct.calcsize(STATUS_FMT) == STATUS_SIZE, \\\n");
	printf("    f\"carga_status: Python {_struct.calcsize(STATUS_FMT)} != C {STATUS_SIZE}\"\n");
	printf("del _struct\n");

	return 0;
}
