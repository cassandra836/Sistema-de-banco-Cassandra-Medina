import re
import sqlite3
import tkinter as tk
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from tkinter import messagebox, ttk

RUTA_BD = Path(__file__).with_name("banco.db")

DEPOSITO = "DEPOSITO"
RETIRO = "RETIRO"


# =====================================================================
# EXCEPCIONES DEL DOMINIO
# =====================================================================
class BancoError(Exception):
    """Error base de las reglas bancarias; su mensaje se muestra al usuario."""


class TitularInvalidoError(BancoError):
    """El nombre del titular está vacío o incompleto."""


class ImporteInvalidoError(BancoError):
    """El importe no es positivo o no tiene el formato correcto."""


class CuentaInexistenteError(BancoError):
    """No existe una cuenta con el número indicado."""


class SaldoInsuficienteError(BancoError):
    """El retiro excede el saldo disponible."""


# =====================================================================
# ENTIDADES
# =====================================================================
@dataclass(frozen=True)
class Cuenta:
    """Cuenta bancaria. El saldo se expresa en pesos (Decimal)."""
    numero: str
    titular: str
    saldo: Decimal


@dataclass(frozen=True)
class Movimiento:
    """Operación registrada en una cuenta."""
    numero_cuenta: str
    tipo: str
    importe: Decimal
    saldo_resultante: Decimal
    fecha: datetime


