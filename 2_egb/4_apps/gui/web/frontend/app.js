/*
 * Interfaz web de la carga electronica programable.
 *
 * Vue 3 para la interfaz reactiva, uPlot para el grafico y Socket.IO para el
 * canal con el backend. Ningun paso de build: las tres librerias se sirven
 * localmente desde lib/, para que la aplicacion no dependa de tener internet
 * durante la demostracion.
 *
 * TD3 - UTN FRA - Evaluacion Globalizadora B
 */

const { createApp, ref, reactive, computed, onMounted } = Vue;

/* Ventana deslizante del grafico en modo normal, en segundos. */
const VENTANA_S = 30;

/* Fondo de escala minimo de cada eje.
 *
 * Sin esto, uPlot autoescala al rango de los datos: con la carga en reposo la
 * corriente vale 0 y el firmware la informa con formato %.3f, o sea cuantizada
 * a 1 mA. El autoescalado hace zoom sobre esos +-1 mA y la cuantizacion se ve
 * como una onda cuadrada que ocupa todo el alto del grafico. Fijando un piso
 * de escala, ese salto queda del tamanio que realmente tiene: despreciable. */
const ESCALA_MIN_A = 0.2;   /* amperes  */
const ESCALA_MIN_V = 5.0;   /* volts    */

/* Nombres legibles de las protecciones que informa el firmware. */
const PROTECCIONES = {
  OK:   'ninguna',
  TEMP: 'sobretemperatura',
  PLIM: 'limite de potencia',
  ILIM: 'sobrecorriente',
};

const dormir = ms => new Promise(r => setTimeout(r, ms));

