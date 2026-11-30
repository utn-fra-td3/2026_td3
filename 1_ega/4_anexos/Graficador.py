import customtkinter as ctk
import serial
import serial.tools.list_ports
import threading
import json
import matplotlib.pyplot as plt
from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg, NavigationToolbar2Tk

# Constantes correspondientes a la máquina de estados de menu.c
ESTADO_PANTALLA_PRINCIPAL = 0
ESTADO_SUBMENU_FRECUENCIA = 1
ESTADO_EDITANDO_F_INI     = 2
ESTADO_EDITANDO_F_FIN     = 3
ESTADO_EDITANDO_SALTO     = 4
ESTADO_EDITANDO_PASO      = 5
ESTADO_EDITANDO_TIEMPO    = 6
ESTADO_BARRIDO_EN_CURSO   = 7

def formatear_salto_str(salto_hz):
    """Devuelve las mismas etiquetas en mayúsculas que utiliza menu.c"""
    if salto_hz == 100000:
        return "100 KHZ"
    elif salto_hz == 10000:
        return "10 KHZ"
    elif salto_hz == 1000:
        return "1 KHZ"
    elif salto_hz == 100:
        return "100 HZ"
    elif salto_hz == 10:
        return "10 HZ"
    elif salto_hz == 1:
        return "1 HZ"
    else:
        return f"{salto_hz} HZ"

