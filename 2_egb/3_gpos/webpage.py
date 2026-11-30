import json
import fcntl
import os
import queue
import select
import threading
import time
from collections import deque

import pandas as pd
import streamlit as st


st.set_page_config(page_title="Control de Carga Electrónica", layout="wide")

UART_LOCK_PATH = "/tmp/esp32_link.lock"

if "link_fd" not in st.session_state:
    st.session_state.link_fd = None
    st.session_state.uart_lock_fd = None
    st.session_state.reader_thread = None
    st.session_state.stop_event = None
    st.session_state.rx_queue = queue.Queue(maxsize=512)
    st.session_state.response_queue = queue.Queue(maxsize=128)
    st.session_state.current_data = {
        "v": 0.0,
        "i": 0.0,
        "p": 0.0,
        "setpoint": 0.0,
        "mode": None,
        "configured_setpoint": None,
        "adc_voltage_mv": None,
        "adc_current_mv": None,
        "medido": 0.0,
        "pwm": 0.0,
        "v_max_cfg": None,
        "i_max_cfg": None,
        "load_enabled": None,
        "alarm_active": None,
        "alarm_ovp": None,
        "alarm_ocp": None,
        "start_blocked": None,
        "current_zero_ready": None,
        "current_zero_offset_mv": None,
        "timestamp_us": 0,
        "telemetry_received_at": 0.0,
    }
    st.session_state.history = deque(maxlen=60)
    st.session_state.last_response = ""

if "uart_lock_fd" not in st.session_state:
    st.session_state.uart_lock_fd = None
if "response_queue" not in st.session_state:
    st.session_state.response_queue = queue.Queue(maxsize=128)


def serial_reader(fd, rx_queue, response_queue, stop_event):
    """Lee lineas del dispositivo /dev/esp32_link y las pasa al hilo Streamlit."""
    pending = bytearray()
    while not stop_event.is_set():
        try:
            readable, _, _ = select.select([fd], [], [], 0.2)
            if not readable:
                continue
            chunk = os.read(fd, 512)
            if not chunk:
                continue
            pending.extend(chunk)
            while b"\n" in pending:
                raw_line, _, remainder = pending.partition(b"\n")
                pending = bytearray(remainder)
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    message = json.loads(line)
                except json.JSONDecodeError:
                    # Solo mostramos respuestas ASCII del protocolo. Ignora
                    # fragmentos o bytes corruptos para no contaminar la UI.
                    if line == "READY carga_electronica" or line == "PONG" or line.startswith(("OK ", "ERR ")):
                        message = {"type": "response", "text": line}
                    else:
                        continue
                target_queue = response_queue if message.get("type") == "response" else rx_queue
                try:
                    target_queue.put_nowait(message)
                except queue.Full:
                    try:
                        target_queue.get_nowait()
                    except queue.Empty:
                        pass
                    target_queue.put_nowait(message)
        except (OSError, ValueError):
            if not stop_event.is_set():
                try:
                    rx_queue.put_nowait({"type": "error", "text": "Se perdió el acceso al UART."})
                except queue.Full:
                    pass
            break


def send_command(command):
    """Envía una línea del protocolo ASCII que interpreta uart_bridge.c."""
    fd = st.session_state.link_fd
    if fd is None:
        return False
    payload = (command + "\n").encode("ascii")
    sent = 0
    try:
        while sent < len(payload):
            sent += os.write(fd, payload[sent:])
    except OSError as error:
        st.session_state.last_response = f"Error UART: {error}"
        return False
    return True


def send_command_and_wait(command, expected_response, timeout_s=2.0):
    """Envía un comando y espera el ACK correspondiente de la ESP32.

    Mientras llega la respuesta, conserva la telemetría recibida en el historial.
    """
    if not send_command(command):
        return False, "No hay una conexión UART abierta."

    deadline = time.monotonic() + timeout_s
    rx_queue = st.session_state.rx_queue
    response_queue = st.session_state.response_queue
    while time.monotonic() < deadline:
        # El fragmento de telemetría consume rx_queue en paralelo. Las respuestas
        # ASCII viajan por otra cola para que ningún rerun pueda tragarse un ACK.
        while True:
            try:
                telemetry = rx_queue.get_nowait()
            except queue.Empty:
                break
            if telemetry.get("type") == "telemetry":
                update_telemetry(telemetry)
            elif telemetry.get("type") == "error":
                st.session_state.last_response = telemetry.get("text", "")
                return False, st.session_state.last_response

        remaining = deadline - time.monotonic()
        try:
            message = response_queue.get(timeout=min(0.1, max(remaining, 0.0)))
        except queue.Empty:
            continue

        response = message.get("text", "")
        st.session_state.last_response = response
        if response == expected_response:
            return True, response
        if response.startswith("ERR"):
            return False, response

    return False, (
        f"Sin respuesta {expected_response} de la ESP32 (tiempo agotado). "
        "Verificá que no haya otro lector del UART y la línea TX de la Raspberry hacia RX de la ESP32."
    )