# =====================================================================
# CAPA DE DATOS
# =====================================================================
class RepositorioBancario:
    """Acceso a datos SQLite. Todas las consultas están parametrizadas."""

    # Columnas que debe tener cada tabla para ser compatible con esta versión.
    _ESQUEMA = {
        "cuentas": {"numero", "titular", "saldo"},
        "movimientos": {"id", "numero_cuenta", "tipo", "importe",
                        "saldo_resultante", "fecha"},
    }

    def __init__(self, ruta_bd=RUTA_BD):
        self.ruta_respaldo = None
        self._apartar_bd_incompatible(Path(ruta_bd))
        self._conexion = sqlite3.connect(str(ruta_bd))
        # Modo manual: las transacciones se controlan con transaccion().
        self._conexion.isolation_level = None
        self._conexion.execute("PRAGMA foreign_keys = ON")
        self.inicializar_bd()

    def _apartar_bd_incompatible(self, ruta):
        """Si existe una BD de una versión anterior con otro esquema, la
        renombra (sin borrarla) para que se cree una nueva y correcta."""
        if not ruta.exists():
            return
        conexion = sqlite3.connect(str(ruta))
        try:
            incompatible = False
            for tabla, columnas in self._ESQUEMA.items():
                actuales = {
                    f[1] for f in conexion.execute(f"PRAGMA table_info({tabla})")
                }
                if actuales and not columnas <= actuales:
                    incompatible = True
        finally:
            conexion.close()
        if incompatible:
            marca = datetime.now().strftime("%Y%m%d_%H%M%S")
            respaldo = ruta.with_name(f"{ruta.stem}_anterior_{marca}{ruta.suffix}")
            ruta.rename(respaldo)
            self.ruta_respaldo = respaldo

    # ---------------------------------------------------------------
    # Inicialización del esquema
    # ---------------------------------------------------------------
    def inicializar_bd(self):
        """Crea las tablas si no existen (cuentas 1 --- N movimientos)."""
        self._conexion.executescript(
            """
            CREATE TABLE IF NOT EXISTS cuentas (
                numero  TEXT PRIMARY KEY,
                titular TEXT NOT NULL CHECK (length(trim(titular)) > 0),
                saldo   INTEGER NOT NULL DEFAULT 0 CHECK (saldo >= 0)
            );

            CREATE TABLE IF NOT EXISTS movimientos (
                id               INTEGER PRIMARY KEY AUTOINCREMENT,
                numero_cuenta    TEXT NOT NULL
                                 REFERENCES cuentas(numero),
                tipo             TEXT NOT NULL
                                 CHECK (tipo IN ('DEPOSITO', 'RETIRO')),
                importe          INTEGER NOT NULL CHECK (importe > 0),
                saldo_resultante INTEGER NOT NULL CHECK (saldo_resultante >= 0),
                fecha            TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_movimientos_cuenta
                ON movimientos(numero_cuenta, id);
            """
        )

    # ---------------------------------------------------------------
    # Transacciones
    # ---------------------------------------------------------------
    @contextmanager
    def transaccion(self):
        """Agrupa varias escrituras: todas se confirman o todas se revierten."""
        self._conexion.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self._conexion.execute("ROLLBACK")
            raise
        else:
            self._conexion.execute("COMMIT")

    # ---------------------------------------------------------------
    # Conversión pesos <-> centavos
    # ---------------------------------------------------------------
    @staticmethod
    def _a_centavos(importe):
        return int((importe * 100).to_integral_value())

    @staticmethod
    def _a_pesos(centavos):
        return Decimal(centavos) / Decimal(100)

    # ---------------------------------------------------------------
    # Cuentas
    # ---------------------------------------------------------------
    def siguiente_numero_cuenta(self):
        """Devuelve el siguiente número de cuenta libre (0001, 0002, ...).

        Debe llamarse dentro de transaccion() para que sea único.
        """
        fila = self._conexion.execute(
            "SELECT COALESCE(MAX(CAST(numero AS INTEGER)), 0) + 1 FROM cuentas"
        ).fetchone()
        return f"{fila[0]:04d}"

    def insertar_cuenta(self, numero, titular):
        self._conexion.execute(
            "INSERT INTO cuentas (numero, titular, saldo) VALUES (?, ?, 0)",
            (numero, titular),
        )

    def obtener_cuenta(self, numero):
        """Devuelve la Cuenta o None si no existe."""
        fila = self._conexion.execute(
            "SELECT numero, titular, saldo FROM cuentas WHERE numero = ?",
            (numero,),
        ).fetchone()
        if fila is None:
            return None
        return Cuenta(fila[0], fila[1], self._a_pesos(fila[2]))

    def actualizar_saldo(self, numero, nuevo_saldo):
        self._conexion.execute(
            "UPDATE cuentas SET saldo = ? WHERE numero = ?",
            (self._a_centavos(nuevo_saldo), numero),
        )

    # ---------------------------------------------------------------
    # Movimientos
    # ---------------------------------------------------------------
    def insertar_movimiento(self, movimiento):
        self._conexion.execute(
            """
            INSERT INTO movimientos
                (numero_cuenta, tipo, importe, saldo_resultante, fecha)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                movimiento.numero_cuenta,
                movimiento.tipo,
                self._a_centavos(movimiento.importe),
                self._a_centavos(movimiento.saldo_resultante),
                movimiento.fecha.strftime("%Y-%m-%d %H:%M:%S"),
            ),
        )

    def listar_movimientos(self, numero):
        """Movimientos de una cuenta, del más antiguo al más reciente."""
        filas = self._conexion.execute(
            """
            SELECT numero_cuenta, tipo, importe, saldo_resultante, fecha
            FROM movimientos
            WHERE numero_cuenta = ?
            ORDER BY id
            """,
            (numero,),
        ).fetchall()
        return [
            Movimiento(
                f[0],
                f[1],
                self._a_pesos(f[2]),
                self._a_pesos(f[3]),
                datetime.strptime(f[4], "%Y-%m-%d %H:%M:%S"),
            )
            for f in filas
        ]

    def cerrar(self):
        self._conexion.close()


# =====================================================================
# CAPA DE REGLAS BANCARIAS
# =====================================================================
class ServicioBancario:
    """Reglas del negocio. No conoce Tkinter ni escribe SQL."""

    _PATRON_IMPORTE = re.compile(r"^\d+(\.\d{1,2})?$")
    IMPORTE_MAXIMO = Decimal("999999999.99")

    def __init__(self, repositorio):
        self._repo = repositorio

    # ---------------------------------------------------------------
    # Validaciones
    # ---------------------------------------------------------------
    @staticmethod
    def validar_titular(titular):
        """Exige un nombre no vacío que contenga al menos dos letras."""
        limpio = " ".join(titular.split())
        if sum(c.isalpha() for c in limpio) < 2:
            raise TitularInvalidoError(
                "Escriba el nombre del titular (debe contener letras)."
            )
        return limpio

    @classmethod
    def validar_importe(cls, texto):
        """Convierte el texto a Decimal; acepta solo positivos con 2 decimales."""
        limpio = texto.strip().replace("$", "").replace(",", "").replace(" ", "")
        if not cls._PATRON_IMPORTE.match(limpio):
            raise ImporteInvalidoError(
                "Importe inválido: use un número positivo con hasta dos decimales."
            )
        importe = Decimal(limpio)
        if importe <= 0:
            raise ImporteInvalidoError("El importe debe ser mayor que $0.00.")
        if importe > cls.IMPORTE_MAXIMO:
            raise ImporteInvalidoError("El importe excede el máximo permitido.")
        return importe

    @staticmethod
    def _normalizar_numero(numero):
        numero = numero.strip()
        if not numero.isdigit():
            raise CuentaInexistenteError(
                "Escriba un número de cuenta válido (solo dígitos)."
            )
        return f"{int(numero):04d}"

    # ---------------------------------------------------------------
    # Operaciones bancarias
    # ---------------------------------------------------------------
    def abrir_cuenta(self, titular):
        """Abre una cuenta con saldo $0.00 y número único."""
        titular = self.validar_titular(titular)
        with self._repo.transaccion():
            numero = self._repo.siguiente_numero_cuenta()
            self._repo.insertar_cuenta(numero, titular)
        return Cuenta(numero, titular, Decimal("0.00"))

    def consultar_cuenta(self, numero):
        """Busca una cuenta por su número."""
        numero = self._normalizar_numero(numero)
        cuenta = self._repo.obtener_cuenta(numero)
        if cuenta is None:
            raise CuentaInexistenteError(f"La cuenta {numero} no existe.")
        return cuenta

    def depositar(self, numero, texto_importe):
        """Suma el importe al saldo y registra el movimiento (1 transacción)."""
        return self._operar(numero, texto_importe, DEPOSITO)

    def retirar(self, numero, texto_importe):
        """Resta el importe del saldo si hay fondos y registra el movimiento."""
        return self._operar(numero, texto_importe, RETIRO)

    def historial(self, numero):
        """Movimientos de la cuenta, del más antiguo al más reciente."""
        cuenta = self.consultar_cuenta(numero)
        return self._repo.listar_movimientos(cuenta.numero)

    def cerrar(self):
        """Libera la conexión a la base de datos."""
        self._repo.cerrar()

    # ---------------------------------------------------------------
    # Núcleo común de depósito / retiro
    # ---------------------------------------------------------------
    def _operar(self, numero, texto_importe, tipo):
        # Todas las validaciones ocurren ANTES de abrir la transacción;
        # las que dependen del saldo ocurren dentro y provocan ROLLBACK.
        importe = self.validar_importe(texto_importe)
        numero = self._normalizar_numero(numero)

        with self._repo.transaccion():
            cuenta = self._repo.obtener_cuenta(numero)
            if cuenta is None:
                raise CuentaInexistenteError(f"La cuenta {numero} no existe.")

            if tipo == DEPOSITO:
                nuevo_saldo = cuenta.saldo + importe
            else:
                if importe > cuenta.saldo:
                    raise SaldoInsuficienteError(
                        f"Saldo insuficiente. Disponible: ${cuenta.saldo:,.2f}."
                    )
                nuevo_saldo = cuenta.saldo - importe

            # Saldo y movimiento se guardan juntos: o ambos o ninguno.
            self._repo.actualizar_saldo(numero, nuevo_saldo)
            self._repo.insertar_movimiento(
                Movimiento(numero, tipo, importe, nuevo_saldo, datetime.now())
            )
        return Cuenta(numero, cuenta.titular, nuevo_saldo)


# =====================================================================
# INTERFAZ GRÁFICA
# =====================================================================
class BancoApp:
    """Ventana principal. Solo presenta datos y delega en ServicioBancario."""

    # Paleta tomada del diseño sugerido
    FONDO = "#f5f7fb"
    TARJETA = "#ffffff"
    BORDE = "#b9c4d6"
    TEXTO = "#1a2a44"
    AZUL = "#22529a"
    AZUL_CLARO = "#e2e8f3"
    BOTON_SEC = "#f5f7fb"
    VERDE = "#1f6b45"
    ROJO = "#b3261e"

    FUENTE = "Segoe UI"

    def __init__(self, ventana, servicio):
        self.ventana = ventana
        self.servicio = servicio
        self.numero_actual = None

        ventana.title("Sistema bancario")
        ventana.geometry("1000x700")
        ventana.minsize(900, 640)
        ventana.config(bg=self.FONDO)
        ventana.protocol("WM_DELETE_WINDOW", self.salir)

        self._configurar_estilos()
        self._construir_interfaz()
        self._mostrar_cuenta(None)

    # ---------------------------------------------------------------
    # Construcción de la interfaz
    # ---------------------------------------------------------------
    def _configurar_estilos(self):
        estilo = ttk.Style(self.ventana)
        estilo.theme_use("clam")
        estilo.configure(
            "Treeview",
            background=self.TARJETA,
            fieldbackground=self.TARJETA,
            foreground=self.TEXTO,
            rowheight=30,
            borderwidth=0,
            font=(self.FUENTE, 10),
        )
        estilo.configure(
            "Treeview.Heading",
            background=self.AZUL_CLARO,
            foreground=self.TEXTO,
            relief="flat",
            font=(self.FUENTE, 10, "bold"),
            padding=(8, 6),
        )
        estilo.map("Treeview.Heading", background=[("active", self.AZUL_CLARO)])
        estilo.map("Treeview", background=[("selected", "#cfdcf1")],
                   foreground=[("selected", self.TEXTO)])

    def _tarjeta(self, padre):
        return tk.Frame(
            padre,
            bg=self.TARJETA,
            highlightbackground=self.BORDE,
            highlightthickness=1,
            padx=18,
            pady=14,
        )

    def _etiqueta(self, padre, texto, tam=10, negrita=False, color=None):
        return tk.Label(
            padre,
            text=texto,
            bg=self.TARJETA,
            fg=color or self.TEXTO,
            font=(self.FUENTE, tam, "bold" if negrita else "normal"),
            anchor="w",
        )

    def _entrada(self, padre, ancho=None):
        return tk.Entry(
            padre,
            width=ancho,
            font=(self.FUENTE, 11),
            bg=self.TARJETA,
            fg=self.TEXTO,
            relief="flat",
            highlightbackground=self.BORDE,
            highlightcolor=self.AZUL,
            highlightthickness=1,
            insertbackground=self.TEXTO,
        )

    def _boton(self, padre, texto, comando, principal=True):
        return tk.Button(
            padre,
            text=texto,
            command=comando,
            font=(self.FUENTE, 10, "bold"),
            bg=self.AZUL if principal else self.BOTON_SEC,
            fg="white" if principal else self.TEXTO,
            activebackground="#1a3f78" if principal else self.AZUL_CLARO,
            activeforeground="white" if principal else self.TEXTO,
            relief="flat",
            highlightbackground=self.BORDE,
            highlightthickness=0 if principal else 1,
            padx=14,
            pady=6,
            cursor="hand2",
        )

    def _construir_interfaz(self):
        contenedor = tk.Frame(self.ventana, bg=self.FONDO)
        contenedor.pack(fill="both", expand=True, padx=26, pady=(18, 10))
        contenedor.columnconfigure(0, weight=1, uniform="col")
        contenedor.columnconfigure(1, weight=1, uniform="col")
        contenedor.rowconfigure(3, weight=1)

        tk.Label(
            contenedor,
            text="Operaciones bancarias",
            bg=self.FONDO,
            fg=self.TEXTO,
            font=(self.FUENTE, 22, "bold"),
            anchor="w",
        ).grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 12))

        # ---- Abrir cuenta ----
        abrir = self._tarjeta(contenedor)
        abrir.grid(row=1, column=0, sticky="nsew", padx=(0, 8), pady=(0, 12))
        self._etiqueta(abrir, "Abrir cuenta", 14, True).pack(anchor="w")
        self._etiqueta(abrir, "Nombre del titular").pack(anchor="w", pady=(10, 4))
        self.txt_titular = self._entrada(abrir)
        self.txt_titular.pack(fill="x", ipady=5)
        self.txt_titular.bind("<Return>", lambda e: self.abrir_cuenta())
        self._boton(abrir, "Crear cuenta", self.abrir_cuenta).pack(
            anchor="w", pady=(10, 0)
        )

        # ---- Consultar cuenta ----
        consultar = self._tarjeta(contenedor)
        consultar.grid(row=1, column=1, sticky="nsew", padx=(8, 0), pady=(0, 12))
        self._etiqueta(consultar, "Consultar cuenta", 14, True).pack(anchor="w")
        self._etiqueta(consultar, "Número de cuenta").pack(anchor="w", pady=(10, 4))
        fila = tk.Frame(consultar, bg=self.TARJETA)
        fila.pack(fill="x")
        self.txt_numero = self._entrada(fila)
        self.txt_numero.pack(side="left", fill="x", expand=True, ipady=5)
        self.txt_numero.bind("<Return>", lambda e: self.buscar_cuenta())
        self._boton(fila, "Buscar", self.buscar_cuenta, principal=False).pack(
            side="left", padx=(10, 0)
        )
        self.lbl_titular = self._etiqueta(consultar, "", 13, True)
        self.lbl_titular.pack(anchor="w", pady=(12, 0))

        # ---- Saldo e importe ----
        operaciones = self._tarjeta(contenedor)
        operaciones.grid(row=2, column=0, columnspan=2, sticky="new", pady=(0, 12))
        operaciones.columnconfigure(1, weight=1)

        bloque_saldo = tk.Frame(operaciones, bg=self.TARJETA)
        bloque_saldo.grid(row=0, column=0, sticky="w", padx=(0, 60))
        self._etiqueta(bloque_saldo, "Saldo disponible").pack(anchor="w")
        self.lbl_saldo = self._etiqueta(bloque_saldo, "$0.00", 22, True)
        self.lbl_saldo.pack(anchor="w", pady=(4, 0))

        bloque_importe = tk.Frame(operaciones, bg=self.TARJETA)
        bloque_importe.grid(row=0, column=1, sticky="w")
        self._etiqueta(bloque_importe, "Importe (MXN)").pack(anchor="w")
        fila_op = tk.Frame(bloque_importe, bg=self.TARJETA)
        fila_op.pack(anchor="w", pady=(4, 0))
        self.txt_importe = self._entrada(fila_op, ancho=24)
        self.txt_importe.pack(side="left", ipady=5)
        self._boton(fila_op, "Depositar", self.depositar).pack(
            side="left", padx=(18, 8)
        )
        self._boton(fila_op, "Retirar", self.retirar, principal=False).pack(
            side="left"
        )

        # ---- Historial ----
        historial = self._tarjeta(contenedor)
        historial.grid(row=3, column=0, columnspan=2, sticky="nsew")
        self._etiqueta(historial, "Historial de movimientos", 14, True).pack(
            anchor="w", pady=(0, 8)
        )

        marco_tabla = tk.Frame(historial, bg=self.TARJETA)
        marco_tabla.pack(fill="both", expand=True)
        self.tabla = ttk.Treeview(
            marco_tabla,
            columns=("fecha", "operacion", "importe", "saldo"),
            show="headings",
            selectmode="browse",
        )
        for col, texto, ancho in (
            ("fecha", "Fecha y hora", 200),
            ("operacion", "Operación", 200),
            ("importe", "Importe (MXN)", 190),
            ("saldo", "Saldo (MXN)", 190),
        ):
            self.tabla.heading(col, text=texto, anchor="w")
            self.tabla.column(col, width=ancho, anchor="w")
        barra = ttk.Scrollbar(marco_tabla, orient="vertical",
                              command=self.tabla.yview)
        self.tabla.configure(yscrollcommand=barra.set)
        self.tabla.pack(side="left", fill="both", expand=True)
        barra.pack(side="right", fill="y")

        # ---- Mensaje de estado ----
        self.lbl_estado = tk.Label(
            self.ventana,
            text="",
            bg=self.FONDO,
            fg=self.VERDE,
            font=(self.FUENTE, 10),
            anchor="w",
        )
        self.lbl_estado.pack(fill="x", padx=30, pady=(0, 12))

    # ---------------------------------------------------------------
    # Mensajes y actualización de pantalla
    # ---------------------------------------------------------------
    def _mensaje(self, texto, error=False):
        self.lbl_estado.config(
            text=texto, fg=self.ROJO if error else self.VERDE
        )

    @staticmethod
    def _dinero(valor):
        return f"${valor:,.2f}"

    def _mostrar_cuenta(self, cuenta):
        """Refresca titular, saldo e historial con la cuenta indicada."""
        for fila in self.tabla.get_children():
            self.tabla.delete(fila)

        if cuenta is None:
            self.numero_actual = None
            self.lbl_titular.config(text="Titular: —")
            self.lbl_saldo.config(text=self._dinero(Decimal("0")))
            return

        self.numero_actual = cuenta.numero
        self.lbl_titular.config(text=f"Titular: {cuenta.titular}")
        self.lbl_saldo.config(text=self._dinero(cuenta.saldo))
        for mov in self.servicio.historial(cuenta.numero):
            self.tabla.insert(
                "",
                tk.END,
                values=(
                    mov.fecha.strftime("%d/%m/%Y %H:%M"),
                    "Depósito" if mov.tipo == DEPOSITO else "Retiro",
                    self._dinero(mov.importe),
                    self._dinero(mov.saldo_resultante),
                ),
            )
        hijos = self.tabla.get_children()
        if hijos:
            self.tabla.see(hijos[-1])

    def _fijar_numero(self, numero):
        self.txt_numero.delete(0, tk.END)
        self.txt_numero.insert(0, numero)

    # ---------------------------------------------------------------
    # Acciones de los botones
    # ---------------------------------------------------------------
    def abrir_cuenta(self):
        try:
            cuenta = self.servicio.abrir_cuenta(self.txt_titular.get())
        except BancoError as error:
            self._mensaje(str(error), error=True)
            return
        except Exception as error:  # error inesperado (p. ej. base de datos)
            self._mensaje(f"Error inesperado: {error!r}", error=True)
            messagebox.showerror("Error inesperado", str(error))
            return
        self.txt_titular.delete(0, tk.END)
        self._fijar_numero(cuenta.numero)
        self._mostrar_cuenta(cuenta)
        self._mensaje(
            f"Cuenta {cuenta.numero} creada para {cuenta.titular} "
            "con saldo $0.00."
        )
        messagebox.showinfo(
            "Cuenta creada",
            f"Cuenta creada correctamente.\n\n"
            f"Titular: {cuenta.titular}\n"
            f"Número de cuenta: {cuenta.numero}\n"
            f"Saldo inicial: $0.00\n\n"
            "Anote su número de cuenta para consultarla después.",
        )

    def buscar_cuenta(self):
        try:
            cuenta = self.servicio.consultar_cuenta(self.txt_numero.get())
        except BancoError as error:
            self._mostrar_cuenta(None)
            self._mensaje(str(error), error=True)
            return
        self._fijar_numero(cuenta.numero)
        self._mostrar_cuenta(cuenta)
        self._mensaje(f"Cuenta {cuenta.numero} encontrada.")

    def depositar(self):
        self._ejecutar_operacion(self.servicio.depositar, "depósito")

    def retirar(self):
        self._ejecutar_operacion(self.servicio.retirar, "retiro")

    def _ejecutar_operacion(self, operacion, nombre):
        """Ejecuta un depósito o retiro sobre la cuenta del campo de número."""
        try:
            cuenta = operacion(self.txt_numero.get(), self.txt_importe.get())
        except CuentaInexistenteError as error:
            self._mostrar_cuenta(None)
            self._mensaje(str(error), error=True)
            return
        except SaldoInsuficienteError as error:
            # Operación rechazada: saldo e historial quedan intactos.
            self._mensaje(f"Operación rechazada. {error}", error=True)
            messagebox.showwarning(
                "Saldo insuficiente",
                f"No es posible realizar el {nombre}.\n\n{error}\n"
                "El importe solicitado es mayor al saldo disponible.",
            )
            return
        except ImporteInvalidoError as error:
            self._mensaje(f"Operación rechazada. {error}", error=True)
            messagebox.showwarning(
                "Importe inválido",
                f"No es posible realizar el {nombre}.\n\n{error}\n"
                "Ejemplos válidos: 100, 250.50, 1,000.00",
            )
            return
        except BancoError as error:
            self._mensaje(f"Operación rechazada. {error}", error=True)
            return
        except Exception as error:  # error inesperado (p. ej. base de datos)
            self._mensaje(f"Error inesperado: {error!r}", error=True)
            return
        self.txt_importe.delete(0, tk.END)
        self._fijar_numero(cuenta.numero)
        self._mostrar_cuenta(cuenta)
        self._mensaje(f"Última operación: {nombre} registrado correctamente.")

    def salir(self):
        self.servicio.cerrar()
        self.ventana.destroy()


# =====================================================================
# PROGRAMA PRINCIPAL
# =====================================================================
def main():
    repositorio = RepositorioBancario()
    servicio = ServicioBancario(repositorio)
    ventana = tk.Tk()
    BancoApp(ventana, servicio)
    if repositorio.ruta_respaldo is not None:
        messagebox.showinfo(
            "Base de datos actualizada",
            "Se encontró una base de datos de una versión anterior y se "
            f"guardó como:\n{repositorio.ruta_respaldo.name}\n\n"
            "Se creó una base nueva y vacía.",
        )
    ventana.mainloop()


if __name__ == "__main__":
    main()