class AnalizadorBodeApp(ctk.CTk):
    def __init__(self):
        super().__init__()

        self.title("Analizador de Respuesta en Frecuencia - Monitor de Menú y Bode")
        self.geometry("900x780")
        self.minsize(800, 700)

        ctk.set_appearance_mode("dark")
        ctk.set_default_color_theme("blue")

        self.puerto_serial = None
        self.hilo_lectura = None
        self.leyendo = False

        self.frecuencias = []
        self.ganancias = []

        # Estado interno guardado de telemetría por defecto
        self.datos_menu_actuales = {
            "cursor": 0,
            "estado": 0,
            "f_ini": 100,
            "f_fin": 10000,
            "salto": 1000,
            "paso": 10,
            "tiempo": 500,
            "set_ini": 0,
            "set_fin": 0
        }

        # --- PANEL SUPERIOR: Conexión Serial ---
        self.frame_top = ctk.CTkFrame(self, corner_radius=10)
        self.frame_top.pack(side="top", fill="x", padx=15, pady=(15, 8))

        self.label_puerto = ctk.CTkLabel(self.frame_top, text="Puerto Serial:", font=("Arial", 14, "bold"))
        self.label_puerto.pack(side="left", padx=(15, 8), pady=12)

        puertos_disponibles = [p.device for p in serial.tools.list_ports.comports()]
        self.combo_puertos = ctk.CTkComboBox(
            self.frame_top, 
            values=puertos_disponibles if puertos_disponibles else ["Ninguno"],
            width=140
        )
        self.combo_puertos.pack(side="left", padx=8, pady=12)

        self.btn_refrescar = ctk.CTkButton(
            self.frame_top, 
            text="Refrescar", 
            width=90,
            command=self.actualizar_puertos
        )
        self.btn_refrescar.pack(side="left", padx=6, pady=12)

        self.btn_conectar = ctk.CTkButton(
            self.frame_top, 
            text="Conectar", 
            command=self.toggle_conexion,
            width=120,
            fg_color="#1f538d",
            hover_color="#14375e"
        )
        self.btn_conectar.pack(side="left", padx=10, pady=12)

        self.label_estado_conexion = ctk.CTkLabel(
            self.frame_top, 
            text="Estado: Desconectado", 
            text_color="#888888",
            font=("Arial", 13)
        )
        self.label_estado_conexion.pack(side="right", padx=15, pady=12)

        # --- CONTENEDOR PRINCIPAL: Alterna entre Réplica de OLED y Gráfico de Bode ---
        self.frame_principal = ctk.CTkFrame(self, corner_radius=10)
        self.frame_principal.pack(side="bottom", fill="both", expand=True, padx=15, pady=(0, 15))

        # ==========================================================
        # 1. PANTALLA DEL MENÚ (Caja estilizada y amplia con presencia de instrumento)
        # ==========================================================
        self.frame_menu = ctk.CTkFrame(self.frame_principal, fg_color="transparent")

        # Caja OLED amplia: expand=True y fill="both" para aprovechar toda la altura disponible
        self.caja_oled = ctk.CTkFrame(
            self.frame_menu, 
            fg_color="#080808", 
            border_color="#1f77d0", 
            border_width=2, 
            corner_radius=16
        )
        self.caja_oled.pack(pady=25, padx=60, fill="both", expand=True)

        # Encabezado principal elegante
        self.label_titulo_oled = ctk.CTkLabel(
            self.caja_oled, 
            text="--- ANALIZADOR ---", 
            font=("Consolas", 28, "bold"),
            text_color="#38bdf8"
        )
        self.label_titulo_oled.pack(pady=(35, 8))

        # Subtítulo refinado (indica el contexto de operación sin palabras toscas como 'submenú')
        self.label_subtitulo_oled = ctk.CTkLabel(
            self.caja_oled, 
            text="CONFIGURACIÓN DE BARRIDO", 
            font=("Consolas", 15, "bold"),
            text_color="#64748b"
        )
        self.label_subtitulo_oled.pack(pady=(0, 25))

        # Separador decorativo sutil
        self.separador = ctk.CTkFrame(self.caja_oled, height=1, fg_color="#1e293b")
        self.separador.pack(fill="x", padx=50, pady=(0, 20))

        # 4 Líneas del Menú con tipografía destacada y espaciado vertical cómodo
        self.lineas_labels = []
        for i in range(4):
            lbl = ctk.CTkLabel(
                self.caja_oled, 
                text=f"Línea {i+1}", 
                font=("Consolas", 24, "bold"),
                anchor="w",
                justify="left"
            )
            lbl.pack(fill="x", padx=70, pady=12)
            self.lineas_labels.append(lbl)

        # Barra inferior de avisos / errores del sistema
        self.label_msg_oled = ctk.CTkLabel(
            self.caja_oled, 
            text="", 
            font=("Consolas", 16, "bold"),
            text_color="#ef4444"
        )
        self.label_msg_oled.pack(side="bottom", pady=(0, 25))

        self.frame_menu.pack(fill="both", expand=True)

        # ==========================================================
        # 2. PANTALLA DEL GRÁFICO (Oculta por defecto hasta iniciar barrido)
        # ==========================================================
        self.frame_grafico = ctk.CTkFrame(self.frame_principal, fg_color="transparent")

        self.fig, self.ax = plt.subplots(figsize=(8.5, 4.6))
        self.fig.patch.set_facecolor('#1a1a1a')
        self.ax.set_facecolor('#222222')

        self.ax.tick_params(colors='white', labelsize=11)
        self.ax.xaxis.label.set_color('white')
        self.ax.yaxis.label.set_color('white')
        self.ax.title.set_color('white')

        self.linea, = self.ax.plot([], [], marker='o', markersize=4, linestyle='-', color='#00d4ff', linewidth=2)
        self.ax.set_xscale('log')
        self.ax.set_title('Diagrama de Bode - Respuesta en Amplitud', fontsize=15, pad=10)
        self.ax.set_xlabel('Frecuencia (Hz)', fontsize=13)
        self.ax.set_ylabel('Ganancia (dB)', fontsize=13)
        self.ax.grid(True, which="both", ls="--", color='#444444', alpha=0.6)

        self.canvas = FigureCanvasTkAgg(self.fig, master=self.frame_grafico)
        self.canvas.get_tk_widget().pack(side="top", fill="both", expand=True, pady=(10, 5), padx=10)

        # Barra de herramientas de Matplotlib (Zoom, Pan, Guardar)
        self.toolbar = NavigationToolbar2Tk(self.canvas, self.frame_grafico)
        self.toolbar.update()
        self.toolbar.pack(side="top", fill="x", padx=10)

        # Botón para volver al menú al finalizar la medición
        self.btn_volver = ctk.CTkButton(
            self.frame_grafico, 
            text="Volver al Menú", 
            command=self.volver_al_menu, 
            fg_color="#16a34a",
            hover_color="#15803d",
            height=38,
            font=("Arial", 14, "bold")
        )
        self.btn_volver.pack(side="top", pady=(10, 15))

        # Protocolo de cierre limpio de la app
        self.protocol("WM_DELETE_WINDOW", self.cerrar_aplicacion)

        # Refrescar vista inicial
        self.actualizar_vista_menu(self.datos_menu_actuales)

    def actualizar_puertos(self):
        puertos = [p.device for p in serial.tools.list_ports.comports()]
        self.combo_puertos.configure(values=puertos if puertos else ["Ninguno"])
        if puertos:
            self.combo_puertos.set(puertos[0])

    def toggle_conexion(self):
        if self.puerto_serial and self.puerto_serial.is_open:
            self.desconectar()
        else:
            self.conectar()

    def conectar(self):
        puerto = self.combo_puertos.get()
        if not puerto or puerto == "Ninguno":
            self.label_estado_conexion.configure(text="Error: Seleccione puerto válido", text_color="#ff5555")
            return
        try:
            self.puerto_serial = serial.Serial(puerto, 115200, timeout=1)
            self.btn_conectar.configure(text="Desconectar", fg_color="#dc2626", hover_color="#b91c1c")
            self.label_estado_conexion.configure(text=f"Conectado a {puerto}", text_color="#22c55e")
            self.leyendo = True
            self.hilo_lectura = threading.Thread(target=self.leer_datos, daemon=True)
            self.hilo_lectura.start()
        except serial.SerialException as e:
            self.label_estado_conexion.configure(text=f"Fallo conexión: {e}", text_color="#ff5555")

    def desconectar(self):
        self.leyendo = False
        if self.puerto_serial:
            try:
                self.puerto_serial.close()
            except Exception:
                pass
        self.btn_conectar.configure(text="Conectar", fg_color="#1f538d", hover_color="#14375e")
        self.label_estado_conexion.configure(text="Estado: Desconectado", text_color="#888888")

    def cerrar_aplicacion(self):
        self.leyendo = False
        if self.puerto_serial and self.puerto_serial.is_open:
            try:
                self.puerto_serial.close()
            except Exception:
                pass
        self.quit()
        self.destroy()

    def volver_al_menu(self):
        self.frame_grafico.pack_forget()
        self.frame_menu.pack(fill="both", expand=True)

    def leer_datos(self):
        while self.leyendo and self.puerto_serial and self.puerto_serial.is_open:
            try:
                linea_cruda = self.puerto_serial.readline().decode('utf-8', errors='ignore').strip()
                if linea_cruda.startswith('{') and linea_cruda.endswith('}'):
                    datos = json.loads(linea_cruda)
                    self.after(0, self.procesar_json, datos)
            except Exception:
                pass

    def procesar_json(self, datos):
        tipo = datos.get("tipo")
        if tipo == "menu":
            self.datos_menu_actuales.update(datos)
            self.actualizar_vista_menu(self.datos_menu_actuales)
            self.label_msg_oled.configure(text="")

        elif tipo == "error":
            msg = datos.get("msg", "Error en el sistema")
            self.label_msg_oled.configure(text=f"ALERTA: {msg}")

        elif tipo == "info":
            msg = datos.get("msg", "")
            if msg == "Iniciando Barrido":
                self.frecuencias.clear()
                self.ganancias.clear()
                self.linea.set_data([], [])
                self.ax.set_title('Diagrama de Bode - Analizando en tiempo real...', fontsize=15)
                self.canvas.draw()
                self.frame_menu.pack_forget()
                self.frame_grafico.pack(fill="both", expand=True)
                self.btn_volver.configure(state="disabled")

            elif msg == "FIN_SECUENCIA":
                self.ax.set_title('Diagrama de Bode - BARRIDO FINALIZADO', fontsize=15)
                self.btn_volver.configure(state="normal")
                self.canvas.draw()

        elif tipo == "dato":
            f = datos.get("f")
            g = datos.get("g")
            if f is not None and g is not None:
                self.frecuencias.append(f)
                self.ganancias.append(g)
                self.linea.set_xdata(self.frecuencias)
                self.linea.set_ydata(self.ganancias)
                self.ax.relim()
                self.ax.autoscale_view()
                self.canvas.draw()

    def actualizar_vista_menu(self, datos):
        """
        Sincroniza y dibuja las 4 líneas de la OLED en la caja virtual
        """
        cursor = datos.get("cursor", 0)
        estado = datos.get("estado", ESTADO_PANTALLA_PRINCIPAL)
        f_ini = datos.get("f_ini", 100)
        f_fin = datos.get("f_fin", 10000)
        salto = datos.get("salto", 1000)
        paso = datos.get("paso", 10)
        tiempo = datos.get("tiempo", 500)

        etiqueta_salto = formatear_salto_str(salto)

        # ==========================================
        # CASO 1: BARRIDO EN CURSO
        # ==========================================
        if estado == ESTADO_BARRIDO_EN_CURSO:
            self.label_subtitulo_oled.configure(text="ADQUISICIÓN EN CURSO", text_color="#facc15")
            self.lineas_labels[0].configure(text="", text_color="white")
            self.lineas_labels[1].configure(text="   >> MIDIENDO... <<", text_color="#38bdf8")
            self.lineas_labels[2].configure(text="   Procesando respuesta en frecuencia...", text_color="#94a3b8")
            self.lineas_labels[3].configure(text="", text_color="white")
            return

        # ==========================================
        # CASO 2: AJUSTE DE PARÁMETROS DE FRECUENCIA
        # ==========================================
        es_ajuste_freq = estado in [
            ESTADO_SUBMENU_FRECUENCIA, 
            ESTADO_EDITANDO_F_INI, 
            ESTADO_EDITANDO_F_FIN, 
            ESTADO_EDITANDO_SALTO
        ]

        if es_ajuste_freq:
            # Subtítulo elegante de ingeniería
            self.label_subtitulo_oled.configure(text="AJUSTE DE FRECUENCIA DE ESTÍMULO", text_color="#38bdf8")

            # Línea 0: F. INI
            pref_0 = "# " if estado == ESTADO_EDITANDO_F_INI else ("> " if cursor == 0 else "  ")
            txt_0 = f"{pref_0}F. INI: {f_ini} HZ"
            col_0 = "#facc15" if estado == ESTADO_EDITANDO_F_INI else ("#4ade80" if cursor == 0 else "#f1f5f9")
            self.lineas_labels[0].configure(text=txt_0, text_color=col_0)

            # Línea 1: F. FIN
            pref_1 = "# " if estado == ESTADO_EDITANDO_F_FIN else ("> " if cursor == 1 else "  ")
            txt_1 = f"{pref_1}F. FIN: {f_fin} HZ"
            col_1 = "#facc15" if estado == ESTADO_EDITANDO_F_FIN else ("#4ade80" if cursor == 1 else "#f1f5f9")
            self.lineas_labels[1].configure(text=txt_1, text_color=col_1)

            # Línea 2: SALTO (10 HZ, 100 HZ, 1 KHZ, 10 KHZ, 100 KHZ)
            pref_2 = "# " if estado == ESTADO_EDITANDO_SALTO else ("> " if cursor == 2 else "  ")
            txt_2 = f"{pref_2}SALTO: [{etiqueta_salto}]"
            col_2 = "#facc15" if estado == ESTADO_EDITANDO_SALTO else ("#4ade80" if cursor == 2 else "#f1f5f9")
            self.lineas_labels[2].configure(text=txt_2, text_color=col_2)

            # Línea 3: VOLVER
            pref_3 = "> " if cursor == 3 else "  "
            txt_3 = f"{pref_3}VOLVER"
            col_3 = "#4ade80" if cursor == 3 else "#f1f5f9"
            self.lineas_labels[3].configure(text=txt_3, text_color=col_3)

        # ==========================================
        # CASO 3: MENÚ PRINCIPAL
        # ==========================================
        else:
            self.label_subtitulo_oled.configure(text="CONFIGURACIÓN DE BARRIDO", text_color="#64748b")

            # Línea 0: FRECUENCIA
            pref_0 = "> " if cursor == 0 else "  "
            txt_0 = f"{pref_0}FRECUENCIA"
            col_0 = "#4ade80" if cursor == 0 else "#f1f5f9"
            self.lineas_labels[0].configure(text=txt_0, text_color=col_0)

            # Línea 1: PASO
            pref_1 = "# " if estado == ESTADO_EDITANDO_PASO else ("> " if cursor == 1 else "  ")
            txt_1 = f"{pref_1}PASO: {paso} HZ"
            col_1 = "#facc15" if estado == ESTADO_EDITANDO_PASO else ("#4ade80" if cursor == 1 else "#f1f5f9")
            self.lineas_labels[1].configure(text=txt_1, text_color=col_1)

            # Línea 2: TIEMPO
            pref_2 = "# " if estado == ESTADO_EDITANDO_TIEMPO else ("> " if cursor == 2 else "  ")
            txt_2 = f"{pref_2}TIEMPO: {tiempo} MS"
            col_2 = "#facc15" if estado == ESTADO_EDITANDO_TIEMPO else ("#4ade80" if cursor == 2 else "#f1f5f9")
            self.lineas_labels[2].configure(text=txt_2, text_color=col_2)

            # Línea 3: INICIAR BARRIDO
            pref_3 = "> " if cursor == 3 else "  "
            txt_3 = f"{pref_3}INICIAR BARRIDO"
            col_3 = "#22c55e" if cursor == 3 else "#f1f5f9"
            self.lineas_labels[3].configure(text=txt_3, text_color=col_3)

if __name__ == "__main__":
    app = AnalizadorBodeApp()
    app.mainloop()