def send_start_with_legacy_fallback(mode, setpoint):
    """Usa START atómico y cae al protocolo anterior solo si no existe START."""
    started, response = send_command_and_wait(
        f"START {mode} {setpoint:.6g}", "OK START"
    )
    if started or response != "ERR COMMAND":
        return started, response

    # Firmware anterior: primero configura modo y consigna; ARM habilita el lazo.
    legacy_steps = (
        (f"MODE {mode}", "OK MODE"),
        (f"SETPOINT {setpoint:.6g}", "OK SETPOINT"),
        ("ARM", "OK ARM"),
    )
    for command, expected in legacy_steps:
        ok, result = send_command_and_wait(command, expected)
        if not ok:
            return False, f"START no soportado; falló {command}: {result}"
    return True, "OK ARM (protocolo compatible)"


def wait_for_load_status(mode, setpoint, after_received_at, timeout_s=2.0):
    """Espera telemetría posterior al START que confirme el estado real del PID."""
    deadline = time.monotonic() + timeout_s
    rx_queue = st.session_state.rx_queue
    candidate_status = None
    candidate_since = None
    while time.monotonic() < deadline:
        current = st.session_state.current_data
        same_config = (
            current.get("mode") == mode
            and current.get("configured_setpoint") is not None
            and abs(float(current["configured_setpoint"]) - setpoint) < 0.0005
        )
        if current.get("telemetry_received_at", 0.0) > after_received_at and same_config:
            if current.get("load_enabled") is None:
                status = "legacy"
            elif current.get("alarm_active"):
                status = "alarm"
            elif current.get("start_blocked"):
                status = "blocked"
            elif current.get("load_enabled"):
                return "running"
            else:
                status = "stopped"
            # El ACK UART llega antes de que SysMan actualice PID/telemetría.
            # Esperamos una transición estable para no confundir una muestra vieja.
            if status != candidate_status:
                candidate_status = status
                candidate_since = time.monotonic()
            elif time.monotonic() - candidate_since >= 0.25:
                return status
        else:
            candidate_status = None
            candidate_since = None

        try:
            message = rx_queue.get(timeout=min(0.1, max(deadline - time.monotonic(), 0.0)))
        except queue.Empty:
            continue
        if message.get("type") == "telemetry":
            update_telemetry(message)
        elif message.get("type") == "error":
            st.session_state.last_response = message.get("text", "")
            return "link_error"
    return "timeout"


def wait_for_limit_readback(ovp_v, ocp_a, after_received_at, timeout_s=2.0):
    """Espera que la telemetría confirme los umbrales aplicados en el firmware."""
    deadline = time.monotonic() + timeout_s
    rx_queue = st.session_state.rx_queue
    while time.monotonic() < deadline:
        current = st.session_state.current_data
        if current.get("telemetry_received_at", 0.0) > after_received_at:
            actual_ovp = current.get("v_max_cfg")
            actual_ocp = current.get("i_max_cfg")
            if actual_ovp is not None and actual_ocp is not None:
                if abs(actual_ovp - ovp_v) < 0.01 and abs(actual_ocp - ocp_a) < 0.001:
                    return True
        try:
            message = rx_queue.get(timeout=min(0.1, max(deadline - time.monotonic(), 0.0)))
        except queue.Empty:
            continue
        if message.get("type") == "telemetry":
            update_telemetry(message)
        elif message.get("type") == "error":
            st.session_state.last_response = message.get("text", "")
            return False
    return False


