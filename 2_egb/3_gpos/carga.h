#ifndef _CARGA_H_
#define _CARGA_H_

#include <linux/ioctl.h>

/*
 * Contrato compartido entre el modulo de kernel (carga_link.c) y las
 * aplicaciones de espacio de usuario. Los dos lados DEBEN compilar contra
 * la misma copia de este archivo.
 *
 * Protocolo sobre UART con la carga electronica (EGA, ESP32-S3/FreeRTOS):
 * lineas ASCII terminadas en '\n', una respuesta por cada peticion.
 *
 *   "SET <param> <valor>\n"  ->  "OK\n" | "ERR <motivo>\n"
 *   "GET <param>\n"          ->  "<PARAM>=<valor>\n" | "ERR <motivo>\n"
 *   "STATUS\n"               ->  "I=..,V=..,P=..,T=..,MODE=..,SP=..,PROT=..\n"
 */

#define CARGA_NOMBRE_MAX   8   /* "I" "R" "KP" "KI" "MODE" "EXCIT" */
#define CARGA_TEXTO_MAX    8   /* "CC" "CR" "STEP" "RAMP" */
#define CARGA_ERR_MAX     24   /* la mas larga: "ERR linea larga" */
#define CARGA_LINEA_MAX  128   /* holgura sobre los ~63 B del peor STATUS */

/*
 * El kernel no usa punto flotante: todo valor numerico viaja como entero en
 * mili-unidades. La conversion la hace el driver en los dos sentidos.
 *
 *   1.234 A  <-> 1234      12.05 V <-> 12050     -10.5 C <-> -10500
 */
#define CARGA_ESCALA 1000

/* Codigo de estado devuelto por la EGA, exigido por la consigna (punto 5.1).
 * Es la traduccion numerica de la linea "ERR <motivo>" del firmware. */
#define CARGA_OK               0
#define CARGA_ERR_PARAM       (-1)   /* "ERR param"       */
#define CARGA_ERR_SINTAXIS    (-2)   /* "ERR sintaxis"    */
#define CARGA_ERR_MODO        (-3)   /* "ERR modo"        */
#define CARGA_ERR_EXCIT       (-4)   /* "ERR excit"       */
#define CARGA_ERR_OCUPADO     (-5)   /* "ERR ocupado"     */
#define CARGA_ERR_COMANDO     (-6)   /* "ERR comando"     */
#define CARGA_ERR_LINEA       (-7)   /* "ERR linea larga" */
#define CARGA_ERR_DESCONOCIDO (-99)  /* un "ERR ..." que no esta en la lista */

/*
 * Un parametro suelto (CARGA_SET / CARGA_GET).
 *
 * Que campo lleva el valor depende del parametro, y la regla es la misma de
 * los dos lados de la frontera:
 *
 *   MODE, EXCIT  -> 'texto'  ("CC"/"CR", "STEP"/"RAMP")
 *   I, R, KP, KI -> 'valor'  (mili-unidades)
 *
 * En un GET numerico el driver completa igual 'texto' con la respuesta cruda,
 * util para depurar sin tener que des-escalar a mano.
 */
struct carga_param {
	char nombre[CARGA_NOMBRE_MAX];  /* IN                    */
	int  valor;                     /* IN (SET) / OUT (GET)  */
	char texto[CARGA_TEXTO_MAX];    /* IN (SET) / OUT (GET)  */
	int  status;                    /* OUT: CARGA_OK | CARGA_ERR_*  */
	char err[CARGA_ERR_MAX];        /* OUT: linea de error cruda    */
};

/*
 * CARGA_STATUS devuelve la linea CSV cruda; la parsea la aplicacion de
 * usuario, que si tiene punto flotante. El driver solo garantiza que la
 * linea este completa y que corresponda a esta peticion.
 */
struct carga_status {
	char linea[CARGA_LINEA_MAX];    /* OUT: CSV crudo, sin el '\n'  */
	int  status;                    /* OUT: CARGA_OK | CARGA_ERR_*  */
	char err[CARGA_ERR_MAX];        /* OUT: linea de error cruda    */
};

/* 'k' elegido por no estar tomado en Documentation/userspace-api/ioctl/
 * ioctl-number.rst ni por los ejemplos de la catedra ('l' = ledbtn,
 * 'y' = esp32_link). Verificar antes de reusar en otro driver. */
#define CARGA_MAGIC 'k'

/* Los tres son _IOWR o _IOR porque todos devuelven status/err: hasta el SET,
 * que en el driver de la catedra era fire-and-forget, ahora espera la
 * confirmacion de la EGA (patron "exchange" del Modulo 5). */
#define CARGA_SET    _IOWR(CARGA_MAGIC, 1, struct carga_param)
#define CARGA_GET    _IOWR(CARGA_MAGIC, 2, struct carga_param)
#define CARGA_STATUS _IOR (CARGA_MAGIC, 3, struct carga_status)

#endif /* _CARGA_H_ */
