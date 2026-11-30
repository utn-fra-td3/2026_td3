// SPDX-License-Identifier: GPL-2.0
/*
 * carga_link - char device sobre serdev para la carga electronica programable
 *              de la EGA (ESP32-S3 + FreeRTOS), por UART.
 *
 * Protocolo (ver carga.h): lineas ASCII terminadas en '\n', una respuesta por
 * cada peticion. El firmware NO transmite nada que no le hayan pedido, lo que
 * permite emparejar peticion y respuesta con una sola completion.
 *
 * TD3 - UTN FRA - Evaluacion Globalizadora B
 */

#include <linux/module.h>
#include <linux/kernel.h>
#include <linux/types.h>
#include <linux/fs.h>
#include <linux/cdev.h>
#include <linux/device.h>
#include <linux/of.h>
#include <linux/serdev.h>
#include <linux/kfifo.h>
#include <linux/wait.h>
#include <linux/completion.h>
#include <linux/mutex.h>
#include <linux/spinlock.h>
#include <linux/uaccess.h>
#include <linux/err.h>
#include <linux/string.h>
#include <linux/ctype.h>
#include <linux/limits.h>

#include "carga.h"

#define DEVICE_NAME  "carga"
#define CLASS_NAME   "carga"   /* propio, para no chocar con la clase "td3"
                                * de los drivers de los Modulos 4-6 */
#define FIFO_SIZE    512

#define TX_TIMEOUT_MS    1000  /* espera por espacio en el buffer de TX */
#define RESP_TIMEOUT_MS   500  /* espera por la respuesta de la EGA     */

MODULE_LICENSE("GPL");
MODULE_AUTHOR("TD3 -- UTN FRA");
MODULE_DESCRIPTION("Char device sobre serdev: protocolo SET/GET/STATUS con la carga electronica de la EGA");

static dev_t                 dev_num;
static struct cdev           carga_cdev;
static struct class         *carga_class;
static struct device        *carga_device;
static struct serdev_device *carga_serdev;

/* read() como productor-consumidor: receive_buf() (productor) empuja cada
 * linea completa aca; carga_read() (consumidor) se bloquea si esta vacio.
 * Se alimenta SIEMPRE, incluso cuando la linea tambien resuelve un ioctl:
 * permite espiar el dialogo entero con `cat /dev/carga` mientras se depura. */
static struct kfifo rx_fifo;
static DECLARE_WAIT_QUEUE_HEAD(rx_wait);

/* Ensamblado de los bytes entrantes hasta encontrar un '\n'. */
static char   linebuf[CARGA_LINEA_MAX];
static size_t linelen;

/* Estado de la transaccion en curso. Lo tocan dos contextos distintos
 * (receive_buf y el hilo que hace el ioctl), por eso el spinlock. */
static DEFINE_SPINLOCK(rx_lock);
static bool         esperando_respuesta;
static unsigned int huerfanas;   /* respuestas de transacciones ya expiradas */
static char         resp_buf[CARGA_LINEA_MAX];
static DECLARE_COMPLETION(respuesta_lista);

/* Serializa las transacciones: una peticion a la vez sobre el UART. */
static DEFINE_MUTEX(tx_lock);

/* ===================== conversion decimal <-> mili ===================== */

/*
 * "12.05" -> 12050, sin punto flotante (prohibido en el kernel).
 * Acepta signo, parte entera y hasta 3 decimales; descarta los sobrantes.
 */
static int carga_str_a_mili(const char *s, int *out)
{
	int signo = 1;
	unsigned int entero = 0, frac = 0, digitos = 0;

	while (*s == ' ' || *s == '\t')
		s++;

	if (*s == '-') {
		signo = -1;
		s++;
	} else if (*s == '+') {
		s++;
	}

	if (!isdigit(*s) && *s != '.')
		return -EINVAL;

	while (isdigit(*s)) {
		if (entero > (UINT_MAX - 9) / 10)
			return -ERANGE;
		entero = entero * 10 + (*s - '0');
		s++;
	}

	if (*s == '.') {
		s++;
		while (isdigit(*s)) {
			if (digitos < 3) {
				frac = frac * 10 + (*s - '0');
				digitos++;
			}
			s++;   /* cuarto decimal en adelante: se trunca */
		}
	}
	while (digitos < 3) {
		frac *= 10;
		digitos++;
	}

	/* Despues del numero solo se toleran blancos o fin de linea. */
	while (*s == ' ' || *s == '\t' || *s == '\r' || *s == '\n')
		s++;
	if (*s != '\0')
		return -EINVAL;

	if (entero > (INT_MAX - frac) / CARGA_ESCALA)
		return -ERANGE;

	*out = signo * (int)(entero * CARGA_ESCALA + frac);
	return 0;
}

