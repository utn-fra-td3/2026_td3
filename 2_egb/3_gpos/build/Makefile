# carga_link - EGB TD3 UTN FRA
#
#   make           compila el modulo de kernel en build/
#   make cli       compila la aplicacion de consola
#   make overlay   compila el device tree overlay (ver PI=4|5)
#   make clean     borra todo lo generado
#
# El overlay depende del modelo de placa, que cambia el pinctrl del UART:
#   make overlay PI=5     (por defecto)
#   make overlay PI=4

FILE    := carga_link
CLI     := carga_ctl
PI      ?= 5

KDIR    := /lib/modules/$(shell uname -r)/build
MDIR    := $(PWD)/build

obj-m   += $(FILE).o

.PHONY: all cli overlay clean

all:
	@mkdir -p $(MDIR)
	@cp -f $(FILE).c carga.h Makefile $(MDIR)
	$(MAKE) -C $(KDIR) M=$(MDIR) modules

cli: $(CLI)

$(CLI): $(CLI).c carga.h
	$(CC) -Wall -Wextra -O2 -o $@ $<

# El .dtbo lleva el modelo en el nombre a proposito: si fuera siempre
# "carga.dtbo", cambiar PI=5 por PI=4 no lo regeneraria (make solo compara
# timestamps contra el .dts) y se instalaria el overlay del modelo equivocado.
overlay: carga-pi$(PI).dtbo

carga-pi%.dtbo: carga-pi%-overlay.dts
	dtc -@ -I dts -O dtb -o $@ $<

clean:
	@if [ -d $(MDIR) ]; then $(MAKE) -C $(KDIR) M=$(MDIR) clean; fi
	@rm -rf $(MDIR) $(CLI) carga-pi*.dtbo