def disconnect():
    stop_event = st.session_state.stop_event
    if stop_event is not None:
        stop_event.set()
    fd = st.session_state.link_fd
    st.session_state.link_fd = None
    if fd is not None:
        try:
            os.close(fd)
        except OSError:
            pass
    thread = st.session_state.reader_thread
    if thread is not None and thread.is_alive():
        thread.join(timeout=0.5)
    st.session_state.reader_thread = None
    st.session_state.stop_event = None
    lock_fd = st.session_state.uart_lock_fd
    st.session_state.uart_lock_fd = None
    if lock_fd is not None:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            os.close(lock_fd)
        except OSError:
            pass


def update_telemetry(data):
    voltage = float(data.get("voltage_v", 0.0))
    current = float(data.get("current_a", 0.0))
    target_current = float(data.get("target_current_a", 0.0))
    dac_output = int(data.get("dac_output", 0))
    adc_voltage_mv = data.get("adc_voltage_mv")
    adc_current_mv = data.get("adc_current_mv")
    st.session_state.current_data.update(
        {
            "v": voltage,
            "i": current,
            "p": voltage * current,
            "setpoint": target_current,
            "mode": data.get("mode"),
            "configured_setpoint": data.get("setpoint"),
            "adc_voltage_mv": float(adc_voltage_mv) if adc_voltage_mv is not None else None,
            "adc_current_mv": float(adc_current_mv) if adc_current_mv is not None else None,
            "medido": current,
            "pwm": dac_output,
            "timestamp_us": int(data.get("timestamp_us", 0)),
            "telemetry_received_at": time.monotonic(),
            "load_enabled": bool(data["load_enabled"]) if "load_enabled" in data else None,
            "alarm_active": bool(data["alarm_active"]) if "alarm_active" in data else None,
            "alarm_ovp": bool(data["alarm_ovp"]) if "alarm_ovp" in data else None,
            "alarm_ocp": bool(data["alarm_ocp"]) if "alarm_ocp" in data else None,
            "start_blocked": bool(data["start_blocked"]) if "start_blocked" in data else None,
            "v_max_cfg": float(data["limit_ovp_v"]) if "limit_ovp_v" in data else None,
            "i_max_cfg": float(data["limit_ocp_a"]) if "limit_ocp_a" in data else None,
            "current_zero_ready": bool(data["current_zero_ready"]) if "current_zero_ready" in data else None,
            "current_zero_offset_mv": float(data["current_zero_offset_mv"]) if "current_zero_offset_mv" in data else None,
        }
    )
    st.session_state.history.append(
        {
            "Tiempo": data.get("timestamp_us", time.time() * 1_000_000) / 1_000_000,
            "Objetivo (A)": target_current,
            "Medido": current,
            "Salida DAC": dac_output,
        }
    )

st.sidebar.title("Conexión RPi - ESP32")
port = st.sidebar.text_input("Dispositivo", "/dev/esp32_link")
st.sidebar.caption("UART configurada a 115200, 8N1 por el driver del kernel.")

