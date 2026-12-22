/*
 * carga_ctl - aplicacion de consola para la carga electronica programable.
 *
 * Habla con /dev/carga (modulo carga_link) por ioctl. Es la aplicacion de
 * terminal del punto 5.2.1 de la consigna: solo ejecuta los comandos de
 * lectura/escritura documentados del protocolo.
 *
 *   carga_ctl                   modo interactivo
 *   carga_ctl status            una medicion completa
 *   carga_ctl get I             lee un parametro
 *   carga_ctl set I 1.5         escribe un parametro
 *
 * Compilar:  make cli
 *
 * TD3 - UTN FRA - Evaluacion Globalizadora B
 */

#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>
#include <fcntl.h>
#include <unistd.h>
#include <errno.h>
#include <sys/ioctl.h>

#include "carga.h"

#define DEV_PATH   "/dev/carga"
#define LINEA_MAX  160

static int fd = -1;

/* ===================== ayuda y traduccion de errores ===================== */

/* Traduce el codigo de estado que devolvio la EGA a texto legible. */
static const char *texto_status(int status)
{
	switch (status) {
	case CARGA_OK:            return "OK";
	case CARGA_ERR_PARAM:     return "parametro inexistente";
	case CARGA_ERR_SINTAXIS:  return "sintaxis invalida";
	case CARGA_ERR_MODO:      return "modo invalido (use CC o CR)";
	case CARGA_ERR_EXCIT:     return "excitacion invalida (use STEP o RAMP)";
	case CARGA_ERR_OCUPADO:   return "la carga esta ocupada, reintente";
	case CARGA_ERR_COMANDO:   return "comando desconocido";
	case CARGA_ERR_LINEA:     return "linea demasiado larga";
	default:                  return "error desconocido";
	}
}

/* Los errores de transporte los reporta el driver como errno negativo. */
static void explicar_errno(const char *que)
{
	switch (errno) {
	case ETIMEDOUT:
		fprintf(stderr, "%s: la carga no respondio (revise cableado, GND comun y que este alimentada)\n", que);
		break;
	case EPROTO:
		fprintf(stderr, "%s: respuesta fuera de protocolo (revise dmesg)\n", que);
		break;
	case ENOTTY:
		fprintf(stderr, "%s: el driver no reconoce el comando (version de carga.h desalineada?)\n", que);
		break;
	default:
		perror(que);
	}
}

/* true si el parametro es simbolico (viaja en 'texto', no en 'valor'). */
static int es_simbolico(const char *nombre)
{
	return !strcasecmp(nombre, "MODE") || !strcasecmp(nombre, "EXCIT");
}

/* "1.5" -> 1500, redondeando, sin depender de libm. */
static int a_mili(const char *s)
{
	double v = atof(s);

	return (int)(v * CARGA_ESCALA + (v < 0 ? -0.5 : 0.5));
}

/* ===================== comandos ===================== */

static int cmd_get(const char *nombre)
{
	struct carga_param p;

	memset(&p, 0, sizeof(p));
	snprintf(p.nombre, sizeof(p.nombre), "%s", nombre);

	if (ioctl(fd, CARGA_GET, &p) < 0) {
		explicar_errno("GET");
		return 1;
	}

	if (p.status != CARGA_OK) {
		fprintf(stderr, "GET %s rechazado: %s (%s, codigo %d)\n",
			nombre, texto_status(p.status), p.err, p.status);
		return 1;
	}

	if (es_simbolico(nombre))
		printf("%s = %s\n", nombre, p.texto);
	else
		printf("%s = %.3f\n", nombre, (double)p.valor / CARGA_ESCALA);

	return 0;
}

static int cmd_set(const char *nombre, const char *valor)
{
	struct carga_param p;

	memset(&p, 0, sizeof(p));
	snprintf(p.nombre, sizeof(p.nombre), "%s", nombre);

	if (es_simbolico(nombre))
		snprintf(p.texto, sizeof(p.texto), "%s", valor);
	else
		p.valor = a_mili(valor);

	if (ioctl(fd, CARGA_SET, &p) < 0) {
		explicar_errno("SET");
		return 1;
	}

	if (p.status != CARGA_OK) {
		fprintf(stderr, "SET %s %s rechazado: %s (%s, codigo %d)\n",
			nombre, valor, texto_status(p.status), p.err, p.status);
		return 1;
	}

	printf("SET %s %s -> OK\n", nombre, valor);
	return 0;
}

/*
 * El driver entrega la linea CSV cruda y es esta aplicacion la que la
 * interpreta: aca si hay punto flotante, que en el kernel esta prohibido.
 *
 *   "I=1.234,V=12.05,P=14.87,T=35.2,MODE=CC,SP=1.50,PROT=OK"
 */