/*
 * 12050 -> "12.050". El signo se imprime aparte para que -500 no quede
 * como "0.500" (la division entera de -500/1000 da 0, perdiendo el signo).
 */
static int carga_mili_a_str(int mili, char *buf, size_t len)
{
	unsigned int abs_mili = (mili < 0) ? -(unsigned int)mili : (unsigned int)mili;

	return snprintf(buf, len, "%s%u.%03u",
			(mili < 0) ? "-" : "",
			abs_mili / CARGA_ESCALA,
			abs_mili % CARGA_ESCALA);
}

/* ===================== mapeo de los "ERR <motivo>" ===================== */

static bool carga_es_error(const char *resp)
{
	return !strncasecmp(resp, "ERR", 3);
}

/* Traduce la linea de error del firmware al codigo numerico de carga.h. */
static int carga_codigo_error(const char *resp)
{
	if (strstr(resp, "param"))    return CARGA_ERR_PARAM;
	if (strstr(resp, "sintaxis")) return CARGA_ERR_SINTAXIS;
	if (strstr(resp, "modo"))     return CARGA_ERR_MODO;
	if (strstr(resp, "excit"))    return CARGA_ERR_EXCIT;
	if (strstr(resp, "ocupado"))  return CARGA_ERR_OCUPADO;
	if (strstr(resp, "comando"))  return CARGA_ERR_COMANDO;
	if (strstr(resp, "linea"))    return CARGA_ERR_LINEA;
	return CARGA_ERR_DESCONOCIDO;
}

/* ===================== serdev: recepcion ===================== */

static size_t carga_receive_buf(struct serdev_device *serdev,
				const unsigned char *data, size_t count)
{
	unsigned long flags;
	bool despertar;
	size_t i;

	for (i = 0; i < count; i++) {
		if (data[i] == '\r')
			continue;   /* por si el firmware mandara CRLF */

		if (data[i] != '\n') {
			if (linelen < sizeof(linebuf) - 1)
				linebuf[linelen++] = data[i];
			continue;
		}

		/* Linea completa. */
		linebuf[linelen] = '\0';

		if (linelen > 0) {
			kfifo_in(&rx_fifo, linebuf, linelen);
			kfifo_in(&rx_fifo, "\n", 1);
			wake_up_interruptible(&rx_wait);

			despertar = false;
			spin_lock_irqsave(&rx_lock, flags);
			if (huerfanas > 0) {
				/* Llego tarde: la transaccion que la pidio ya
				 * expiro. Se descarta para no contestarle con
				 * ella a la peticion siguiente. */
				huerfanas--;
			} else if (esperando_respuesta) {
				strscpy(resp_buf, linebuf, sizeof(resp_buf));
				esperando_respuesta = false;
				despertar = true;
			}
			spin_unlock_irqrestore(&rx_lock, flags);

			if (despertar)
				complete(&respuesta_lista);
		}

		linelen = 0;
	}

	return count;   /* consumimos todo lo que nos dieron */
}

/* serdev_device_write() exige un write_wakeup registrado para aceptar un
 * timeout != 0; sin el devuelve -EINVAL sin transmitir un solo byte. No hay
 * nada que hacer aca, alcanza con que exista. */
static void carga_write_wakeup(struct serdev_device *serdev)
{
}

static const struct serdev_device_ops carga_serdev_ops = {
	.receive_buf  = carga_receive_buf,
	.write_wakeup = carga_write_wakeup,
};

/* ===================== transaccion peticion/respuesta ===================== */

/*
 * Manda una linea y espera LA respuesta que le corresponde. Es el corazon del
 * driver: lo usan los tres ioctl. Devuelve 0 y deja la respuesta cruda (sin
 * '\n') en 'respuesta', o un errno negativo si el problema fue de transporte.
 *
 * Que la EGA haya contestado "ERR ..." NO es un error de esta funcion: eso es
 * una respuesta valida, y el codigo de estado lo interpreta quien llama.
 */