if st.sidebar.button("Conectar / Desconectar"):
    if st.session_state.link_fd is None:
        lock_fd = None
        fd = None
        lock_acquired = False
        try:
            # Solo una sesión/proceso puede leer y escribir el UART a la vez.
            lock_fd = os.open(UART_LOCK_PATH, os.O_CREAT | os.O_RDONLY, 0o666)
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            lock_acquired = True
            fd = os.open(port, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
            stop_event = threading.Event()
            rx_queue = queue.Queue(maxsize=512)
            response_queue = queue.Queue(maxsize=128)
            reader_thread = threading.Thread(
                target=serial_reader,
                args=(fd, rx_queue, response_queue, stop_event),
                daemon=True,
            )
            st.session_state.link_fd = fd
            st.session_state.uart_lock_fd = lock_fd
            st.session_state.stop_event = stop_event
            st.session_state.rx_queue = rx_queue
            st.session_state.response_queue = response_queue
            st.session_state.reader_thread = reader_thread
            st.session_state.current_data.update(
                {
                    "v": 0.0,
                    "i": 0.0,
                    "p": 0.0,
                    "setpoint": 0.0,
                    "mode": None,
                    "configured_setpoint": None,
                    "adc_voltage_mv": None,
                    "adc_current_mv": None,
                    "v_max_cfg": None,
                    "i_max_cfg": None,
                    "load_enabled": None,
                    "alarm_active": None,
                    "alarm_ovp": None,
                    "alarm_ocp": None,
                    "start_blocked": None,
                    "current_zero_ready": None,
                    "current_zero_offset_mv": None,
                    "timestamp_us": 0,
                    "telemetry_received_at": 0.0,
                }
            )
            st.session_state.history.clear()
            st.session_state.last_response = ""
            reader_thread.start()
            st.sidebar.success("Conectado al ESP32")
        except BlockingIOError as error:
            if fd is not None:
                os.close(fd)
            if lock_fd is not None:
                if lock_acquired:
                    fcntl.flock(lock_fd, fcntl.LOCK_UN)
                os.close(lock_fd)
            if lock_acquired:
                st.sidebar.error(f"UART no disponible en {port}: {error}")
            else:
                st.sidebar.error(
                    "UART ocupado por otra pestaña, esp32-ctl u otro proceso. "
                    "Desconectá esa sesión antes de conectar esta."
                )
        except OSError as error:
            if fd is not None:
                os.close(fd)
            if lock_fd is not None:
                try:
                    fcntl.flock(lock_fd, fcntl.LOCK_UN)
                except OSError:
                    pass
                os.close(lock_fd)
            st.sidebar.error(f"Error abriendo {port}: {error}")
    else:
        disconnect()
        st.sidebar.warning("Desconectado")

if st.session_state.last_response:
    st.sidebar.caption(f"ESP32: {st.session_state.last_response}")

if st.sidebar.button("Probar comunicación UART"):
    ping_ok, ping_result = send_command_and_wait("PING", "PONG")
    if ping_ok:
        st.sidebar.success("UART bidireccional: PONG recibido")
    else:
        st.sidebar.error(f"La prueba PING no recibió respuesta: {ping_result}")

# Aplicar en el hilo principal los mensajes acumulados por el lector.
while True:
    try:
        message = st.session_state.rx_queue.get_nowait()
    except queue.Empty:
        break
    if message.get("type") == "telemetry":
        update_telemetry(message)
    elif message.get("type") == "error":
        st.session_state.last_response = message.get("text", "")

st.title("⚡ Dashboard de Carga Electrónica")
st.subheader("Mediciones actuales")
col1, col2, col3 = st.columns(3)
col1.metric("Tensión (V)", f"{st.session_state.current_data['v']:.3f} V")
col2.metric("Corriente (A)", f"{st.session_state.current_data['i']:.3f} A")
col3.metric("Potencia (W)", f"{st.session_state.current_data['p']:.2f} W")

active_mode = st.session_state.current_data.get("mode")
active_setpoint = st.session_state.current_data.get("configured_setpoint")
if active_mode == "CR":
    active_setpoint_text = f"{active_setpoint:.2f} Ω" if active_setpoint is not None else "—"
elif active_mode == "CC":
    active_setpoint_text = f"{active_setpoint:.3f} A" if active_setpoint is not None else "—"
else:
    active_setpoint_text = "—"
if active_mode in ("CC", "CR"):
    st.info(
        f"Estado informado por ESP32: **{active_mode}** · "
        f"Consigna: **{active_setpoint_text}** · "
        f"Corriente objetivo calculada: **{st.session_state.current_data['setpoint']:.3f} A**"
    )
else:
    st.caption("Esperando que la ESP32 envíe modo y consigna activos por UART.")

zero_ready = st.session_state.current_data.get("current_zero_ready")
if zero_ready is True:
    st.caption("Cero del sensor de corriente calibrado al arrancar con la carga detenida.")
elif st.session_state.link_fd is not None:
    st.warning("Calibrando el cero de corriente (~3 s). Mantené la carga sin corriente hasta que finalice.")

load_enabled = st.session_state.current_data.get("load_enabled")
alarm_active = st.session_state.current_data.get("alarm_active")
start_blocked = st.session_state.current_data.get("start_blocked")
if alarm_active:
    alarm_reasons = []
    if st.session_state.current_data.get("alarm_ovp"):
        alarm_reasons.append("OVP: tensión sobre el límite")
    if st.session_state.current_data.get("alarm_ocp"):
        alarm_reasons.append("OCP: corriente sobre el límite")
    reason_text = " y ".join(alarm_reasons) if alarm_reasons else "protección activa"
    st.error(f"{reason_text}. La ESP32 detuvo la carga; revisá mediciones y límites antes de rearmar.")
elif start_blocked:
    st.error("Inicio bloqueado: la consigna calculada supera el límite OCP o la medición supera OVP/OCP.")
elif load_enabled is True:
    if st.session_state.current_data.get("setpoint", 0.0) <= 0.0005:
        st.warning("PID habilitado, pero la consigna activa informada por la ESP32 es 0 A; la carga no está solicitando corriente.")
    else:
        st.success("Lazo de control habilitado según telemetría de la ESP32.")
elif load_enabled is False:
    st.warning("Carga detenida según telemetría de la ESP32.")
elif st.session_state.current_data.get("mode") is not None:
    st.warning("El firmware no informa el estado de carga ni los límites reales. Actualizá y flasheá el firmware EGA.")

with st.expander("Diagnóstico de calibración ADC"):
    adc_voltage_mv = st.session_state.current_data["adc_voltage_mv"]
    adc_current_mv = st.session_state.current_data["adc_current_mv"]
    if adc_voltage_mv is None or adc_current_mv is None:
        st.caption("El firmware actual aún no envía las lecturas ADC de diagnóstico.")
    else:
        adc_col1, adc_col2 = st.columns(2)
        adc_col1.metric("ADC VIN · GPIO1", f"{adc_voltage_mv:.0f} mV")
        adc_col2.metric("ADC VSENS · GPIO2", f"{adc_current_mv:.0f} mV")
        zero_offset = st.session_state.current_data.get("current_zero_offset_mv")
        if zero_offset is not None:
            st.metric("Offset de cero de corriente", f"{zero_offset:.1f} mV")
        st.caption("Lecturas calibradas y filtradas que se usan como entrada de las tablas de escala.")

zero_ready = st.session_state.current_data.get("current_zero_ready")
st.divider()
col_ctrl, col_lim = st.columns(2)

with col_ctrl:
    st.subheader("Control del lazo")
    modo = st.radio("Modo a enviar", ["Corriente constante (CC)", "Resistencia constante (CR)"])
    modo_str = "CC" if "Corriente" in modo else "CR"
    unidad = "A" if modo_str == "CC" else "Ω"
    minimum = 0.01 if modo_str == "CC" else 1.0
    maximum = 5.0 if modo_str == "CC" else 10000.0
    setpoint = st.number_input(
        f"Consigna a enviar ({unidad})",
        min_value=minimum,
        max_value=maximum,
        value=minimum,
        step=0.1,
        format="%.3f" if modo_str == "CC" else "%.1f",
        key=f"setpoint_{modo_str.lower()}",
    )
    iniciar = st.button(
        "Iniciar carga",
        type="primary",
        use_container_width=True,
        disabled=(st.session_state.link_fd is None),
    )

    validation_messages = []
    if modo_str == "CR" and setpoint > 0.0:
        estimated_current = st.session_state.current_data["v"] / setpoint
        if estimated_current > 0.20:
            validation_messages.append(
                f"Con los {st.session_state.current_data['v']:.2f} V que informa la ESP32 "
                f"y {setpoint:.2f} Ω, V/R estima {estimated_current:.2f} A. "
                "El informe solo documenta calibración de corriente hasta 0.20 A; "
                "verifica el límite real del circuito antes de enviar esta consigna."
            )
    else:
        estimated_current = setpoint if modo_str == "CC" else 0.0

    active_ocp = st.session_state.current_data.get("i_max_cfg")
    if active_ocp is not None and estimated_current > active_ocp:
        validation_messages.append(
            f"La consigna equivale a {estimated_current:.3f} A y supera el OCP activo "
            f"({active_ocp:.3f} A); el firmware rechazará el inicio."
        )
    if validation_messages:
        st.warning("\n\n".join(validation_messages))
    if zero_ready is not True and st.session_state.link_fd is not None:
        st.caption("El cero del sensor todavía se está calibrando. Iniciar quedará bloqueado hasta que termine.")

    if iniciar:
        if zero_ready is not True:
            st.error("La carga no se inició: esperá a que termine la calibración de cero de corriente.")
        elif modo_str == "CR" and setpoint < 1.0:
            st.error("En modo CR la resistencia debe ser de al menos 1 Ω.")
        else:
            telemetry_before_start = st.session_state.current_data.get("telemetry_received_at", 0.0)
            start_ok, start_result = send_start_with_legacy_fallback(modo_str, setpoint)
            if not start_ok:
                st.error(
                    f"La ESP32 no confirmó el inicio ({start_result}). "
                    "Comprobá el lector UART único, el cable TX/RX y que el firmware EGA esté actualizado."
                )
            else:
                status = wait_for_load_status(modo_str, setpoint, telemetry_before_start)
                if status == "running":
                    st.success(f"Carga iniciada: {modo_str} @ {setpoint:.6g} {unidad}")
                elif status == "alarm":
                    st.error("Inicio bloqueado por OVP/OCP; revisá el indicador de protección y los límites.")
                elif status == "blocked":
                    st.error("La ESP32 rechazó el inicio: el cero aún no está calibrado, la consigna excede OCP o una medición supera un límite.")
                elif status == "legacy":
                    st.error("La ESP32 aceptó START pero el firmware no reporta el estado. Flasheá la versión EGA actualizada.")
                elif status == "stopped":
                    st.error("La ESP32 recibió START, pero la telemetría sigue indicando la carga detenida.")
                else:
                    st.error("La ESP32 aceptó START, pero no llegó telemetría nueva para verificar si arrancó.")

    if st.button("Detener carga", use_container_width=True):
        stop_ok, stop_result = send_command_and_wait("STOP", "OK STOP")
        if stop_ok:
            st.success("Carga detenida")
        else:
            st.error(f"No se confirmó la parada: {stop_result}")

with col_lim:
    st.subheader("Límites de protección")
    limits = st.session_state.current_data
    actual_ovp = limits.get("v_max_cfg")
    actual_ocp = limits.get("i_max_cfg")
    if actual_ovp is None or actual_ocp is None:
        st.warning("Esperando lectura de OVP/OCP desde la ESP32; los valores no están confirmados aún.")
        actual_ovp = 15.0 if actual_ovp is None else actual_ovp
        actual_ocp = 0.5 if actual_ocp is None else actual_ocp
    else:
        st.info(f"Límites activos informados por ESP32: **OVP {actual_ovp:.2f} V** · **OCP {actual_ocp:.3f} A**")
    st.caption("El firmware conserva los límites en RAM: vuelven a los valores iniciales al reiniciar la ESP32.")
    with st.expander("Modificar límites"):
        new_v_max = st.number_input("Nuevo límite OVP (V)", min_value=1.0, max_value=30.0, value=float(actual_ovp), step=0.5)
        new_i_max = st.number_input("Nuevo límite OCP (A)", min_value=0.01, max_value=5.0, value=float(actual_ocp), step=0.01, format="%.3f")
        if new_i_max > 0.20:
            st.warning("La calibración de corriente disponible se comprobó hasta aproximadamente 0.20 A; por encima de ese valor el umbral OCP no está verificado con tus mediciones.")
        if st.button("Aplicar límites de seguridad"):
            limits_received_at = st.session_state.current_data.get("telemetry_received_at", 0.0)
            voltage_sent, voltage_result = send_command_and_wait(f"OVP {new_v_max:.6g}", "OK OVP")
            current_sent, current_result = (False, "No enviado")
            if voltage_sent:
                current_sent, current_result = send_command_and_wait(f"OCP {new_i_max:.6g}", "OK OCP")
            if voltage_sent and current_sent:
                if wait_for_limit_readback(new_v_max, new_i_max, limits_received_at):
                    st.success("OVP y OCP aplicados; la telemetría confirma los valores activos.")
                else:
                    st.warning("UART aceptó los comandos, pero la telemetría no confirmó los nuevos valores. No los tomes como límites activos.")
            elif not voltage_sent:
                st.error(f"La ESP32 no confirmó OVP: {voltage_result}")
            else:
                st.error(f"La ESP32 no confirmó OCP: {current_result}")

st.divider()
st.subheader("Monitoreo del PID")
if st.session_state.history:
    chart = pd.DataFrame(st.session_state.history).set_index("Tiempo")
    st.markdown("**Corriente objetivo (A)**")
    st.line_chart(chart[["Objetivo (A)"]])
    st.markdown("**Corriente medida (A)**")
    st.line_chart(chart[["Medido"]])
    st.markdown("**Salida del DAC (cuentas, 0–4095)**")
    st.line_chart(chart[["Salida DAC"]])
else:
    st.caption("Esperando telemetría JSON de la UART...")

time.sleep(1.0)
st.rerun()