createApp({
  setup() {
    const conectado     = ref(false);
    const mensajeEstado = ref('conectando...');
    const periodoMs     = ref(50);
    const congelado     = ref(false);
    const ultima        = reactive({});
    const bitacora      = ref([]);

    /* Valores de los campos editables. Se cargan desde la carga al conectar,
       no se adivinan: la fuente de verdad siempre es el firmware. */
    const setpoint = ref('0');
    const kp       = ref('0');
    const ki       = ref('0');
    const excit    = ref('');

    /* Captura de escalon */
    const capObjetivo  = ref('1.0');
    const capDuracion  = ref('5');
    const capturando   = ref(false);
    const capMensaje   = ref('');

    let socket  = null;
    let grafico = null;
    /* Buffer en formato uPlot: [tiempos, corrientes, tensiones]. */
    let datos   = [[], [], []];
    /* Durante una captura no se descartan muestras por ventana deslizante. */
    let enCaptura = false;
    /* Instante en que se aplico el escalon, para marcarlo en el grafico. */
    let tEscalon  = null;

    const textoProteccion = computed(() => {
      const p = ultima.PROT;
      if (!p) return '--';
      return PROTECCIONES[p] || p;
    });

    function fmt(v, dec) {
      if (v === null || v === undefined || Number.isNaN(v)) return '--';
      /* Normaliza el -0.000 que aparece cuando el INA219 lee ruido apenas
         por debajo de cero: es ruido de medicion, no un valor negativo. */
      const n = Object.is(v, -0) || (v < 0 && v > -Math.pow(10, -dec)) ? 0 : v;
      return n.toFixed(dec);
    }

    function registrar(ok, texto) {
      bitacora.value.unshift({
        ok,
        texto,
        hora: new Date().toLocaleTimeString('es-AR', { hour12: false }),
      });
      if (bitacora.value.length > 50) bitacora.value.pop();
    }

    /* ---------- grafico ---------- */

    /* Devuelve un rango que siempre incluye el cero y nunca es mas angosto
       que 'minimo'. Es lo que evita que el autoescalado amplifique la
       cuantizacion de la medicion cuando la carga esta en reposo. */
    function rangoConPiso(minimo) {
      return (u, dataMin, dataMax) => {
        const lo = Math.min(0, dataMin ?? 0);
        const hi = Math.max(minimo, dataMax ?? minimo);
        const margen = (hi - lo) * 0.05;
        return [lo - margen, hi + margen];
      };
    }

    function anchoDisponible() {
      const cont = document.getElementById('grafico');
      return Math.max(320, cont ? cont.clientWidth : 800);
    }

    function crearGrafico() {
      const ejeComun = {
        stroke: '#8b97a8',
        grid:   { stroke: '#2d3845', width: 1 },
        ticks:  { stroke: '#2d3845' },
        font:   '12px ui-monospace, monospace',
      };

      const opts = {
        width:  anchoDisponible(),
        height: 280,
        cursor: { drag: { x: true, y: false } },
        legend: { live: true },
        scales: {
          x: { time: true },
          A: { range: rangoConPiso(ESCALA_MIN_A) },
          V: { range: rangoConPiso(ESCALA_MIN_V) },
        },
        axes: [
          { ...ejeComun },
          { ...ejeComun, scale: 'A', stroke: '#4a9eff', size: 62,
            values: (u, vs) => vs.map(v => v.toFixed(3)) },
          { ...ejeComun, scale: 'V', side: 1, stroke: '#3ddc84', size: 56,
            values: (u, vs) => vs.map(v => v.toFixed(1)) },
        ],
        series: [
          {},
          { label: 'Corriente (A)', scale: 'A', stroke: '#4a9eff', width: 2 },
          { label: 'Tension (V)',   scale: 'V', stroke: '#3ddc84', width: 2 },
        ],
        hooks: {
          /* Marca vertical en el instante del escalon. */
          draw: [u => {
            if (tEscalon === null) return;
            const x = u.valToPos(tEscalon, 'x', true);
            if (x < u.bbox.left || x > u.bbox.left + u.bbox.width) return;
            const ctx = u.ctx;
            ctx.save();
            ctx.strokeStyle = '#ffb340';
            ctx.lineWidth = 1.5;
            ctx.setLineDash([5, 4]);
            ctx.beginPath();
            ctx.moveTo(x, u.bbox.top);
            ctx.lineTo(x, u.bbox.top + u.bbox.height);
            ctx.stroke();
            ctx.restore();
          }],
        },
      };

      grafico = new uPlot(opts, datos, document.getElementById('grafico'));

      window.addEventListener('resize', () => {
        if (grafico) grafico.setSize({ width: anchoDisponible(), height: 280 });
      });
    }

    function agregarMuestra(m) {
      datos[0].push(m.t);
      datos[1].push(m.I ?? null);
      datos[2].push(m.V ?? null);

      /* En captura se conserva todo; en modo normal, ventana deslizante. */
      if (!enCaptura) {
        const corte = m.t - VENTANA_S;
        let i = 0;
        while (i < datos[0].length && datos[0][i] < corte) i++;
        if (i > 0) {
          datos[0] = datos[0].slice(i);
          datos[1] = datos[1].slice(i);
          datos[2] = datos[2].slice(i);
        }
      }

      if (grafico && !congelado.value) grafico.setData(datos);
    }

    function limpiarGrafico() {
      datos = [[], [], []];
      tEscalon = null;
      if (grafico) grafico.setData(datos);
    }

    /* ---------- comandos ---------- */

    function enviar(param, valor) {
      return new Promise(resolve => {
        socket.emit('comando', { accion: 'set', param, valor }, r => {
          if (r && r.ok) {
            registrar(true, `SET ${param} ${valor}`);
            if (param === 'EXCIT') excit.value = String(valor).toUpperCase();
          } else {
            const detalle = r && r.status !== undefined
              ? `${r.error} [codigo ${r.status}]`
              : (r ? r.error : 'sin respuesta del servidor');
            registrar(false, `SET ${param} ${valor} -> ${detalle}`);
          }
          resolve(r);
        });
      });
    }

    function leer(param) {
      return new Promise(resolve => {
        socket.emit('comando', { accion: 'get', param }, r => {
          resolve(r && r.ok ? r.valor : null);
        });
      });
    }

    function aplicarSetpoint() {
      /* En CC el setpoint es corriente; en CR, resistencia. */
      enviar(ultima.MODE === 'CR' ? 'R' : 'I', setpoint.value);
    }

    async function leerTodo() {
      const [vi, vr, vkp, vki, vex] = await Promise.all(
        ['I', 'R', 'KP', 'KI', 'EXCIT'].map(leer)
      );
      if (vkp !== null) kp.value = vkp;
      if (vki !== null) ki.value = vki;
      if (vex !== null) excit.value = vex;
      const sp = ultima.MODE === 'CR' ? vr : vi;
      if (sp !== null) setpoint.value = sp;
      registrar(true, 'parametros releidos de la carga');
    }

    function setPeriodo(ms) {
      socket.emit('periodo', { ms });
    }

    /* ---------- captura de escalon ---------- */

    /*
     * Secuencia: se sube el muestreo a 50 Hz (el periodo del PID del firmware
     * es de 20 ms, asi que es lo mas fino que tiene sentido pedir), se graba
     * una linea de base con la carga en reposo, se aplica el escalon, se
     * registra la respuesta y se congela el grafico para poder analizarla.
     *
     * Limitacion a tener presente: esto es telemetria muestreada desde espacio
     * de usuario sobre un GPOS, no una captura del lazo. El scheduler de Linux
     * no es deterministico, asi que hay jitter entre muestras: se ve la
     * envolvente de la respuesta, no su dinamica fina.
     */
    async function capturarEscalon() {
      if (capturando.value) return;

      const objetivo = parseFloat(capObjetivo.value);
      const segundos = Math.max(1, Math.min(30, parseFloat(capDuracion.value) || 5));
      if (Number.isNaN(objetivo)) {
        capMensaje.value = 'la corriente objetivo no es un numero valido';
        return;
      }

      capturando.value = true;
      congelado.value = false;
      enCaptura = true;

      try {
        capMensaje.value = 'preparando: 50 Hz y corriente en cero...';
        setPeriodo(20);
        await enviar('I', 0);
        await dormir(600);

        limpiarGrafico();
        capMensaje.value = 'midiendo linea de base...';
        await dormir(800);

        capMensaje.value = `aplicando escalon a ${objetivo} A...`;
        tEscalon = Date.now() / 1000;
        const r = await enviar('I', objetivo);
        if (!r || !r.ok) {
          capMensaje.value = 'la carga rechazo el escalon; captura cancelada';
          return;
        }

        capMensaje.value = `registrando respuesta (${segundos} s)...`;
        await dormir(segundos * 1000);

        congelado.value = true;
        capMensaje.value =
          `captura terminada: ${datos[0].length} muestras. ` +
          `La linea punteada marca el escalon. El grafico esta congelado.`;
        registrar(true, `captura de escalon a ${objetivo} A`);

      } finally {
        enCaptura = false;
        capturando.value = false;
      }
    }

    /* ---------- ciclo de vida ---------- */

    onMounted(() => {
      crearGrafico();

      socket = io();

      socket.on('connect', () => {
        mensajeEstado.value = 'conectado al servidor';
      });

      socket.on('disconnect', () => {
        conectado.value = false;
        mensajeEstado.value = 'servidor desconectado';
      });

      socket.on('estado', e => {
        conectado.value = !!e.conectado;
        mensajeEstado.value = e.mensaje;
        /* Al (re)establecerse el enlace, sincroniza los campos editables con
           lo que realmente tiene la carga. */
        if (e.conectado) setTimeout(leerTodo, 300);
      });

      socket.on('config', c => {
        if (c.periodo_ms) periodoMs.value = c.periodo_ms;
      });

      socket.on('telemetria', m => {
        Object.assign(ultima, m);
        agregarMuestra(m);
      });
    });

    return {
      conectado, mensajeEstado, periodoMs, congelado, ultima, bitacora,
      setpoint, kp, ki, excit, textoProteccion,
      capObjetivo, capDuracion, capturando, capMensaje,
      fmt, enviar, aplicarSetpoint, leerTodo, setPeriodo, limpiarGrafico,
      capturarEscalon,
    };
  },
}).mount('#app');