static int carga_transaccion(const char *peticion, char *respuesta, size_t len)
{
	unsigned long flags;
	size_t n = strlen(peticion);
	long espera;
	int ret;

	mutex_lock(&tx_lock);

	reinit_completion(&respuesta_lista);
	spin_lock_irqsave(&rx_lock, flags);
	esperando_respuesta = true;
	spin_unlock_irqrestore(&rx_lock, flags);

	ret = serdev_device_write(carga_serdev, peticion, n,
				  msecs_to_jiffies(TX_TIMEOUT_MS));
	if (ret < 0) {
		dev_err(&carga_serdev->dev, "fallo al transmitir (%d)\n", ret);
		goto abortar;
	}
	if (ret != n) {
		dev_err(&carga_serdev->dev, "write parcial: %d de %zu bytes\n",
			ret, n);
		ret = -EIO;
		goto abortar;
	}

	espera = wait_for_completion_interruptible_timeout(&respuesta_lista,
							   msecs_to_jiffies(RESP_TIMEOUT_MS));
	if (espera == 0) {
		dev_warn(&carga_serdev->dev,
			 "la EGA no contesto a '%s' en %d ms\n",
			 peticion, RESP_TIMEOUT_MS);
		ret = -ETIMEDOUT;
		goto abortar;
	}
	if (espera < 0) {
		ret = -ERESTARTSYS;   /* la llamada se interrumpio por senal */
		goto abortar;
	}

	spin_lock_irqsave(&rx_lock, flags);
	strscpy(respuesta, resp_buf, len);
	spin_unlock_irqrestore(&rx_lock, flags);

	mutex_unlock(&tx_lock);
	return 0;

abortar:
	/* Si se dejo de esperar pero la peticion ya salio, la respuesta puede
	 * llegar despues: se la marca para descartarla cuando aparezca. */
	spin_lock_irqsave(&rx_lock, flags);
	if (esperando_respuesta) {
		esperando_respuesta = false;
		huerfanas++;
	}
	spin_unlock_irqrestore(&rx_lock, flags);

	mutex_unlock(&tx_lock);
	return ret;
}

/* ===================== file_operations ===================== */

static int carga_open(struct inode *inode, struct file *file)
{
	return 0;
}

static int carga_release(struct inode *inode, struct file *file)
{
	return 0;
}

static ssize_t carga_read(struct file *file, char __user *buf,
			  size_t len, loff_t *off)
{
	unsigned int copiados;
	int ret;

	if (kfifo_is_empty(&rx_fifo)) {
		if (file->f_flags & O_NONBLOCK)
			return -EAGAIN;
		if (wait_event_interruptible(rx_wait, !kfifo_is_empty(&rx_fifo)))
			return -ERESTARTSYS;
	}

	ret = kfifo_to_user(&rx_fifo, buf, len, &copiados);
	if (ret)
		return ret;

	return copiados;
}

/*
 * write() crudo: manda la linea tal cual, sin esperar respuesta. Queda para
 * depurar a mano (`echo STATUS | sudo tee /dev/carga` + `cat /dev/carga`).
 * El camino que usan las aplicaciones es el ioctl, que si espera y valida.
 */
static ssize_t carga_write(struct file *file, const char __user *buf,
			   size_t len, loff_t *off)
{
	char   local[CARGA_LINEA_MAX];
	size_t n = len;
	int    ret;

	if (n >= sizeof(local))
		n = sizeof(local) - 1;

	if (copy_from_user(local, buf, n))
		return -EFAULT;
	local[n] = '\0';

	/* Asegurar el '\n' que delimita la linea del lado del firmware. */
	if ((n == 0 || local[n - 1] != '\n') && n < sizeof(local) - 1) {
		local[n++] = '\n';
		local[n] = '\0';
	}

	ret = serdev_device_write(carga_serdev, local, n,
				  msecs_to_jiffies(TX_TIMEOUT_MS));
	if (ret < 0)
		return ret;
	if (ret != n)
		return -EIO;

	return len;   /* se consumio todo el buffer original */
}

/* ---- ioctl: SET ---- */