static void imprimir_status(const char *linea)
{
	char copia[CARGA_LINEA_MAX];
	char *campo, *resto;

	snprintf(copia, sizeof(copia), "%s", linea);

	for (campo = strtok_r(copia, ",", &resto); campo;
	     campo = strtok_r(NULL, ",", &resto)) {
		char *igual = strchr(campo, '=');

		if (!igual) {
			printf("  %-12s %s\n", "(?)", campo);
			continue;
		}
		*igual = '\0';

		if (!strcasecmp(campo, "I"))
			printf("  %-12s %s A\n", "Corriente:", igual + 1);
		else if (!strcasecmp(campo, "V"))
			printf("  %-12s %s V\n", "Tension:", igual + 1);
		else if (!strcasecmp(campo, "P"))
			printf("  %-12s %s W\n", "Potencia:", igual + 1);
		else if (!strcasecmp(campo, "T"))
			printf("  %-12s %s C\n", "Temperatura:", igual + 1);
		else if (!strcasecmp(campo, "MODE"))
			printf("  %-12s %s\n", "Modo:", igual + 1);
		else if (!strcasecmp(campo, "SP"))
			printf("  %-12s %s\n", "Setpoint:", igual + 1);
		else if (!strcasecmp(campo, "PROT"))
			printf("  %-12s %s\n", "Proteccion:", igual + 1);
		else
			printf("  %-12s %s\n", campo, igual + 1);
	}
}

static int cmd_status(void)
{
	struct carga_status st;

	memset(&st, 0, sizeof(st));

	if (ioctl(fd, CARGA_STATUS, &st) < 0) {
		explicar_errno("STATUS");
		return 1;
	}

	if (st.status != CARGA_OK) {
		fprintf(stderr, "STATUS rechazado: %s (%s, codigo %d)\n",
			texto_status(st.status), st.err, st.status);
		return 1;
	}

	imprimir_status(st.linea);
	return 0;
}

/* ===================== interfaz ===================== */

static void uso(const char *argv0)
{
	fprintf(stderr,
		"Uso:\n"
		"  %s                     modo interactivo\n"
		"  %s status              lectura completa de la carga\n"
		"  %s get <param>         lee un parametro\n"
		"  %s set <param> <valor> escribe un parametro\n"
		"\n"
		"Parametros:\n"
		"  I      corriente objetivo en A        (modo CC)\n"
		"  R      resistencia objetivo en ohm    (modo CR)\n"
		"  KP     ganancia proporcional del PID\n"
		"  KI     ganancia integral del PID\n"
		"  MODE   CC | CR\n"
		"  EXCIT  STEP | RAMP\n",
		argv0, argv0, argv0, argv0);
}

static int despachar(int argc, char *argv[])
{
	if (!strcasecmp(argv[0], "status") && argc == 1)
		return cmd_status();

	if (!strcasecmp(argv[0], "get") && argc == 2)
		return cmd_get(argv[1]);

	if (!strcasecmp(argv[0], "set") && argc == 3)
		return cmd_set(argv[1], argv[2]);

	return -1;   /* no reconocido */
}

static void interactivo(void)
{
	char linea[LINEA_MAX];

	printf("carga_ctl - escriba 'ayuda' para ver los comandos, 'salir' para terminar\n");

	while (1) {
		char *argv[4];
		int argc = 0;
		char *tok, *resto;

		printf("carga> ");
		fflush(stdout);

		if (!fgets(linea, sizeof(linea), stdin)) {
			printf("\n");
			break;
		}

		for (tok = strtok_r(linea, " \t\n", &resto);
		     tok && argc < 3;
		     tok = strtok_r(NULL, " \t\n", &resto))
			argv[argc++] = tok;

		if (argc == 0)
			continue;

		if (!strcasecmp(argv[0], "salir") || !strcasecmp(argv[0], "exit"))
			break;

		if (!strcasecmp(argv[0], "ayuda") || !strcasecmp(argv[0], "help")) {
			uso("carga_ctl");
			continue;
		}

		if (despachar(argc, argv) < 0)
			fprintf(stderr, "comando no reconocido: %s\n", argv[0]);
	}
}

int main(int argc, char *argv[])
{
	int ret = 0;

	fd = open(DEV_PATH, O_RDWR);
	if (fd < 0) {
		fprintf(stderr, "no se pudo abrir %s: %s\n",
			DEV_PATH, strerror(errno));
		fprintf(stderr, "esta cargado el modulo? (lsmod | grep carga_link)\n");
		return 1;
	}

	if (argc == 1) {
		interactivo();
	} else {
		ret = despachar(argc - 1, argv + 1);
		if (ret < 0) {
			uso(argv[0]);
			ret = 1;
		}
	}

	close(fd);
	return ret;
}