static long carga_ioctl_set(struct carga_param __user *argp)
{
	struct carga_param p;
	char peticion[CARGA_LINEA_MAX];
	char respuesta[CARGA_LINEA_MAX];
	char valor[24];
	int ret;

	if (copy_from_user(&p, argp, sizeof(p)))
		return -EFAULT;

	p.nombre[sizeof(p.nombre) - 1] = '\0';
	p.texto[sizeof(p.texto) - 1]   = '\0';

	if (p.nombre[0] == '\0')
		return -EINVAL;

	/* MODE y EXCIT son simbolicos; el resto, numericos escalados. */
	if (!strcasecmp(p.nombre, "MODE") || !strcasecmp(p.nombre, "EXCIT")) {
		if (p.texto[0] == '\0')
			return -EINVAL;
		strscpy(valor, p.texto, sizeof(valor));
	} else {
		if (carga_mili_a_str(p.valor, valor, sizeof(valor)) < 0)
			return -EINVAL;
	}

	if (snprintf(peticion, sizeof(peticion), "SET %s %s\n",
		     p.nombre, valor) >= sizeof(peticion))
		return -EINVAL;

	ret = carga_transaccion(peticion, respuesta, sizeof(respuesta));
	if (ret)
		return ret;

	memset(p.err, 0, sizeof(p.err));

	if (carga_es_error(respuesta)) {
		p.status = carga_codigo_error(respuesta);
		strscpy(p.err, respuesta, sizeof(p.err));
	} else if (!strcasecmp(respuesta, "OK")) {
		p.status = CARGA_OK;
	} else {
		/* Contesto algo que no es ni "OK" ni "ERR ...": el dialogo se
		 * desincronizo o el firmware cambio de protocolo. */
		dev_warn(&carga_serdev->dev,
			 "respuesta inesperada a un SET: '%s'\n", respuesta);
		return -EPROTO;
	}

	return copy_to_user(argp, &p, sizeof(p)) ? -EFAULT : 0;
}

/* ---- ioctl: GET ---- */

static long carga_ioctl_get(struct carga_param __user *argp)
{
	struct carga_param p;
	char peticion[CARGA_LINEA_MAX];
	char respuesta[CARGA_LINEA_MAX];
	char *igual;
	int ret;

	if (copy_from_user(&p, argp, sizeof(p)))
		return -EFAULT;

	p.nombre[sizeof(p.nombre) - 1] = '\0';
	if (p.nombre[0] == '\0')
		return -EINVAL;

	if (snprintf(peticion, sizeof(peticion), "GET %s\n",
		     p.nombre) >= sizeof(peticion))
		return -EINVAL;

	ret = carga_transaccion(peticion, respuesta, sizeof(respuesta));
	if (ret)
		return ret;

	p.valor  = 0;
	p.status = CARGA_OK;
	memset(p.texto, 0, sizeof(p.texto));
	memset(p.err,   0, sizeof(p.err));

	if (carga_es_error(respuesta)) {
		p.status = carga_codigo_error(respuesta);
		strscpy(p.err, respuesta, sizeof(p.err));
		return copy_to_user(argp, &p, sizeof(p)) ? -EFAULT : 0;
	}

	igual = strchr(respuesta, '=');
	if (!igual) {
		dev_warn(&carga_serdev->dev,
			 "respuesta sin '=' a un GET: '%s'\n", respuesta);
		return -EPROTO;
	}
	*igual = '\0';

	/* El firmware repite el nombre del parametro: si no coincide con el que
	 * pedimos, la respuesta es de otra peticion y no hay que creerle. */
	if (strcasecmp(respuesta, p.nombre)) {
		dev_warn(&carga_serdev->dev,
			 "GET %s contestado con '%s='\n", p.nombre, respuesta);
		return -EPROTO;
	}

	strscpy(p.texto, igual + 1, sizeof(p.texto));

	if (strcasecmp(p.nombre, "MODE") && strcasecmp(p.nombre, "EXCIT")) {
		if (carga_str_a_mili(igual + 1, &p.valor)) {
			dev_warn(&carga_serdev->dev,
				 "no se pudo interpretar '%s' como numero\n",
				 igual + 1);
			return -EPROTO;
		}
	}

	return copy_to_user(argp, &p, sizeof(p)) ? -EFAULT : 0;
}

/* ---- ioctl: STATUS ---- */

static long carga_ioctl_status(struct carga_status __user *argp)
{
	struct carga_status st;
	char respuesta[CARGA_LINEA_MAX];
	int ret;

	ret = carga_transaccion("STATUS\n", respuesta, sizeof(respuesta));
	if (ret)
		return ret;

	memset(&st, 0, sizeof(st));

	if (carga_es_error(respuesta)) {
		st.status = carga_codigo_error(respuesta);
		strscpy(st.err, respuesta, sizeof(st.err));
	} else {
		st.status = CARGA_OK;
		strscpy(st.linea, respuesta, sizeof(st.linea));
	}

	return copy_to_user(argp, &st, sizeof(st)) ? -EFAULT : 0;
}

static long carga_ioctl(struct file *file, unsigned int cmd, unsigned long arg)
{
	switch (cmd) {
	case CARGA_SET:
		return carga_ioctl_set((struct carga_param __user *)arg);
	case CARGA_GET:
		return carga_ioctl_get((struct carga_param __user *)arg);
	case CARGA_STATUS:
		return carga_ioctl_status((struct carga_status __user *)arg);
	default:
		return -ENOTTY;   /* comando no reconocido: convencion POSIX */
	}
}

static const struct file_operations carga_fops = {
	.owner          = THIS_MODULE,
	.open           = carga_open,
	.release        = carga_release,
	.read           = carga_read,
	.write          = carga_write,
	.unlocked_ioctl = carga_ioctl,
};

/* ===================== serdev: probe/remove ===================== */

static int carga_probe(struct serdev_device *serdev)
{
	u32 baudrate = 115200;   /* por defecto si el DT no trae current-speed */
	int ret;

	carga_serdev = serdev;
	serdev_device_set_client_ops(serdev, &carga_serdev_ops);

	ret = serdev_device_open(serdev);
	if (ret)
		return ret;

	of_property_read_u32(serdev->dev.of_node, "current-speed", &baudrate);
	serdev_device_set_baudrate(serdev, baudrate);
	serdev_device_set_flow_control(serdev, false);

	ret = kfifo_alloc(&rx_fifo, FIFO_SIZE, GFP_KERNEL);
	if (ret)
		goto err_close;

	ret = alloc_chrdev_region(&dev_num, 0, 1, DEVICE_NAME);
	if (ret < 0) {
		dev_err(&serdev->dev, "no se pudo reservar major/minor\n");
		goto err_fifo;
	}

	cdev_init(&carga_cdev, &carga_fops);
	carga_cdev.owner = THIS_MODULE;
	ret = cdev_add(&carga_cdev, dev_num, 1);
	if (ret < 0) {
		dev_err(&serdev->dev, "no se pudo registrar el cdev\n");
		goto err_chrdev;
	}

	carga_class = class_create(CLASS_NAME);
	if (IS_ERR(carga_class)) {
		dev_err(&serdev->dev, "no se pudo crear la clase\n");
		ret = PTR_ERR(carga_class);
		goto err_cdev;
	}

	carga_device = device_create(carga_class, NULL, dev_num, NULL, DEVICE_NAME);
	if (IS_ERR(carga_device)) {
		dev_err(&serdev->dev, "no se pudo crear el dispositivo\n");
		ret = PTR_ERR(carga_device);
		goto err_class;
	}

	dev_info(&serdev->dev, "carga_link listo: baudrate=%u, /dev/%s\n",
		 baudrate, DEVICE_NAME);
	return 0;

err_class:
	class_destroy(carga_class);
err_cdev:
	cdev_del(&carga_cdev);
err_chrdev:
	unregister_chrdev_region(dev_num, 1);
err_fifo:
	kfifo_free(&rx_fifo);
err_close:
	serdev_device_close(serdev);
	return ret;
}

static void carga_remove(struct serdev_device *serdev)
{
	device_destroy(carga_class, dev_num);
	class_destroy(carga_class);
	cdev_del(&carga_cdev);
	unregister_chrdev_region(dev_num, 1);
	kfifo_free(&rx_fifo);
	serdev_device_close(serdev);
	dev_info(&serdev->dev, "carga_link: modulo descargado\n");
}

static const struct of_device_id carga_of_match[] = {
	{ .compatible = "td3,carga-electronica" },
	{ }
};
MODULE_DEVICE_TABLE(of, carga_of_match);

static struct serdev_device_driver carga_driver = {
	.probe  = carga_probe,
	.remove = carga_remove,
	.driver = {
		.name           = "carga_link",
		.of_match_table = carga_of_match,
	},
};
module_serdev_device_driver(carga_driver);
