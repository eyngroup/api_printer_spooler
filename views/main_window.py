#!/usr/bin/env python
"""
Copyright © 2024, Iron Graterol
Licensed under the GNU Affero General Public License, version 3 or later.

Ventana principal de escritorio (ttkbootstrap): consola de logs, configuración
del servidor, impresoras (fiscal, ticket, matriz) y envío de comandos/reportes.
"""

import json
import logging
import os
import queue
import sys
import threading
import webbrowser
from typing import Any

from tkinter import filedialog

import ttkbootstrap as tb
from jsonschema import ValidationError, validate
from ttkbootstrap import constants as tbc
from ttkbootstrap.dialogs import Messagebox

from handy.atomic_write import write_json_atomic
from handy.log_handler import clean_log_line, current_log_path
from handy.serial_scan import get_serial_scanner
from handy.tools import get_base_path, normalize_text
from handy.update_apply import launch_apply
from handy.updater import UpdateError, UpdateInfo, check_latest, download_and_stage, is_supported
from handy.version import __version__
from server.handlers import monitor_push
from server.handlers.document_handler import fiscal_operation_in_progress
from server.handlers.job_store import backup_db, force_fail_job, list_open_jobs, restore_db
from server.config_loader import (
    CONFIG_SCHEMA,
    VALID_BARCODE_TYPES,
    VALID_FISCAL_PRINTERS,
    VALID_MATRIX_PAPER_TYPES,
    VALID_SERVER_MODES,
    ConfigManager,
    PAYMENT_CODES,
    _load_default_payment_labels,
    get_monitor_push_config,
    get_payment_labels,
    get_security_code,
)

logger = logging.getLogger(__name__)

FISCAL_TEMPLATE_SCHEMA = {
    "type": "object",
    "properties": {
        "fiscal": {
            "type": "object",
            "properties": {
                "model": {"type": "string"},
                "serial": {"type": "string"},
                "name_note": {"type": "string"},
            },
        },
        "format": {
            "type": "object",
            "properties": {
                "include_partner_address": {"type": "boolean"},
                "partner_address_lines": {"type": "integer", "minimum": 1, "maximum": 3},
                "include_partner_phone": {"type": "boolean"},
                "include_partner_email": {"type": "boolean"},
                "include_document_number": {"type": "boolean"},
                "include_document_reference": {"type": "boolean"},
                "include_document_date": {"type": "boolean"},
                "include_document_name": {"type": "boolean"},
                "include_document_cashier": {"type": "boolean"},
                "include_item_reference": {"type": "boolean"},
                "include_item_comment": {"type": "boolean"},
                "include_item_discount": {"type": "boolean"},
                "include_payment_subtotal": {"type": "boolean"},
                "include_delivery_comments": {"type": "boolean"},
                "include_delivery_barcode": {"type": "boolean"},
                "include_operator_mail": {"type": "boolean"},
                "include_exchange_rate": {"type": "boolean"},
            },
        },
    },
    "required": ["fiscal", "format"],
}

FORMAT_FLAGS = [
    ("include_partner_address", "Incluir dirección del cliente"),
    ("include_partner_phone", "Incluir teléfono del cliente"),
    ("include_partner_email", "Incluir email del cliente"),
    ("include_document_number", "Incluir número de documento"),
    ("include_document_reference", "Incluir referencia de documento"),
    ("include_document_date", "Incluir fecha de documento"),
    ("include_document_name", "Incluir nombre de documento"),
    ("include_document_cashier", "Incluir cajero"),
    ("include_item_reference", "Incluir referencia de ítem"),
    ("include_item_comment", "Incluir comentario de ítem"),
    ("include_item_discount", "Incluir línea de descuento/recargo del ítem (PNP)"),
    ("include_payment_subtotal", "Incluir subtotal de pago"),
    ("include_delivery_comments", "Incluir comentarios de entrega"),
    ("include_delivery_barcode", "Incluir código de barra de entrega"),
    ("include_operator_mail", "Incluir correo del operador"),
    ("include_exchange_rate", "Incluir tasa de cambio"),
]

TICKET_FORMAT_FLAGS = [
    ("show_customer_address", "Mostrar dirección del cliente"),
    ("show_customer_phone", "Mostrar teléfono del cliente"),
    ("show_customer_email", "Mostrar email del cliente"),
    ("show_document_number", "Mostrar número de documento"),
    ("show_document_reference", "Mostrar referencia del documento"),
    ("show_document_date", "Mostrar fecha del documento"),
    ("show_document_name", "Mostrar nombre del documento"),
    ("show_document_cashier", "Mostrar cajero"),
    ("show_items_header", "Mostrar encabezado de ítems"),
    ("combine_item_ref", "Combinar referencia de ítem"),
    ("show_subtotal", "Mostrar subtotal"),
    ("show_delivery_comments", "Mostrar comentarios de entrega"),
]

MATRIX_FORMAT_FLAGS = [
    ("show_items_comment", "Mostrar comentarios de ítems"),
    ("show_payments", "Mostrar detalle de pagos"),
    ("show_delivery_comment", "Mostrar comentarios de entrega"),
]


def _fiscal_template_path() -> str:
    return os.path.join(get_base_path(), "templates", "template_fiscal_printer.json")


def _ticket_template_path() -> str:
    return os.path.join(get_base_path(), "templates", "template_ticket_simple.json")


def _matrix_template_path() -> str:
    return os.path.join(get_base_path(), "templates", "template_matriz_carta.json")


def _load_json_file(path: str) -> dict[str, Any]:
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        logger.warning("No se pudo cargar %s: %s", path, str(e))
        return {}


def _save_json_file(path: str, data: dict[str, Any]) -> None:
    # Escritura atómica: un corte de energía a mitad de la escritura no debe truncar el template
    write_json_atomic(path, data, indent=2)


# Hosts con los que Flask escucha en todas las interfaces: desde la propia PC se llega por 127.0.0.1
_ANY_INTERFACE_HOSTS = {"", "0.0.0.0"}
# Duración máxima (s) de un reporte X/Z pedido desde la ventana: igual al timeout de documentos de Odoo, porque un Z
# incluye la lectura previa de la máquina, el Z, la espera de 3 s y el ajuste de reloj
REPORT_TIMEOUT_SECONDS = 90


WINDOW_SIZE = (980, 720)  # Tamaño inicial de la ventana
TASKBAR_MARGIN = 90  # Alto reservado para la barra de tareas y el borde de la ventana (px)


# Colores de la consola por tema: fondo, texto normal y texto por nivel (los de bootstrap no se aplican al Text de Tk)
CONSOLE_COLORS = {
    "dark": {
        "bg": "#222222", "fg": "#f8f9fa", "DEBUG": "#6c757d", "INFO": "#20c997", "WARNING": "#ffc107",
        "ERROR": "#dc3545", "CRITICAL": "#ff6b81",
    },
    "light": {
        "bg": "#ffffff", "fg": "#212529", "DEBUG": "#6c757d", "INFO": "#198754", "WARNING": "#b8860b",
        "ERROR": "#dc3545", "CRITICAL": "#b02a37",
    },
}
LOG_LEVELS = ("CRITICAL", "ERROR", "WARNING", "INFO", "DEBUG")  # de mayor a menor severidad


def log_line_level(line: str) -> str:
    """
    Nivel de una línea de log ya limpia ("| INFO |" o " INFO "), o "DEFAULT" si no trae nivel (continuaciones).
    Args:
        line: Línea limpia (ver clean_log_line)
    Returns:
        str: CRITICAL, ERROR, WARNING, INFO, DEBUG o DEFAULT
    """
    for level in LOG_LEVELS:
        if f"| {level} |" in line or f" {level} " in line:
            return level
    return "DEFAULT"


OPEN_JOB_COLUMNS = ("Documento", "Tipo", "Estado", "Contador previo", "Actualizado", "Error")  # columnas de la tabla
MANUAL_FAIL_REASON = "Marcado como fallido manualmente desde la ventana"  # motivo guardado al marcar un trabajo


def format_open_job_row(job: dict[str, Any]) -> tuple[str, str, str, str, str, str]:
    """
    Convierte un trabajo abierto del job store en la fila de texto de la tabla (valores None quedan vacíos).
    Args:
        job: Diccionario devuelto por job_store.list_open_jobs
    Returns:
        tuple: Documento, Tipo, Estado, Contador previo, Actualizado y Error
    """
    keys = ("document_id", "operation_type", "status", "counter_before", "updated_at", "error_message")
    return tuple("" if job.get(key) is None else str(job[key]) for key in keys)  # type: ignore[return-value]


def open_job_key(row_values: tuple[Any, ...] | list[Any]) -> tuple[str, str]:
    """
    Extrae la clave de idempotencia (document_id, operation_type) de una fila de la tabla.
    Args:
        row_values: Valores de la fila (Documento, Tipo, ...)
    Returns:
        tuple[str, str]: document_id y operation_type
    """
    return str(row_values[0]), str(row_values[1])


def window_geometry(screen_width: int, screen_height: int, width: int, height: int) -> str:
    """
    Geometría Tk ("AnchoxAlto+X+Y") para centrar la ventana sin que sobrepase el área útil de la pantalla.
    Args:
        screen_width: Ancho de la pantalla en px
        screen_height: Alto de la pantalla en px
        width: Ancho deseado de la ventana
        height: Alto deseado de la ventana
    Returns:
        str: Geometría con el alto limitado a la pantalla menos TASKBAR_MARGIN y la ventana centrada
    """
    usable_height = max(screen_height - TASKBAR_MARGIN, 300)
    width = max(min(width, screen_width - 20), 300)
    height = min(height, usable_height)
    x = max((screen_width - width) // 2, 0)
    y = max((usable_height - height) // 2, 0)
    return f"{width}x{height}+{x}+{y}"


def local_api_url(config: dict[str, Any], path: str) -> str:
    """
    URL de la API local para las acciones de la ventana (reportes X/Z, comandos, reloj).
    Usa la misma dirección donde escucha Flask (`server.server_host`): si es una IP de la red (p. ej. para que Odoo
    llegue desde otras PCs) el servidor NO escucha en 127.0.0.1 y llamar ahí da "conexión denegada" (WinError 10061).
    Solo cuando escucha en todas las interfaces (0.0.0.0 o vacío) se usa 127.0.0.1. Con "::" (cualquier dirección
    IPv6) se usa [::1]: en Windows ese socket no acepta conexiones por el loopback IPv4.
    Args:
        config: Configuración completa
        path: Ruta de la API (p. ej. "/api/report_x")
    Returns:
        str: URL completa
    """
    server = (config or {}).get("server", {}) or {}
    host = str(server.get("server_host", "") or "").strip()
    port = server.get("server_port", 5051)
    if host == "::":
        host = "[::1]"
    elif host in _ANY_INTERFACE_HOSTS:
        host = "127.0.0.1"
    elif ":" in host and not host.startswith("["):
        host = f"[{host}]"  # IPv6 literal
    return f"http://{host}:{port}{path}"


# Tiempos máximos (s) de espera de las acciones de la ventana contra la API local
# Largo máximo (caracteres) del nombre de un medio de pago en el comando PE de la máquina HKA
PAYMENT_LABEL_MAX_CHARS = 14


def payment_labels_too_long(labels: dict[str, str]) -> list[str]:
    """
    Códigos de medios de pago cuyo nombre normalizado supera PAYMENT_LABEL_MAX_CHARS.
    Args:
        labels: {código: nombre}
    Returns:
        list[str]: Códigos con nombre demasiado largo, en el orden de PAYMENT_CODES
    """
    return [
        code
        for code in PAYMENT_CODES
        if len(normalize_text(labels.get(code, "") or "")) > PAYMENT_LABEL_MAX_CHARS
    ]


def build_payment_commands(labels: dict[str, str]) -> list[str]:
    """
    Arma los comandos ``PE<código><nombre>`` (código de 2 dígitos, nombre de máximo 14 caracteres) para programar
    los nombres de los medios de pago en la máquina. Omite los códigos sin nombre.
    Args:
        labels: {código: nombre} con los valores de la grilla
    Returns:
        list[str]: Comandos PE en el orden de PAYMENT_CODES
    Raises:
        ValueError: Si algún nombre normalizado supera PAYMENT_LABEL_MAX_CHARS (lista los códigos)
    """
    too_long = payment_labels_too_long(labels)
    if too_long:
        raise ValueError(
            f"Los nombres de los medios de pago admiten máximo {PAYMENT_LABEL_MAX_CHARS} caracteres. "
            f"Revise los códigos: {', '.join(too_long)}."
        )
    commands = []
    for code in PAYMENT_CODES:
        name = normalize_text(labels.get(code, "") or "")
        if name:
            commands.append(f"PE{code}{name}")
    return commands


COMMANDS_TIMEOUT_SECONDS = 15
CLOCK_TIMEOUT_SECONDS = 30


def request_report(config: dict[str, Any], report_type: str) -> dict[str, Any]:
    """
    Pide a la API local imprimir un reporte fiscal X o Z.
    Args:
        config: Configuración completa
        report_type: "X" o "Z"
    Returns:
        dict: JSON de respuesta de la API (lanza la excepción de requests ante un fallo de red o de parseo)
    """
    import requests

    endpoint = "report_x" if report_type == "X" else "report_z"
    # Misma dirección donde escucha el servidor (no siempre 127.0.0.1)
    resp = requests.post(local_api_url(config, f"/api/{endpoint}"), timeout=REPORT_TIMEOUT_SECONDS)
    return resp.json()


def request_commands(config: dict[str, Any], commands: list[str]) -> dict[str, Any]:
    """
    Envía una lista de comandos fiscales directos a la API local.
    Args:
        config: Configuración completa
        commands: Comandos a enviar
    Returns:
        dict: JSON de respuesta de la API (lanza la excepción de requests ante un fallo de red o de parseo)
    """
    import requests

    resp = requests.post(
        local_api_url(config, "/api/fiscal/command"), json={"commands": commands}, timeout=COMMANDS_TIMEOUT_SECONDS
    )
    return resp.json()


def request_clock_sync(config: dict[str, Any]) -> dict[str, Any]:
    """
    Pide a la API local el ajuste forzado del reloj de la impresora.
    Args:
        config: Configuración completa
    Returns:
        dict: JSON de respuesta de la API (lanza la excepción de requests ante un fallo de red o de parseo)
    """
    import requests

    resp = requests.post(
        local_api_url(config, "/api/fiscal/clock"), json={"force": True}, timeout=CLOCK_TIMEOUT_SECONDS
    )
    return resp.json()


class MainWindow:
    """Ventana principal de la aplicación de escritorio (Consola, Servidor, Impresoras, Comandos)."""

    def __init__(self, flask_app=None):
        self.flask_app = flask_app
        self._current_log_path = None
        self._ui_queue: queue.Queue[str | tuple[str, str]] = queue.Queue()
        self._relock_callbacks: list[Any] = []
        self._placed = False  # La ventana se centra la primera vez que se muestra

        self.root = tb.Window(
            title="API Printer Spooler",
            themename="darkly",
            size=WINDOW_SIZE,
            on_close=self._on_close,
        )
        self._set_window_icon()

        # Barra superior con título y alternador de tema
        top_bar = tb.Frame(self.root)
        top_bar.pack(fill=tbc.X, padx=10, pady=(8, 2))

        tb.Label(top_bar, text="API Printer Spooler", font=("Segoe UI", 12, "bold")).pack(side=tbc.LEFT)

        self._is_dark_theme = True
        self.theme_btn = tb.Button(
            top_bar,
            text="☀️ Tema Claro",
            command=self._toggle_theme,
            bootstyle="secondary-outline",
            padding=(8, 3),
        )
        self.theme_btn.pack(side=tbc.RIGHT)

        self.notebook = tb.Notebook(self.root)
        notebook = self.notebook
        notebook.pack(fill=tbc.BOTH, expand=tbc.YES, padx=10, pady=5)

        # 1. Consola / Logs
        self.console_tab = tb.Frame(notebook)
        notebook.add(self.console_tab, text="Consola / Logs")

        # 2. Configuración del Servidor
        server_container = tb.Frame(notebook)
        notebook.add(server_container, text="Configuración del Servidor")
        self.server_scroll = tb.ScrolledFrame(server_container, autohide=True)

        # 3. Impresora Fiscal
        fiscal_container = tb.Frame(notebook)
        notebook.add(fiscal_container, text="Impresora Fiscal")
        self.fiscal_scroll = tb.ScrolledFrame(fiscal_container, autohide=True)

        # 4. Impresora Ticket
        ticket_container = tb.Frame(notebook)
        notebook.add(ticket_container, text="Impresora Ticket")
        self.ticket_scroll = tb.ScrolledFrame(ticket_container, autohide=True)

        # 5. Impresora Matrix
        matrix_container = tb.Frame(notebook)
        notebook.add(matrix_container, text="Impresora Matrix")
        self.matrix_scroll = tb.ScrolledFrame(matrix_container, autohide=True)

        # 6. Comandos
        commands_container = tb.Frame(notebook)
        self.commands_container = commands_container
        notebook.add(commands_container, text="Comandos")
        self.commands_scroll = tb.ScrolledFrame(commands_container, autohide=True)

        # Construcción de pestañas
        self._build_console_tab()
        self._build_server_tab(self.server_scroll)
        self._build_fiscal_tab(self.fiscal_scroll)
        self._build_ticket_tab(self.ticket_scroll)
        self._build_matrix_tab(self.matrix_scroll)
        self._build_commands_tab(self.commands_scroll)

        # Bloqueo de seguridad en pestañas de configuración
        self._build_lock_overlay(server_container, "Configuración del Servidor", self.server_scroll.container)
        self._build_lock_overlay(fiscal_container, "Impresora Fiscal", self.fiscal_scroll.container)
        self._build_lock_overlay(ticket_container, "Impresora Ticket", self.ticket_scroll.container)
        self._build_lock_overlay(matrix_container, "Impresora Matrix", self.matrix_scroll.container)
        self._build_lock_overlay(commands_container, "Comandos", self.commands_scroll.container)

        self._schedule_log_tail()
        self._poll_ui_queue()

        self.root.bind("<Unmap>", self._on_minimize)
        self.root.withdraw()

    def _set_window_icon(self) -> None:
        try:
            if sys.platform.startswith("win"):
                icon_path = os.path.join(get_base_path(), "resources", "printer_fiscal.ico")
                if os.path.exists(icon_path):
                    self.root.iconbitmap(icon_path)
            else:
                icon_path = os.path.join(get_base_path(), "resources", "printer_fiscal.png")
                if os.path.exists(icon_path):
                    photo = tb.PhotoImage(file=icon_path)
                    self.root.iconphoto(True, photo)
                    self._icon_photo_ref = photo
        except Exception as e:
            logger.warning("No se pudo establecer el ícono de la ventana: %s", str(e))

    def _toggle_theme(self) -> None:
        """Alterna entre tema oscuro (darkly) y claro (bootstrap-light)."""
        if self._is_dark_theme:
            self.root.style.theme_use("bootstrap-light")
            self.theme_btn.config(text="🌙 Tema Oscuro", bootstyle="primary-outline")
            self._is_dark_theme = False
        else:
            self.root.style.theme_use("darkly")
            self.theme_btn.config(text="☀️ Tema Claro", bootstyle="secondary-outline")
            self._is_dark_theme = True
        self._apply_console_theme()

    def _build_lock_overlay(self, parent, title: str, content) -> None:
        lock_frame = tb.Frame(parent)

        center = tb.Frame(lock_frame)
        center.place(relx=0.5, rely=0.35, anchor=tbc.CENTER)

        tb.Label(center, text=f"🔒 {title}", font=("Segoe UI", 14, "bold")).pack(pady=(0, 15))
        tb.Label(center, text="Esta sección requiere el código de seguridad configurado.").pack(pady=(0, 10))

        code_var = tb.StringVar()
        entry = tb.Entry(center, textvariable=code_var, show="*", width=24)
        entry.pack(pady=(0, 10))

        def unlock(event=None) -> None:
            expected_code = get_security_code()
            if not expected_code:
                # Sin código configurado no hay con qué comparar: nunca se desbloquea (ni con el campo vacío)
                Messagebox.show_error(
                    "No hay código de seguridad configurado. Defina security.security_code en config/config.json "
                    "(o la variable PRINTER_SECURITY_CODE) y reinicie.",
                    title,
                )
                code_var.set("")
            elif code_var.get() == expected_code:
                lock_frame.pack_forget()
                content.pack(fill=tbc.BOTH, expand=tbc.YES)
                code_var.set("")
            else:
                Messagebox.show_error("Código de seguridad incorrecto.", title)
                code_var.set("")

        entry.bind("<Return>", unlock)
        tb.Button(center, text="Desbloquear", command=unlock, bootstyle="primary").pack()

        def relock() -> None:
            content.pack_forget()
            lock_frame.pack(fill=tbc.BOTH, expand=tbc.YES)
            code_var.set("")

        self._relock_callbacks.append(relock)
        relock()

    # ------------------------------------------------------------------
    # Ciclo de vida y cola de eventos UI (thread-safe)
    # ------------------------------------------------------------------
    def request_show(self) -> None:
        self._ui_queue.put("show")

    def request_hide(self) -> None:
        self._ui_queue.put("hide")

    def request_quit(self) -> None:
        self._ui_queue.put("quit")

    def report_fatal(self, message: str) -> None:
        """
        Informa un error grave desde cualquier hilo (p. ej. el hilo de Flask que no pudo iniciar).
        Es thread-safe: solo encola; el hilo de Tk muestra la ventana y el mensaje de error.
        Args:
            message: Texto del error para el usuario.
        """
        self._ui_queue.put(("error", message))

    def show(self) -> None:
        self.root.deiconify()
        if not self._placed:  # Windows la dejaba pegada (o por debajo de) la barra de tareas
            self._place_window()
            self._placed = True
        self.root.lift()
        self.root.focus_force()

    def _place_window(self) -> None:
        """Centra la ventana en la pantalla limitando su alto al área útil (pantalla menos barra de tareas)."""
        try:
            self.root.update_idletasks()
            geometry = window_geometry(
                self.root.winfo_screenwidth(),
                self.root.winfo_screenheight(),
                self.root.winfo_width() or WINDOW_SIZE[0],
                self.root.winfo_height() or WINDOW_SIZE[1],
            )
            self.root.geometry(geometry)
        except Exception as e:  # noqa: BLE001 - colocar la ventana nunca debe impedir mostrarla
            logger.debug("No se pudo centrar la ventana: %s", e)

    def hide(self) -> None:
        self.root.withdraw()
        for callback in self._relock_callbacks:
            try:
                callback()
            except Exception as e:
                logger.debug("Error en callback de relock: %s", str(e))

    def mainloop(self) -> None:
        self.root.mainloop()

    def _poll_ui_queue(self) -> None:
        try:
            while True:
                msg = self._ui_queue.get_nowait()
                if isinstance(msg, tuple) and msg[0] == "error":
                    self.show()
                    Messagebox.show_error(msg[1], "Servidor API")
                elif msg == "show":
                    self.show()
                elif msg == "hide":
                    self.hide()
                elif msg == "quit":
                    self._quit_application()
                    return
        except queue.Empty:
            pass
        self.root.after(100, self._poll_ui_queue)

    def _on_close(self) -> bool:
        """
        Botón cerrar (X) de la ventana: oculta a la bandeja en lugar de salir.
        ttkbootstrap destruye la ventana tras este callback salvo que devuelva False; destruirla terminaba
        el mainloop y cerraba la aplicación completa. Solo "Salir" de la bandeja cierra la aplicación.
        """
        self.hide()
        return False

    def _on_minimize(self, event) -> None:
        if event.widget == self.root and self.root.state() == "iconic":
            self.hide()

    def _quit_application(self) -> None:
        try:
            self.root.destroy()
        except Exception as e:
            logger.debug("Error destruyendo root: %s", str(e))
        os._exit(0)

    # ------------------------------------------------------------------
    # 1. Pestaña: Consola / Logs
    # ------------------------------------------------------------------
    def _build_console_tab(self) -> None:
        controls = tb.Frame(self.console_tab)
        controls.pack(fill=tbc.X, padx=5, pady=5)

        tb.Label(controls, text="Nivel de log:").pack(side=tbc.LEFT, padx=(0, 5))
        self.log_level_filter = tb.StringVar(value="TODOS")
        level_combo = tb.Combobox(
            controls,
            textvariable=self.log_level_filter,
            values=["TODOS", "DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"],
            state="readonly",
            width=10,
        )
        level_combo.pack(side=tbc.LEFT, padx=(0, 10))
        level_combo.bind("<<ComboboxSelected>>", lambda e: self._filter_logs())

        self.auto_scroll = tb.BooleanVar(value=True)
        tb.Checkbutton(
            controls, text="Auto-scroll", variable=self.auto_scroll, bootstyle="round-toggle"
        ).pack(side=tbc.LEFT, padx=5)

        tb.Button(controls, text="Limpiar vista", command=self._clear_console, bootstyle="secondary").pack(
            side=tbc.RIGHT, padx=5
        )
        tb.Button(controls, text="Copiar logs", command=self._copy_logs, bootstyle="info").pack(
            side=tbc.RIGHT, padx=5
        )

        self.console_text = tb.Text(self.console_tab, wrap="none", font=("Consolas", 9))
        self.console_text.pack(fill=tbc.BOTH, expand=tbc.YES, padx=5, pady=(0, 5))

        self._apply_console_theme()

    def _apply_console_theme(self) -> None:
        """Colores de la consola según el tema: en claro el texto quedaba casi invisible (gris claro sobre blanco)."""
        colors = CONSOLE_COLORS["dark" if self._is_dark_theme else "light"]
        self.console_text.configure(background=colors["bg"], foreground=colors["fg"], insertbackground=colors["fg"])
        for level in LOG_LEVELS:
            self.console_text.tag_config(level, foreground=colors[level])
        self.console_text.tag_config("DEFAULT", foreground=colors["fg"])

    def _schedule_log_tail(self) -> None:
        self._tail_current_log()
        self.root.after(1000, self._schedule_log_tail)

    def _tail_current_log(self) -> None:
        config = ConfigManager.get_config()
        log_cfg = config.get("logging", {})
        log_file_base = log_cfg.get("log_file", "printer_service")
        log_path = current_log_path(os.path.join(get_base_path(), "logs"), log_file_base)

        if not os.path.exists(log_path):
            return

        if self._current_log_path != log_path:
            self._current_log_path = log_path
            self._log_file_pos = 0
            self.console_text.delete("1.0", tbc.END)

        try:
            with open(log_path, "rb") as f:
                f.seek(self._log_file_pos)
                raw = f.read()
            # Solo líneas completas: un fragmento a medio escribir se deja para el próximo tic (evita partir una línea
            # o un código ANSI en dos y mostrar la segunda mitad sin nivel ni filtro)
            cut = raw.rfind(b"\n") + 1
            self._log_file_pos += cut
            new_chunk = raw[:cut].decode("utf-8", errors="replace")

            if new_chunk:
                for line in new_chunk.splitlines(keepends=True):
                    self._append_log_line(line)
                if self.auto_scroll.get():
                    self.console_text.see(tbc.END)
        except Exception as e:
            logger.debug("Error leyendo log: %s", str(e))

    def _append_log_line(self, line: str) -> None:
        filter_level = self.log_level_filter.get()
        clean_line = clean_log_line(line)  # el nivel se detecta sobre la línea limpia (sin códigos ANSI)
        tag = log_line_level(clean_line)

        if filter_level != "TODOS" and tag != filter_level and tag != "DEFAULT":
            return

        self.console_text.insert(tbc.END, clean_line, tag)

    def _filter_logs(self) -> None:
        self.console_text.delete("1.0", tbc.END)
        self._log_file_pos = 0
        self._tail_current_log()

    def _clear_console(self) -> None:
        self.console_text.delete("1.0", tbc.END)

    def _copy_logs(self) -> None:
        try:
            content = self.console_text.get("1.0", tbc.END)
            self.root.clipboard_clear()
            self.root.clipboard_append(content)
            Messagebox.show_info("Logs copiados al portapapeles.", "Consola")
        except Exception as e:
            logger.error("Error al copiar logs: %s", str(e))

    # ------------------------------------------------------------------
    # 2. Pestaña: Configuración del Servidor (config.json)
    # ------------------------------------------------------------------
    def _build_server_tab(self, parent) -> None:
        config = ConfigManager.get_config()
        server_cfg = config.get("server", {})
        proxy_cfg = config.get("proxy", {})
        logging_cfg = config.get("logging", {})
        security_cfg = config.get("security", {})

        self.sv: dict[str, tb.Variable] = {}

        # --- Servidor ---
        box = tb.LabelFrame(parent, text="Servidor", padding=10)
        box.pack(fill=tbc.X, padx=10, pady=10)
        self._add_entry(self.sv, box, "Host", "server_host", server_cfg.get("server_host", "127.0.0.1"))
        self._add_entry(self.sv, box, "Puerto", "server_port", server_cfg.get("server_port", 5051))
        self._add_combobox(self.sv, box, "Modo", "server_mode", sorted(VALID_SERVER_MODES), server_cfg.get("server_mode", "SPOOLER"))
        self._add_checkbox(self.sv, box, "Modo Debug", "server_debug", server_cfg.get("server_debug", False))
        self._add_checkbox(
            self.sv, box, "Auto-detectar puerto serial al iniciar", "scan_serial_port", server_cfg.get("scan_serial_port", False)
        )
        self._add_checkbox(self.sv, box, "Abrir navegador al iniciar", "auto_browser", server_cfg.get("auto_browser", False))

        # --- CORS ---
        origins_box = tb.LabelFrame(parent, text="Orígenes Permitidos (CORS)", padding=10)
        origins_box.pack(fill=tbc.X, padx=10, pady=10)
        tb.Label(
            origins_box,
            text="Patrones regex de orígenes autorizados a llamar la API (Odoo, sistemas remotos).",
            wraplength=800,
        ).pack(anchor=tbc.W)

        self.origins_listbox = tb.Listbox(origins_box, height=5)
        self.origins_listbox.pack(fill=tbc.X, pady=5)
        for origin in server_cfg.get("allowed_origins", []):
            self.origins_listbox.insert(tbc.END, origin)

        origin_entry_frame = tb.Frame(origins_box)
        origin_entry_frame.pack(fill=tbc.X)
        self.new_origin_entry = tb.Entry(origin_entry_frame)
        self.new_origin_entry.pack(side=tbc.LEFT, fill=tbc.X, expand=tbc.YES, padx=(0, 5))
        tb.Button(origin_entry_frame, text="Agregar", command=self._add_origin, bootstyle="success").pack(
            side=tbc.LEFT, padx=2
        )
        tb.Button(origin_entry_frame, text="Quitar", command=self._remove_origin, bootstyle="danger").pack(
            side=tbc.LEFT, padx=2
        )

        # --- Proxy ---
        proxy_box = tb.LabelFrame(parent, text="Proxy", padding=10)
        proxy_box.pack(fill=tbc.X, padx=10, pady=10)
        self._add_checkbox(self.sv, proxy_box, "Habilitar Proxy", "proxy_enabled", proxy_cfg.get("proxy_enabled", False))
        self._add_entry(self.sv, proxy_box, "URL Destino", "proxy_target", proxy_cfg.get("proxy_target", ""))

        # --- Logging ---
        logging_box = tb.LabelFrame(parent, text="Logging", padding=10)
        logging_box.pack(fill=tbc.X, padx=10, pady=10)
        self._add_checkbox(self.sv, logging_box, "Mostrar logs en consola", "log_output", logging_cfg.get("log_output", True))
        self._add_entry(self.sv, logging_box, "Nombre de archivo", "log_file", logging_cfg.get("log_file", "printer_spooler"))
        self._add_combobox(
            self.sv,
            logging_box,
            "Nivel",
            "log_level",
            ["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"],
            logging_cfg.get("log_level", "INFO"),
        )
        self._add_entry(self.sv, logging_box, "Formato", "log_format", logging_cfg.get("log_format", "%(asctime)s | %(levelname)s | %(message)s"))
        self._add_entry(self.sv, logging_box, "Días de retención", "log_days", logging_cfg.get("log_days", 7))

        # --- Seguridad ---
        security_box = tb.LabelFrame(parent, text="Seguridad", padding=10)
        security_box.pack(fill=tbc.X, padx=10, pady=10)
        self._add_entry(self.sv, security_box, "Código de seguridad", "security_code", security_cfg.get("security_code", ""), show="*")

        # --- Monitor fiscal en Odoo (envío de lecturas) ---
        self._build_monitor_push_box(parent, config)

        # --- Actualizaciones (releases de GitHub) ---
        self._build_update_box(parent)

        # --- Base de Datos SQLite y Respaldos ---
        db_box = tb.LabelFrame(parent, text="Base de Datos SQLite y Respaldos", padding=10)
        db_box.pack(fill=tbc.X, padx=10, pady=10)
        tb.Label(
            db_box,
            text="Control de idempotencia y estado de trabajos de impresión (data/print_jobs.db).\n"
                 "Los respaldos se generan de forma atómica y en caliente en la carpeta backups/.",
            wraplength=800,
        ).pack(anchor=tbc.W, pady=(0, 10))

        db_btn_row = tb.Frame(db_box)
        db_btn_row.pack(fill=tbc.X)
        tb.Button(
            db_btn_row,
            text="Crear Respaldo de BD",
            command=self._on_backup_db,
            bootstyle="info-outline",
        ).pack(side=tbc.LEFT, padx=(0, 10))
        tb.Button(
            db_btn_row,
            text="Restaurar Respaldo...",
            command=self._on_restore_db,
            bootstyle="warning-outline",
        ).pack(side=tbc.LEFT)

        # --- Trabajos de impresión abiertos ---
        self._build_open_jobs_box(parent)

        # --- Guardar ---
        save_row = tb.Frame(parent)
        save_row.pack(fill=tbc.X, padx=10, pady=15)
        tb.Button(
            save_row,
            text="Guardar Configuración del Servidor",
            command=self._save_server_config,
            bootstyle="success",
        ).pack(side=tbc.LEFT)

    def _build_open_jobs_box(self, parent) -> None:
        """
        Sección de la pestaña Servidor con los trabajos de impresión no completados y los botones
        "Actualizar" y "Marcar como fallido". La pestaña ya está protegida por el código de seguridad.
        Args:
            parent: Contenedor de la pestaña
        """
        box = tb.LabelFrame(parent, text="Trabajos de impresión abiertos", padding=10)
        box.pack(fill=tbc.X, padx=10, pady=10)
        tb.Label(
            box,
            text="Trabajos que no se completaron (en proceso, desconocidos o fallidos). Un trabajo atascado en "
            "'processing' o 'unknown' se puede marcar como fallido para que Odoo reintente.",
            wraplength=800,
        ).pack(anchor=tbc.W, pady=(0, 6))
        self.open_jobs_tree = tb.Treeview(box, columns=OPEN_JOB_COLUMNS, show="headings", height=6, selectmode="browse")
        for column in OPEN_JOB_COLUMNS:
            self.open_jobs_tree.heading(column, text=column)
            self.open_jobs_tree.column(column, width=120 if column != "Error" else 260, anchor=tbc.W)
        self.open_jobs_tree.pack(fill=tbc.X, pady=(0, 6))
        row = tb.Frame(box)
        row.pack(fill=tbc.X)
        tb.Button(row, text="Actualizar", command=self._on_refresh_open_jobs, bootstyle="info-outline").pack(
            side=tbc.LEFT, padx=(0, 10)
        )
        tb.Button(row, text="Marcar como fallido", command=self._on_force_fail_job, bootstyle="danger-outline").pack(
            side=tbc.LEFT
        )
        self._on_refresh_open_jobs()

    def _on_refresh_open_jobs(self) -> None:
        """Recarga la tabla de trabajos abiertos desde el job store; un error se informa sin romper la ventana."""
        try:
            jobs = list_open_jobs()
        except Exception as e:  # noqa: BLE001 - un fallo de la base se informa al operador sin romper la ventana
            logger.error("Error al listar trabajos abiertos: %s", str(e))
            Messagebox.show_error(f"Error al listar trabajos abiertos:\n{e}", "Trabajos de impresión")
            return
        self.open_jobs_tree.delete(*self.open_jobs_tree.get_children())
        for job in jobs:
            self.open_jobs_tree.insert("", tbc.END, values=format_open_job_row(job))

    def _on_force_fail_job(self) -> None:
        """
        Marca como fallido el trabajo seleccionado tras confirmar con el operador. Solo aplica a trabajos en
        'processing' o 'unknown'; nunca a completados.
        """
        selection = self.open_jobs_tree.selection()
        if not selection:
            Messagebox.show_info("Seleccione un trabajo de la lista.", "Trabajos de impresión")
            return
        document_id, operation_type = open_job_key(self.open_jobs_tree.item(selection[0], "values"))
        try:
            confirm = Messagebox.yesno(
                f"Documento: {document_id} ({operation_type})\n\n"
                "El reintento de Odoo imprimirá un documento NUEVO. Confirme que verificó en la máquina que este "
                "documento NO se emitió (o que quedó anulado) antes de continuar.",
                "Marcar como fallido",
                buttons=["Cancelar:secondary", "Marcar fallido:danger"],
            )
            if confirm != "Marcar fallido":
                return
            if not force_fail_job(document_id, operation_type, MANUAL_FAIL_REASON):
                Messagebox.show_info(
                    "El trabajo no está en proceso ni desconocido (ya cambió de estado); no se modificó.",
                    "Trabajos de impresión",
                )
            else:
                logger.warning("Trabajo %s/%s marcado como fallido manualmente", document_id, operation_type)
        except Exception as e:  # noqa: BLE001 - un fallo de la base se informa al operador sin romper la ventana
            logger.error("Error al marcar el trabajo como fallido: %s", str(e))
            Messagebox.show_error(f"Error al marcar el trabajo como fallido:\n{e}", "Trabajos de impresión")
        self._on_refresh_open_jobs()

    def _build_monitor_push_box(self, parent, config: dict[str, Any]) -> None:
        """
        Sección de la pestaña Servidor para el envío de lecturas del monitor fiscal a Odoo: activación, URL,
        token (oculto), intervalo, sucursal, estado del último envío y botón "Enviar ahora".
        La pestaña ya está protegida por el código de seguridad.
        Args:
            parent: Contenedor de la pestaña
            config: Configuración vigente
        """
        push_cfg = get_monitor_push_config(config)
        box = tb.LabelFrame(parent, text="Monitor fiscal en Odoo", padding=10)
        box.pack(fill=tbc.X, padx=10, pady=10)
        tb.Label(
            box,
            text="Envía a Odoo las lecturas del monitor fiscal (cada intervalo y justo antes y después de cada Z). "
            "Solo impresoras TFHKA en modo SPOOLER. El token lo genera Odoo en el diario. "
            "URL: https://<dominio-odoo>/fiscal_printer/monitor/push",
            wraplength=800,
        ).pack(anchor=tbc.W, pady=(0, 6))
        self._add_checkbox(self.sv, box, "Habilitar envío a Odoo", "push_enabled", push_cfg["enabled"])
        self._add_entry(self.sv, box, "URL de Odoo", "push_url", push_cfg["url"])
        self._add_entry(self.sv, box, "Token", "push_token", push_cfg["token"], show="*")
        self._add_entry(self.sv, box, "Intervalo (minutos, mínimo 15)", "push_interval_minutes", push_cfg["interval_minutes"])
        self._add_entry(self.sv, box, "Código de sucursal", "push_branch_code", push_cfg["branch_code"])

        status_row = tb.Frame(box)
        status_row.pack(fill=tbc.X, pady=(8, 0))
        self.push_status_label = tb.Label(status_row, text=self._monitor_push_status_text(), wraplength=600)
        self.push_status_label.pack(side=tbc.LEFT, fill=tbc.X, expand=tbc.YES)
        self.push_send_button = tb.Button(
            status_row, text="Enviar ahora", command=self._on_monitor_push_send, bootstyle="info-outline"
        )
        self.push_send_button.pack(side=tbc.RIGHT, padx=(5, 0))
        tb.Button(
            status_row, text="Actualizar estado", command=self._refresh_monitor_push_status, bootstyle="secondary-outline"
        ).pack(side=tbc.RIGHT)

    # Primera consulta de versiones tras el arranque y luego una vez al día (milisegundos para Tk.after)
    UPDATE_FIRST_CHECK_MS = 15_000
    UPDATE_CHECK_EVERY_MS = 24 * 60 * 60 * 1000

    def _build_update_box(self, parent) -> None:
        """
        Sección de actualizaciones: versión instalada, última publicada en GitHub y botones "Buscar actualizaciones"
        y "Actualizar". Solo avisa; instalar es siempre una acción manual (pestaña protegida por el código de
        seguridad). Programa la consulta automática al arrancar y una vez al día.
        Args:
            parent: Contenedor de la pestaña
        """
        self._update_info: UpdateInfo | None = None
        box = tb.LabelFrame(parent, text="Actualizaciones", padding=10)
        box.pack(fill=tbc.X, padx=10, pady=10)
        tb.Label(box, text=f"Versión instalada: {__version__}").pack(anchor=tbc.W)
        self.update_status_label = tb.Label(box, text="Última versión publicada: sin consultar", wraplength=800)
        self.update_status_label.pack(anchor=tbc.W, pady=(4, 6))
        if not is_supported():
            tb.Label(
                box,
                text="La actualización automática está disponible solo en la aplicación compilada para Windows; "
                "con el código fuente actualice con git pull.",
                wraplength=800,
            ).pack(anchor=tbc.W, pady=(0, 6))

        row = tb.Frame(box)
        row.pack(fill=tbc.X)
        self.update_check_button = tb.Button(
            row, text="Buscar actualizaciones", command=self._start_update_check, bootstyle="secondary-outline"
        )
        self.update_check_button.pack(side=tbc.LEFT, padx=(0, 10))
        self.update_apply_button = tb.Button(
            row, text="Actualizar", command=self._on_update_apply, bootstyle="warning", state=tbc.DISABLED
        )
        self.update_apply_button.pack(side=tbc.LEFT)

        self.root.after(self.UPDATE_FIRST_CHECK_MS, self._scheduled_update_check)

    def _scheduled_update_check(self) -> None:
        """Consulta automática de versiones (al arrancar y cada 24 horas)."""
        self._start_update_check()
        self.root.after(self.UPDATE_CHECK_EVERY_MS, self._scheduled_update_check)

    def _start_update_check(self) -> None:
        """Consulta el último release en un hilo (la red puede tardar) y muestra el resultado al terminar."""
        result: dict[str, UpdateInfo] = {}
        self.update_check_button.configure(state=tbc.DISABLED)
        self.update_status_label.configure(text="Consultando la última versión publicada...")
        worker = threading.Thread(
            target=lambda: result.update(info=check_latest(__version__)), name="update-check", daemon=True
        )
        worker.start()
        self._wait_thread(worker, lambda: self._show_update_info(result.get("info")))

    def _wait_thread(self, worker: threading.Thread, on_done) -> None:
        """
        Espera (sin bloquear Tk) a que termine un hilo y luego ejecuta on_done en el hilo de la ventana.
        Args:
            worker: Hilo a esperar
            on_done: Función sin argumentos a ejecutar al terminar
        """
        if worker.is_alive():
            self.root.after(500, self._wait_thread, worker, on_done)
            return
        on_done()

    def _show_update_info(self, info: UpdateInfo | None) -> None:
        """
        Muestra el resultado de la consulta y habilita "Actualizar" solo si hay una versión nueva y la instalación
        puede autoactualizarse.
        Args:
            info: Resultado de check_latest (None si el hilo falló)
        """
        self._update_info = info
        self.update_check_button.configure(state=tbc.NORMAL)
        if info is None:
            text = "No se pudo consultar la última versión"
        elif info.error:
            text = f"No se pudo consultar la última versión: {info.error}"
        elif info.available:
            text = f"NUEVA VERSIÓN DISPONIBLE: {info.latest} (instalada {__version__})"
            logger.info("Actualización disponible: %s (instalada %s)", info.latest, __version__)
        else:
            text = info.message or f"Última versión publicada: {info.latest or '--'} (está al día)"
        self.update_status_label.configure(text=text)
        can_update = bool(info and info.available and not info.error and is_supported())
        self.update_apply_button.configure(state=tbc.NORMAL if can_update else tbc.DISABLED)

    def _on_update_apply(self) -> None:
        """
        Botón "Actualizar": nunca durante una impresión; pide confirmación, descarga y verifica el paquete en un hilo
        y, si todo está bien, lanza la versión nueva en modo --apply-update y cierra esta aplicación.
        """
        info = self._update_info
        if not (info and info.available and is_supported()):
            return
        # Cubre impresiones (job store) y también reportes X/Z, comandos fiscales y ajuste de reloj
        if fiscal_operation_in_progress():
            Messagebox.show_warning(
                "Hay una operación fiscal en curso (impresión, reporte o comando). Intente de nuevo al terminar.",
                "Actualizaciones",
            )
            return
        answer = Messagebox.yesno(
            f"Se instalará la versión {info.latest} (instalada {__version__}).\n\n"
            "La aplicación se cerrará unos segundos y volverá a abrirse sola. Durante ese tiempo no se podrá imprimir.\n"
            "La configuración, los contadores y la base de datos no se modifican.\n\n¿Desea continuar?",
            "Actualizaciones",
            buttons=["Cancelar:secondary", "Actualizar:warning"],
        )
        if answer != "Actualizar":
            return

        result: dict[str, object] = {}

        def _download() -> None:
            """Descarga, verifica y prepara el paquete (en el hilo de trabajo)."""
            try:
                result["staged"] = download_and_stage(info, get_base_path())
            except UpdateError as e:
                result["error"] = str(e)
            except Exception as e:  # noqa: BLE001 - cualquier fallo se informa, la aplicación sigue igual
                result["error"] = f"Error inesperado: {e}"

        self.update_apply_button.configure(state=tbc.DISABLED)
        self.update_check_button.configure(state=tbc.DISABLED)
        self.update_status_label.configure(text=f"Descargando y verificando la versión {info.latest}...")
        worker = threading.Thread(target=_download, name="update-download", daemon=True)
        worker.start()
        self._wait_thread(worker, lambda: self._finish_update_apply(result))

    def _finish_update_apply(self, result: dict[str, object]) -> None:
        """
        Tras la descarga: si falló, informa y deja la aplicación igual; si el paquete está listo, lanza el actualizador
        (la versión nueva) y cierra esta aplicación para que pueda reemplazar sus archivos.
        Args:
            result: {"staged": Path} o {"error": str}
        """
        if "error" in result or "staged" not in result:
            message = str(result.get("error", "No se pudo preparar la actualización"))
            logger.error("Actualización cancelada: %s", message)
            self.update_status_label.configure(text=f"Actualización cancelada: {message}")
            self.update_check_button.configure(state=tbc.NORMAL)
            self.update_apply_button.configure(state=tbc.NORMAL)
            Messagebox.show_error(message, "Actualizaciones")
            return
        if fiscal_operation_in_progress():  # pudo empezar una operación fiscal durante la descarga
            self.update_status_label.configure(text="Operación fiscal en curso: pulse Actualizar de nuevo al terminar")
            self.update_check_button.configure(state=tbc.NORMAL)
            self.update_apply_button.configure(state=tbc.NORMAL)
            return
        try:
            launch_apply(result["staged"], get_base_path())
        except Exception as e:  # noqa: BLE001 - si no arranca el actualizador, la aplicación sigue funcionando
            logger.error("No se pudo iniciar el actualizador: %s", e)
            Messagebox.show_error(f"No se pudo iniciar el actualizador: {e}", "Actualizaciones")
            self.update_check_button.configure(state=tbc.NORMAL)
            self.update_apply_button.configure(state=tbc.NORMAL)
            return
        logger.info("Actualizador iniciado; cerrando la aplicación para aplicar la versión %s", self._update_info.latest)
        self._quit_application()

    @staticmethod
    def _monitor_push_status_text() -> str:
        """
        Texto del estado del envío: último intento, resultado, lecturas en cola y pausa por token rechazado.
        Returns:
            str: Estado legible para la ventana
        """
        status = monitor_push.get_status()
        parts = [
            f"Último intento: {status.get('last_attempt_at') or '--'}",
            f"Resultado: {status.get('last_result') or '--'}",
            f"En cola: {status.get('pending', 0)}",
        ]
        if status.get("paused"):
            parts.append("EN PAUSA: Odoo rechazó el token")
        return " · ".join(parts)

    def _refresh_monitor_push_status(self) -> None:
        """Actualiza la etiqueta de estado del envío a Odoo."""
        self.push_status_label.configure(text=self._monitor_push_status_text())

    def _on_monitor_push_send(self) -> None:
        """
        Botón "Enviar ahora": encola una lectura manual y vacía la cola en un hilo aparte (lectura de la máquina y
        petición a Odoo pueden tardar varios segundos) para no congelar la ventana. Usa la configuración guardada.
        """
        settings = get_monitor_push_config(ConfigManager.get_config())
        if not (settings["enabled"] and settings["url"] and settings["token"]):
            Messagebox.show_warning(
                "Habilite el envío y guarde la URL y el token antes de enviar.", "Monitor fiscal en Odoo"
            )
            return
        self.push_send_button.configure(state=tbc.DISABLED)
        self.push_status_label.configure(text="Enviando lectura a Odoo...")
        worker = threading.Thread(
            target=monitor_push.send_now, args=(ConfigManager.get_config(),), name="monitor-push-manual", daemon=True
        )
        worker.start()
        # Tk no es seguro entre hilos: se consulta el hilo desde el bucle de la ventana (after) en vez de actualizar desde él
        self._wait_thread(worker, self._finish_monitor_push_send)

    def _finish_monitor_push_send(self) -> None:
        """Rehabilita el botón de envío manual y muestra el estado al terminar el envío (hilo de la ventana)."""
        self.push_send_button.configure(state=tbc.NORMAL)
        self._refresh_monitor_push_status()

    def _add_origin(self) -> None:
        value = self.new_origin_entry.get().strip()
        if value:
            self.origins_listbox.insert(tbc.END, value)
            self.new_origin_entry.delete(0, tbc.END)

    def _remove_origin(self) -> None:
        selection = self.origins_listbox.curselection()
        for index in reversed(selection):
            self.origins_listbox.delete(index)

    def _save_server_config(self) -> None:
        config = ConfigManager.get_config()
        try:
            new_config = json.loads(json.dumps(config))
            new_config["server"] = {
                "allowed_origins": list(self.origins_listbox.get(0, tbc.END)),
                "auto_browser": self.sv["auto_browser"].get(),
                "scan_serial_port": self.sv["scan_serial_port"].get(),
                "server_debug": self.sv["server_debug"].get(),
                "server_host": self.sv["server_host"].get(),
                "server_mode": self.sv["server_mode"].get(),
                "server_port": int(self.sv["server_port"].get()),
            }
            new_config["proxy"] = {
                "proxy_enabled": self.sv["proxy_enabled"].get(),
                "proxy_target": self.sv["proxy_target"].get(),
            }
            new_config["logging"] = {
                "log_output": self.sv["log_output"].get(),
                "log_file": self.sv["log_file"].get(),
                "log_level": self.sv["log_level"].get(),
                "log_format": self.sv["log_format"].get(),
                "log_days": int(self.sv["log_days"].get()),
            }
            new_config["security"] = {
                "security_code": self.sv["security_code"].get(),
            }
            new_config["monitor_push"] = {
                "enabled": self.sv["push_enabled"].get(),
                "url": self.sv["push_url"].get().strip(),
                "token": self.sv["push_token"].get().strip(),
                "interval_minutes": int(self.sv["push_interval_minutes"].get()),
                "branch_code": self.sv["push_branch_code"].get().strip(),
            }
        except (ValueError, KeyError) as e:
            Messagebox.show_error(f"Valor inválido en el formulario: {e}", "Configuración del Servidor")
            return

        try:
            validate(new_config, CONFIG_SCHEMA)
        except ValidationError as e:
            Messagebox.show_error(f"Configuración inválida: {e.message}", "Configuración del Servidor")
            return

        try:
            ConfigManager.save_config(new_config)
            ConfigManager.reload_config()
            if self.flask_app is not None:
                self.flask_app.config.update(new_config)
        except Exception as e:
            Messagebox.show_error(f"No se pudo guardar la configuración: {e}", "Configuración del Servidor")
            return

        Messagebox.show_info("Configuración del servidor guardada correctamente.", "Configuración del Servidor")

    def _on_backup_db(self) -> None:
        try:
            path = backup_db()
            Messagebox.show_info(
                f"Respaldo generado exitosamente:\n\n{path}",
                "Respaldo de Base de Datos",
            )
        except Exception as e:
            logger.error("Error al crear respaldo de BD: %s", str(e))
            Messagebox.show_error(f"Error al crear respaldo:\n{e}", "Error de Respaldo")

    def _on_restore_db(self) -> None:
        try:
            default_dir = os.path.join(get_base_path(), "backups")
            file_path = filedialog.askopenfilename(
                title="Seleccionar archivo de respaldo SQLite",
                initialdir=default_dir if os.path.exists(default_dir) else get_base_path(),
                filetypes=[("Base de Datos SQLite", "*.db"), ("Todos los archivos", "*.*")],
            )
            if not file_path:
                return

            confirm = Messagebox.yesno(
                f"¿Está seguro de que desea restaurar la base de datos desde:\n\n{file_path}?\n\n"
                "La base de datos actual será sobrescrita.",
                "Confirmar Restauración",
                buttons=["Cancelar:secondary", "Restaurar:danger"],
            )
            if confirm == "Restaurar":
                restore_db(file_path)
                Messagebox.show_info(
                    "Base de datos restaurada exitosamente.",
                    "Restauración Completada",
                )
        except Exception as e:
            logger.error("Error al restaurar respaldo de BD: %s", str(e))
            Messagebox.show_error(f"Error al restaurar base de datos:\n{e}", "Error de Restauración")

    # ------------------------------------------------------------------
    # 3. Pestaña: Impresora Fiscal
    # ------------------------------------------------------------------
    def _build_fiscal_tab(self, parent) -> None:
        config = ConfigManager.get_config()
        fiscal_cfg = config.get("printers", {}).get("fiscal", {})
        template = _load_json_file(_fiscal_template_path())
        fiscal_tmpl = template.get("fiscal", {})
        fmt = template.get("format", {})

        self.fv: dict[str, tb.Variable] = {}

        # --- Hardware Fiscal ---
        hw_box = tb.LabelFrame(parent, text="Configuración del Dispositivo Fiscal (config.json)", padding=10)
        hw_box.pack(fill=tbc.X, padx=10, pady=10)
        self._add_checkbox(self.fv, hw_box, "Impresora Fiscal Habilitada", "fiscal_enabled", fiscal_cfg.get("fiscal_enabled", False))
        self._add_combobox(
            self.fv, hw_box, "Modelo", "fiscal_name", sorted(VALID_FISCAL_PRINTERS), fiscal_cfg.get("fiscal_name", "TFHKA")
        )

        port_row = tb.Frame(hw_box)
        port_row.pack(fill=tbc.X, pady=3)
        tb.Label(port_row, text="Puerto", width=22).pack(side=tbc.LEFT)
        self.fv["fiscal_port"] = tb.StringVar(value=fiscal_cfg.get("fiscal_port", ""))
        self.fiscal_port_combo = tb.Combobox(port_row, textvariable=self.fv["fiscal_port"])
        self.fiscal_port_combo.pack(side=tbc.LEFT, fill=tbc.X, expand=tbc.YES, padx=(0, 5))
        tb.Button(port_row, text="Escanear Puertos", command=self._scan_fiscal_ports, bootstyle="info").pack(side=tbc.LEFT)

        self._add_entry(self.fv, hw_box, "Baudrate", "fiscal_baudrate", fiscal_cfg.get("fiscal_baudrate", 9600))
        self._add_entry(self.fv, hw_box, "Timeout (s)", "fiscal_timeout", fiscal_cfg.get("fiscal_timeout", 2))
        self._add_combobox(
            self.fv,
            hw_box,
            "Código de Barras",
            "fiscal_barcode_type",
            sorted(VALID_BARCODE_TYPES),
            fiscal_cfg.get("fiscal_barcode_type", "CODE128"),
        )

        # --- Medios de pago (etiquetas del monitor) ---
        self._build_payment_labels_box(parent, get_payment_labels(config))

        # --- Datos de la Impresora ---
        info_box = tb.LabelFrame(parent, text="Datos de la Impresora (Plantilla)", padding=10)
        info_box.pack(fill=tbc.X, padx=10, pady=10)
        self._add_entry(self.fv, info_box, "Modelo plantilla", "model", fiscal_tmpl.get("model", ""))
        self._add_entry(self.fv, info_box, "Serial", "serial", fiscal_tmpl.get("serial", ""))
        self._add_entry(self.fv, info_box, "Nombre de Nota", "name_note", fiscal_tmpl.get("name_note", ""))

        # --- Formato del Documento ---
        format_box = tb.LabelFrame(parent, text="Formato del Documento", padding=10)
        format_box.pack(fill=tbc.X, padx=10, pady=10)

        lines_row = tb.Frame(format_box)
        lines_row.pack(fill=tbc.X, pady=(0, 10))
        tb.Label(lines_row, text="Líneas de dirección del cliente (1-3)").pack(side=tbc.LEFT)
        self.fv["partner_address_lines"] = tb.IntVar(value=int(fmt.get("partner_address_lines", 1)))
        spin = tb.Spinbox(
            lines_row, from_=1, to=3, textvariable=self.fv["partner_address_lines"], width=5,
            command=self._update_address_lines_note,
        )
        spin.pack(side=tbc.LEFT, padx=10)
        self.address_lines_note = tb.Label(format_box, bootstyle="warning", wraplength=800)
        self.address_lines_note.pack(anchor=tbc.W, pady=(0, 10))
        self._update_address_lines_note()

        grid = tb.Frame(format_box)
        grid.pack(fill=tbc.X)
        for index, (key, label) in enumerate(FORMAT_FLAGS):
            var = tb.BooleanVar(value=bool(fmt.get(key, False)))
            self.fv[key] = var
            row, col = divmod(index, 2)
            tb.Checkbutton(grid, text=label, variable=var, bootstyle="round-toggle").grid(
                row=row, column=col, sticky=tbc.W, padx=10, pady=4
            )

        save_row = tb.Frame(parent)
        save_row.pack(fill=tbc.X, padx=10, pady=15)
        tb.Button(
            save_row,
            text="Guardar Configuración Fiscal",
            command=self._save_fiscal_config,
            bootstyle="success",
        ).pack(side=tbc.LEFT)

    def _build_payment_labels_box(self, parent, labels: dict[str, str]) -> None:
        """
        Sección "Medios de pago (etiquetas)": 24 entradas (código: nombre) en una grilla de 4 columnas.
        Args:
            parent: Contenedor de la pestaña fiscal
            labels: Etiquetas vigentes por código ("01".."24")
        """
        self.payment_label_vars: dict[str, tb.StringVar] = {}
        box = tb.LabelFrame(parent, text="Medios de pago (etiquetas)", padding=10)
        box.pack(fill=tbc.X, padx=10, pady=10)
        tb.Label(
            box,
            text="Los nombres deben coincidir con los programados en la impresora (comando D imprime la programación)",
            bootstyle="secondary",
            wraplength=800,
        ).pack(anchor=tbc.W, pady=(0, 8))
        grid = tb.Frame(box)
        grid.pack(fill=tbc.X)
        columns = 4
        for index, code in enumerate(PAYMENT_CODES):
            row, col = divmod(index, columns)
            cell = tb.Frame(grid)
            cell.grid(row=row, column=col, sticky=tbc.EW, padx=4, pady=2)
            grid.columnconfigure(col, weight=1)
            tb.Label(cell, text=f"{code}:", width=3).pack(side=tbc.LEFT)
            var = tb.StringVar(value=labels.get(code, ""))
            self.payment_label_vars[code] = var
            tb.Entry(cell, textvariable=var, width=16).pack(side=tbc.LEFT, fill=tbc.X, expand=tbc.YES)
        tb.Button(
            box, text="Generar comandos PE", command=self._generate_payment_commands, bootstyle="info"
        ).pack(anchor=tbc.W, pady=(8, 4))
        tb.Label(
            box,
            text=(
                "Genera el JSON para programar estos nombres en la impresora (comando PE, máximo 14 caracteres). "
                "Se acepta en cualquier momento salvo con una factura abierta; revíselo en la pestaña Comandos "
                "antes de enviarlo."
            ),
            bootstyle="secondary",
            wraplength=800,
        ).pack(anchor=tbc.W)

    def _generate_payment_commands(self) -> None:
        """Arma el JSON de comandos PE con los valores actuales de la grilla y lo deja en la pestaña Comandos."""
        title = "Medios de pago"
        current = {code: var.get().strip() for code, var in self.payment_label_vars.items()}
        try:
            commands = build_payment_commands(current)
        except ValueError as e:
            Messagebox.show_error(str(e), title)
            return
        self.commands_text.delete("1.0", tbc.END)
        self.commands_text.insert("1.0", json.dumps({"commands": commands}, indent=4, ensure_ascii=False))
        self.notebook.select(self.commands_container)
        Messagebox.show_info(
            "El JSON con los comandos PE quedó listo en la pestaña Comandos. Revíselo antes de enviarlo.", title
        )

    def _collect_payment_labels(self) -> dict[str, str]:
        """
        Etiquetas de pago a guardar en la configuración: solo las que difieren de las de fábrica, para que
        las instalaciones sigan heredando los cambios futuros de los valores por defecto.
        Returns:
            dict[str, str]: {código: etiqueta} con las diferencias (puede incluir cadenas vacías)
        """
        defaults = _load_default_payment_labels()
        current = {code: var.get().strip() for code, var in self.payment_label_vars.items()}
        return {code: label for code, label in current.items() if label != defaults.get(code, "")}

    def _scan_fiscal_ports(self) -> None:
        try:
            scanner = get_serial_scanner()
            ports = scanner.scan_ports()
            values = [p["port"] for p in ports]
            self.fiscal_port_combo["values"] = values
            if not values:
                Messagebox.show_info("No se encontraron puertos seriales disponibles.", "Escaneo de Puertos")
        except Exception as e:
            Messagebox.show_error(f"Error escaneando puertos: {e}", "Escaneo de Puertos")

    def _update_address_lines_note(self) -> None:
        try:
            lines = self.fv["partner_address_lines"].get()
        except Exception:
            lines = 1
        remaining = 9 - lines
        self.address_lines_note.config(
            text=(
                f"Con {lines} línea(s) de dirección activa(s), quedan aproximadamente {remaining} índices "
                "(i00-i09) disponibles para teléfono, email y metadatos en impresoras TFHKA."
            )
        )

    def _save_fiscal_config(self) -> None:
        config = ConfigManager.get_config()
        too_long = payment_labels_too_long({code: var.get().strip() for code, var in self.payment_label_vars.items()})
        if too_long:
            Messagebox.show_error(
                f"Los nombres de los medios de pago admiten máximo {PAYMENT_LABEL_MAX_CHARS} caracteres. "
                f"Revise los códigos: {', '.join(too_long)}.",
                "Impresora Fiscal",
            )
            return
        try:
            new_config = json.loads(json.dumps(config))
            new_config["printers"]["fiscal"] = {
                "fiscal_enabled": self.fv["fiscal_enabled"].get(),
                "fiscal_name": self.fv["fiscal_name"].get(),
                "fiscal_port": self.fv["fiscal_port"].get(),
                "fiscal_baudrate": int(self.fv["fiscal_baudrate"].get()),
                "fiscal_timeout": int(self.fv["fiscal_timeout"].get()),
                "fiscal_barcode_type": self.fv["fiscal_barcode_type"].get(),
            }
            payment_labels = self._collect_payment_labels()
            if payment_labels:
                new_config["printers"]["fiscal"]["payment_labels"] = payment_labels
        except (ValueError, KeyError) as e:
            Messagebox.show_error(f"Valor inválido de hardware: {e}", "Impresora Fiscal")
            return

        try:
            validate(new_config, CONFIG_SCHEMA)
        except ValidationError as e:
            Messagebox.show_error(f"Configuración inválida: {e.message}", "Impresora Fiscal")
            return

        # Plantilla fiscal
        new_template = {
            "fiscal": {
                "model": self.fv["model"].get(),
                "serial": self.fv["serial"].get(),
                "name_note": self.fv["name_note"].get(),
            },
            "format": {
                "partner_address_lines": self.fv["partner_address_lines"].get(),
                **{key: self.fv[key].get() for key, _ in FORMAT_FLAGS if key != "partner_address_lines"},
            },
        }

        try:
            validate(new_template, FISCAL_TEMPLATE_SCHEMA)
        except ValidationError as e:
            Messagebox.show_error(f"Plantilla inválida: {e.message}", "Impresora Fiscal")
            return

        try:
            ConfigManager.save_config(new_config)
            ConfigManager.reload_config()
            if self.flask_app is not None:
                self.flask_app.config.update(new_config)
            _save_json_file(_fiscal_template_path(), new_template)

            from server.handlers.printer_manager import PrinterManager
            fiscal_name = new_config.get("printers", {}).get("fiscal", {}).get("fiscal_name", "")
            PrinterManager.remove_printer(fiscal_name.strip().lower())
        except Exception as e:
            Messagebox.show_error(f"Error al guardar configuración fiscal: {e}", "Impresora Fiscal")
            return

        Messagebox.show_info("Configuración y plantilla fiscal guardadas correctamente.", "Impresora Fiscal")

    # ------------------------------------------------------------------
    # 4. Pestaña: Impresora Ticket
    # ------------------------------------------------------------------
    def _build_ticket_tab(self, parent) -> None:
        config = ConfigManager.get_config()
        ticket_cfg = config.get("printers", {}).get("ticket", {})
        template = _load_json_file(_ticket_template_path())
        hdr = template.get("header", {})
        ftr = template.get("footer", {})
        fmt = template.get("format", {})

        self.tv: dict[str, tb.Variable] = {}

        # --- Hardware Ticket ---
        hw_box = tb.LabelFrame(parent, text="Configuración del Dispositivo Ticket (config.json)", padding=10)
        hw_box.pack(fill=tbc.X, padx=10, pady=10)
        self._add_checkbox(self.tv, hw_box, "Impresora Ticket Habilitada", "ticket_enabled", ticket_cfg.get("ticket_enabled", False))
        self._add_entry(self.tv, hw_box, "Nombre", "ticket_name", ticket_cfg.get("ticket_name", "PDF"))
        self._add_entry(self.tv, hw_box, "Puerto / Destino", "ticket_port", ticket_cfg.get("ticket_port", "PDF"))
        self._add_combobox(self.tv, hw_box, "Papel", "ticket_paper", ["80mm", "58mm"], ticket_cfg.get("ticket_paper", "80mm"))
        self._add_entry(self.tv, hw_box, "Plantilla", "ticket_template", ticket_cfg.get("ticket_template", "template_ticket_simple.json"))
        self._add_entry(self.tv, hw_box, "Archivo de Salida", "ticket_file", ticket_cfg.get("ticket_file", "docs/ticket_output.txt"))
        self._add_checkbox(self.tv, hw_box, "Impresión Directa", "ticket_direct", ticket_cfg.get("ticket_direct", False))
        self._add_checkbox(self.tv, hw_box, "Usar ESC/POS", "ticket_use_escpos", ticket_cfg.get("ticket_use_escpos", False))
        self._add_checkbox(self.tv, hw_box, "Código de Barras Habilitado", "barcode_enabled", ticket_cfg.get("barcode_enabled", False))
        self._add_combobox(
            self.tv,
            hw_box,
            "Tipo de Código de Barras",
            "barcode_type",
            sorted(VALID_BARCODE_TYPES),
            ticket_cfg.get("barcode_type", "BARCODE"),
        )
        self._add_checkbox(self.tv, hw_box, "Logo Habilitado", "logo_enabled", ticket_cfg.get("logo_enabled", False))
        self._add_entry(self.tv, hw_box, "Ancho de Logo (px)", "logo_width", ticket_cfg.get("logo_width", 480))
        self._add_entry(self.tv, hw_box, "Alto de Logo (px)", "logo_height", ticket_cfg.get("logo_height", 160))

        # --- Encabezado y Pie de Página (Plantilla) ---
        text_box = tb.LabelFrame(parent, text="Encabezado y Pie de Ticket (template_ticket_simple.json)", padding=10)
        text_box.pack(fill=tbc.X, padx=10, pady=10)
        self._add_entry(self.tv, text_box, "Título", "ticket_header_title", hdr.get("title", ""))
        self._add_entry(self.tv, text_box, "Subtítulo / RIF", "ticket_header_subtitle", hdr.get("subtitle", ""))
        self._add_entry(self.tv, text_box, "Empresa", "ticket_header_company", hdr.get("company", ""))
        self._add_entry(self.tv, text_box, "Dirección", "ticket_header_address", hdr.get("address", ""))
        self._add_entry(self.tv, text_box, "Teléfono", "ticket_header_phone", hdr.get("phone", ""))
        self._add_entry(self.tv, text_box, "Tipo de Documento", "ticket_header_type", hdr.get("type", ""))
        self._add_entry(self.tv, text_box, "Etiqueta Número", "ticket_header_name", hdr.get("name", ""))
        self._add_entry(self.tv, text_box, "Mensaje de Pie", "ticket_footer_message", ftr.get("message", ""))
        self._add_entry(self.tv, text_box, "Texto Legal", "ticket_footer_legal", ftr.get("legal", ""))

        # --- Formato del Ticket ---
        format_box = tb.LabelFrame(parent, text="Formato del Ticket (Plantilla)", padding=10)
        format_box.pack(fill=tbc.X, padx=10, pady=10)
        self._add_entry(self.tv, format_box, "Ancho en caracteres", "ticket_format_width", fmt.get("width", 64))
        self._add_entry(self.tv, format_box, "Separador", "ticket_format_separator", fmt.get("separator", "-"))
        self._add_combobox(self.tv, format_box, "Fuente", "ticket_format_font", ["A", "B"], fmt.get("font", "B"))
        self._add_entry(self.tv, format_box, "Ancho desc. ítem", "ticket_format_desc_width", fmt.get("width_item_description", 15))
        self._add_entry(self.tv, format_box, "Espacio libre", "ticket_format_free_space", fmt.get("width_free_space", 15))

        grid = tb.Frame(format_box)
        grid.pack(fill=tbc.X, pady=5)
        for index, (key, label) in enumerate(TICKET_FORMAT_FLAGS):
            var = tb.BooleanVar(value=bool(fmt.get(key, False)))
            self.tv[f"fmt_{key}"] = var
            row, col = divmod(index, 2)
            tb.Checkbutton(grid, text=label, variable=var, bootstyle="round-toggle").grid(
                row=row, column=col, sticky=tbc.W, padx=10, pady=4
            )

        save_row = tb.Frame(parent)
        save_row.pack(fill=tbc.X, padx=10, pady=15)
        tb.Button(
            save_row,
            text="Guardar Configuración Ticket",
            command=self._save_ticket_config,
            bootstyle="success",
        ).pack(side=tbc.LEFT)

    def _save_ticket_config(self) -> None:
        config = ConfigManager.get_config()
        try:
            new_config = json.loads(json.dumps(config))
            new_config["printers"]["ticket"] = {
                "ticket_enabled": self.tv["ticket_enabled"].get(),
                "ticket_name": self.tv["ticket_name"].get(),
                "ticket_port": self.tv["ticket_port"].get(),
                "ticket_paper": self.tv["ticket_paper"].get(),
                "ticket_template": self.tv["ticket_template"].get(),
                "ticket_file": self.tv["ticket_file"].get(),
                "ticket_direct": self.tv["ticket_direct"].get(),
                "ticket_use_escpos": self.tv["ticket_use_escpos"].get(),
                "barcode_enabled": self.tv["barcode_enabled"].get(),
                "barcode_type": self.tv["barcode_type"].get(),
                "logo_enabled": self.tv["logo_enabled"].get(),
                "logo_width": int(self.tv["logo_width"].get()),
                "logo_height": int(self.tv["logo_height"].get()),
            }
        except (ValueError, KeyError) as e:
            Messagebox.show_error(f"Valor inválido de hardware: {e}", "Impresora Ticket")
            return

        try:
            validate(new_config, CONFIG_SCHEMA)
        except ValidationError as e:
            Messagebox.show_error(f"Configuración inválida: {e.message}", "Impresora Ticket")
            return

        # Actualizar plantilla ticket
        template = _load_json_file(_ticket_template_path())
        template["header"] = {
            "title": self.tv["ticket_header_title"].get(),
            "subtitle": self.tv["ticket_header_subtitle"].get(),
            "company": self.tv["ticket_header_company"].get(),
            "address": self.tv["ticket_header_address"].get(),
            "phone": self.tv["ticket_header_phone"].get(),
            "type": self.tv["ticket_header_type"].get(),
            "name": self.tv["ticket_header_name"].get(),
        }
        template["footer"] = {
            "message": self.tv["ticket_footer_message"].get(),
            "legal": self.tv["ticket_footer_legal"].get(),
        }
        fmt = template.setdefault("format", {})
        try:
            fmt["width"] = int(self.tv["ticket_format_width"].get())
            fmt["separator"] = self.tv["ticket_format_separator"].get()
            fmt["font"] = self.tv["ticket_format_font"].get()
            fmt["width_item_description"] = int(self.tv["ticket_format_desc_width"].get())
            fmt["width_free_space"] = int(self.tv["ticket_format_free_space"].get())
            for key, _ in TICKET_FORMAT_FLAGS:
                fmt[key] = self.tv[f"fmt_{key}"].get()
        except ValueError as e:
            Messagebox.show_error(f"Formato numérico inválido en plantilla ticket: {e}", "Impresora Ticket")
            return

        try:
            ConfigManager.save_config(new_config)
            ConfigManager.reload_config()
            if self.flask_app is not None:
                self.flask_app.config.update(new_config)
            _save_json_file(_ticket_template_path(), template)
        except Exception as e:
            Messagebox.show_error(f"Error al guardar configuración ticket: {e}", "Impresora Ticket")
            return

        Messagebox.show_info("Configuración y plantilla de ticket guardadas correctamente.", "Impresora Ticket")

    # ------------------------------------------------------------------
    # 5. Pestaña: Impresora Matrix
    # ------------------------------------------------------------------
    def _build_matrix_tab(self, parent) -> None:
        config = ConfigManager.get_config()
        matrix_cfg = config.get("printers", {}).get("matrix", {})
        template = _load_json_file(_matrix_template_path())
        hdr = template.get("header", {})
        ftr = template.get("footer", {})
        fmt = template.get("format", {})

        self.mv: dict[str, tb.Variable] = {}

        # --- Hardware Matrix ---
        hw_box = tb.LabelFrame(parent, text="Configuración del Dispositivo Matriz (config.json)", padding=10)
        hw_box.pack(fill=tbc.X, padx=10, pady=10)
        self._add_checkbox(self.mv, hw_box, "Impresora Matriz Habilitada", "matrix_enabled", matrix_cfg.get("matrix_enabled", False))
        self._add_entry(self.mv, hw_box, "Nombre", "matrix_name", matrix_cfg.get("matrix_name", "LX-350"))
        self._add_entry(self.mv, hw_box, "Puerto / Destino", "matrix_port", matrix_cfg.get("matrix_port", "EPSON LX-350"))
        self._add_combobox(
            self.mv,
            hw_box,
            "Papel",
            "matrix_paper",
            sorted(VALID_MATRIX_PAPER_TYPES),
            matrix_cfg.get("matrix_paper", "MEDIA_CARTA"),
        )
        self._add_entry(self.mv, hw_box, "Plantilla", "matrix_template", matrix_cfg.get("matrix_template", "template_matriz_carta.json"))
        self._add_entry(self.mv, hw_box, "Archivo de Salida", "matrix_file", matrix_cfg.get("matrix_file", "docs/print_output.txt"))
        self._add_checkbox(self.mv, hw_box, "Impresión Directa", "matrix_direct", matrix_cfg.get("matrix_direct", False))
        self._add_checkbox(self.mv, hw_box, "Usar ESC/P", "matrix_use_escp", matrix_cfg.get("matrix_use_escp", False))

        # --- Encabezado y Pie de Matriz ---
        text_box = tb.LabelFrame(parent, text="Encabezado y Pie de Matriz (template_matriz_carta.json)", padding=10)
        text_box.pack(fill=tbc.X, padx=10, pady=10)
        self._add_entry(self.mv, text_box, "Título", "matrix_header_title", hdr.get("title", ""))
        self._add_entry(self.mv, text_box, "Subtítulo / RIF", "matrix_header_subtitle", hdr.get("subtitle", ""))
        self._add_entry(self.mv, text_box, "Empresa", "matrix_header_company", hdr.get("company", ""))
        self._add_entry(self.mv, text_box, "Dirección", "matrix_header_address", hdr.get("address", ""))
        self._add_entry(self.mv, text_box, "Teléfono", "matrix_header_phone", hdr.get("phone", ""))
        self._add_entry(self.mv, text_box, "Tipo de Documento", "matrix_header_type", hdr.get("type", ""))
        self._add_entry(self.mv, text_box, "Mensaje de Pie", "matrix_footer_message", ftr.get("message", ""))
        self._add_entry(self.mv, text_box, "Texto Legal", "matrix_footer_legal", ftr.get("legal", ""))

        # --- Formato de Matriz ---
        format_box = tb.LabelFrame(parent, text="Formato de Matriz (Plantilla)", padding=10)
        format_box.pack(fill=tbc.X, padx=10, pady=10)
        self._add_entry(self.mv, format_box, "Ancho de página", "matrix_format_page_width", fmt.get("page_width", 80))
        self._add_entry(self.mv, format_box, "Margen izquierdo", "matrix_format_margin_left", fmt.get("margin_left", 5))
        self._add_entry(self.mv, format_box, "Margen superior", "matrix_format_margin_top", fmt.get("margin_top", 3))
        self._add_entry(self.mv, format_box, "Margen inferior", "matrix_format_margin_bottom", fmt.get("margin_bottom", 3))
        self._add_entry(self.mv, format_box, "Separador", "matrix_format_separator", fmt.get("separator", "="))

        grid = tb.Frame(format_box)
        grid.pack(fill=tbc.X, pady=5)
        for index, (key, label) in enumerate(MATRIX_FORMAT_FLAGS):
            var = tb.BooleanVar(value=bool(fmt.get(key, False)))
            self.mv[f"fmt_{key}"] = var
            row, col = divmod(index, 2)
            tb.Checkbutton(grid, text=label, variable=var, bootstyle="round-toggle").grid(
                row=row, column=col, sticky=tbc.W, padx=10, pady=4
            )

        save_row = tb.Frame(parent)
        save_row.pack(fill=tbc.X, padx=10, pady=15)
        tb.Button(
            save_row,
            text="Guardar Configuración Matrix",
            command=self._save_matrix_config,
            bootstyle="success",
        ).pack(side=tbc.LEFT)

    def _save_matrix_config(self) -> None:
        config = ConfigManager.get_config()
        try:
            new_config = json.loads(json.dumps(config))
            new_config["printers"]["matrix"] = {
                "matrix_enabled": self.mv["matrix_enabled"].get(),
                "matrix_name": self.mv["matrix_name"].get(),
                "matrix_port": self.mv["matrix_port"].get(),
                "matrix_paper": self.mv["matrix_paper"].get(),
                "matrix_template": self.mv["matrix_template"].get(),
                "matrix_file": self.mv["matrix_file"].get(),
                "matrix_direct": self.mv["matrix_direct"].get(),
                "matrix_use_escp": self.mv["matrix_use_escp"].get(),
            }
        except (ValueError, KeyError) as e:
            Messagebox.show_error(f"Valor inválido de hardware: {e}", "Impresora Matrix")
            return

        try:
            validate(new_config, CONFIG_SCHEMA)
        except ValidationError as e:
            Messagebox.show_error(f"Configuración inválida: {e.message}", "Impresora Matrix")
            return

        # Actualizar plantilla matriz
        template = _load_json_file(_matrix_template_path())
        template["header"] = {
            **template.get("header", {}),
            "title": self.mv["matrix_header_title"].get(),
            "subtitle": self.mv["matrix_header_subtitle"].get(),
            "company": self.mv["matrix_header_company"].get(),
            "address": self.mv["matrix_header_address"].get(),
            "phone": self.mv["matrix_header_phone"].get(),
            "type": self.mv["matrix_header_type"].get(),
        }
        template["footer"] = {
            "message": self.mv["matrix_footer_message"].get(),
            "legal": self.mv["matrix_footer_legal"].get(),
        }
        fmt = template.setdefault("format", {})
        try:
            fmt["page_width"] = int(self.mv["matrix_format_page_width"].get())
            fmt["margin_left"] = int(self.mv["matrix_format_margin_left"].get())
            fmt["margin_top"] = int(self.mv["matrix_format_margin_top"].get())
            fmt["margin_bottom"] = int(self.mv["matrix_format_margin_bottom"].get())
            fmt["separator"] = self.mv["matrix_format_separator"].get()
            for key, _ in MATRIX_FORMAT_FLAGS:
                fmt[key] = self.mv[f"fmt_{key}"].get()
        except ValueError as e:
            Messagebox.show_error(f"Formato numérico inválido en plantilla matriz: {e}", "Impresora Matrix")
            return

        try:
            ConfigManager.save_config(new_config)
            ConfigManager.reload_config()
            if self.flask_app is not None:
                self.flask_app.config.update(new_config)
            _save_json_file(_matrix_template_path(), template)
        except Exception as e:
            Messagebox.show_error(f"Error al guardar configuración matriz: {e}", "Impresora Matrix")
            return

        Messagebox.show_info("Configuración y plantilla de matriz guardadas correctamente.", "Impresora Matrix")

    # ------------------------------------------------------------------
    # 6. Pestaña: Comandos
    # ------------------------------------------------------------------
    def _build_commands_tab(self, parent) -> None:
        # --- Comandos Fiscales Directos ---
        cmd_frame = tb.LabelFrame(parent, text="Comandos Fiscales Directos", bootstyle="secondary", padding=10)
        cmd_frame.pack(fill=tbc.X, padx=10, pady=10)

        tb.Label(
            cmd_frame,
            text='Pega un JSON con la estructura {"commands": ["CMD1", "CMD2"]} y presiona Enviar.',
            wraplength=800,
        ).pack(anchor=tbc.W, pady=(0, 5))

        self.commands_text = tb.Text(cmd_frame, height=12)
        self.commands_text.pack(fill=tbc.X, pady=5)
        self.commands_text.insert("1.0", '{\n    "commands": [\n        "S1",\n        "I0X"\n    ]\n}')

        cmd_btn_frame = tb.Frame(cmd_frame)
        cmd_btn_frame.pack(fill=tbc.X, pady=(0, 5))
        self.commands_send_button = tb.Button(
            cmd_btn_frame, text="Enviar Comandos", command=self._send_commands, bootstyle="warning"
        )
        self.commands_send_button.pack(side=tbc.LEFT)
        self.commands_status_label = tb.Label(cmd_btn_frame, text="", bootstyle="secondary")
        self.commands_status_label.pack(side=tbc.LEFT, padx=10)

        # --- Reportes Fiscales ---
        reports_frame = tb.LabelFrame(parent, text="Reportes Fiscales", bootstyle="secondary", padding=10)
        reports_frame.pack(fill=tbc.X, padx=10, pady=10)

        tb.Label(
            reports_frame,
            text="Impresión de reportes X (lectura) y Z (cierre diario).",
            wraplength=800,
        ).pack(anchor=tbc.W, pady=(0, 5))

        reports_btn_row = tb.Frame(reports_frame)
        reports_btn_row.pack(fill=tbc.X, pady=5)
        self.report_x_button = tb.Button(
            reports_btn_row, text="Imprimir Reporte X", command=lambda: self._print_report("X"), bootstyle="primary"
        )
        self.report_x_button.pack(side=tbc.LEFT, padx=(0, 10))
        self.report_z_button = tb.Button(
            reports_btn_row, text="Imprimir Reporte Z", command=lambda: self._print_report("Z"), bootstyle="danger"
        )
        self.report_z_button.pack(side=tbc.LEFT)
        self.reports_status_label = tb.Label(reports_btn_row, text="", bootstyle="secondary")
        self.reports_status_label.pack(side=tbc.LEFT, padx=10)

        # --- Reloj de la impresora ---
        clock_frame = tb.LabelFrame(parent, text="Reloj de la Impresora", bootstyle="secondary", padding=10)
        clock_frame.pack(fill=tbc.X, padx=10, pady=10)

        tb.Label(
            clock_frame,
            text=(
                "Ajusta la fecha y hora de la máquina con las del servidor. La máquina solo lo acepta si no hay "
                "ventas desde el último cierre Z (también se intenta automáticamente al emitir el Z)."
            ),
            wraplength=800,
        ).pack(anchor=tbc.W, pady=(0, 5))
        clock_btn_row = tb.Frame(clock_frame)
        clock_btn_row.pack(fill=tbc.X, pady=5)
        self.clock_sync_button = tb.Button(
            clock_btn_row, text="Ajustar reloj de la impresora", command=self._sync_printer_clock, bootstyle="info"
        )
        self.clock_sync_button.pack(side=tbc.LEFT)
        self.clock_status_label = tb.Label(clock_btn_row, text="", bootstyle="secondary")
        self.clock_status_label.pack(side=tbc.LEFT, padx=10)

    def _run_in_worker(self, name: str, func, on_done) -> None:
        """
        Ejecuta func() en un hilo daemon sin bloquear Tk y llama on_done(result) en el hilo de la ventana.
        Nunca lanza desde el hilo: la respuesta o la excepción se guardan en result["data"] / result["error"].
        Args:
            name: Nombre del hilo
            func: Función sin argumentos que hace la llamada HTTP
            on_done: Función que recibe el dict con "data" o "error"
        """
        result: dict[str, Any] = {}

        def run() -> None:
            try:
                result["data"] = func()
            except Exception as e:  # noqa: BLE001 - se informa en el hilo de la ventana
                result["error"] = e

        worker = threading.Thread(target=run, name=name, daemon=True)
        worker.start()
        self._wait_thread(worker, lambda: on_done(result))

    def _sync_printer_clock(self) -> None:
        """Solicita al servidor el ajuste forzado del reloj de la impresora (en un hilo) y muestra el resultado."""
        title = "Reloj de la Impresora"
        config = ConfigManager.get_config()
        self.clock_sync_button.configure(state=tbc.DISABLED)
        self.clock_status_label.configure(text="Ajustando el reloj... espere")

        def on_done(result: dict[str, Any]) -> None:
            self.clock_sync_button.configure(state=tbc.NORMAL)
            self.clock_status_label.configure(text="")
            if "error" in result:
                Messagebox.show_error(f"Error al ajustar el reloj: {result['error']}", title)
                return
            res_json = result["data"]
            data = res_json.get("data") or {}
            status = data.get("status")
            if status == "adjusted":
                Messagebox.show_info(f"Reloj ajustado. Diferencia previa: {data.get('drift_before')} s", title)
            elif status == "in_sync":
                Messagebox.show_info(f"El reloj ya está en hora (diferencia: {data.get('drift_seconds')} s).", title)
            elif status == "rejected":
                Messagebox.show_error(
                    f"{data.get('message')}\nSolo es posible si no se han registrado ventas desde el último cierre Z.",
                    title,
                )
            else:
                Messagebox.show_error(f"No se pudo ajustar el reloj:\n{res_json.get('message')}", title)

        self._run_in_worker("clock-sync", lambda: request_clock_sync(config), on_done)

    def _send_commands(self) -> None:
        """Valida el JSON de comandos y lo envía a la API local en un hilo, mostrando el resultado al terminar."""
        try:
            raw = self.commands_text.get("1.0", tbc.END).strip()
            data = json.loads(raw)
            commands = data.get("commands", [])
            if not isinstance(commands, list) or not commands:
                Messagebox.show_error("El JSON debe contener una lista no vacía en 'commands'.", "Comandos")
                return
            config = ConfigManager.get_config()
        except Exception as e:
            Messagebox.show_error(f"Error al enviar comandos: {e}", "Comandos")
            return

        self.commands_send_button.configure(state=tbc.DISABLED)
        self.commands_status_label.configure(text="Enviando comandos... espere")

        def on_done(result: dict[str, Any]) -> None:
            self.commands_send_button.configure(state=tbc.NORMAL)
            self.commands_status_label.configure(text="")
            if "error" in result:
                Messagebox.show_error(f"Error al enviar comandos: {result['error']}", "Comandos")
                return
            res_json = result["data"]
            if res_json.get("status"):
                Messagebox.show_info(
                    f"Comandos enviados con éxito:\n{json.dumps(res_json.get('data'), indent=2)}", "Comandos"
                )
            else:
                Messagebox.show_error(f"Falla al ejecutar comandos:\n{res_json.get('message')}", "Comandos")

        self._run_in_worker("send-commands", lambda: request_commands(config, commands), on_done)

    def _print_report(self, report_type: str) -> None:
        """Pide el reporte X o Z en un hilo; mientras dura bloquea ambos botones para que no se solapen."""
        if report_type == "Z":
            # El Z cierra el día fiscal y no se puede deshacer: se confirma antes de enviarlo (mismo estilo de
            # botones personalizados que la actualización y la restauración de la base de datos)
            answer = Messagebox.yesno(
                "El reporte Z cierra el día fiscal y no se puede deshacer. ¿Imprimir el reporte Z ahora?",
                "Reportes Fiscales",
                buttons=["No:secondary", "Sí:danger"],
            )
            if str(answer).lower() not in ("sí", "si", "yes"):
                return
        config = ConfigManager.get_config()
        self.report_x_button.configure(state=tbc.DISABLED)
        self.report_z_button.configure(state=tbc.DISABLED)
        self.reports_status_label.configure(text=f"Imprimiendo reporte {report_type}... espere")

        def on_done(result: dict[str, Any]) -> None:
            self.report_x_button.configure(state=tbc.NORMAL)
            self.report_z_button.configure(state=tbc.NORMAL)
            self.reports_status_label.configure(text="")
            if "error" in result:
                Messagebox.show_error(
                    f"Error al solicitar reporte {report_type}: {result['error']}", "Reportes Fiscales"
                )
                return
            res_json = result["data"]
            if res_json.get("status"):
                Messagebox.show_info(f"Reporte {report_type} ejecutado correctamente.", "Reportes Fiscales")
            else:
                Messagebox.show_error(
                    f"Error al imprimir reporte {report_type}:\n{res_json.get('message')}", "Reportes Fiscales"
                )

        self._run_in_worker(f"report-{report_type.lower()}", lambda: request_report(config, report_type), on_done)

    # ------------------------------------------------------------------
    # Helpers para construcción de widgets
    # ------------------------------------------------------------------
    def _add_entry(self, store: dict, parent, label: str, key: str, value: Any, show: str = None) -> None:
        row = tb.Frame(parent)
        row.pack(fill=tbc.X, pady=3)
        tb.Label(row, text=label, width=22).pack(side=tbc.LEFT)
        var = tb.StringVar(value=str(value) if value is not None else "")
        store[key] = var
        entry_kwargs = {"show": show} if show else {}
        tb.Entry(row, textvariable=var, **entry_kwargs).pack(side=tbc.LEFT, fill=tbc.X, expand=tbc.YES)

    def _add_checkbox(self, store: dict, parent, label: str, key: str, value: bool) -> None:
        var = tb.BooleanVar(value=bool(value))
        store[key] = var
        tb.Checkbutton(parent, text=label, variable=var, bootstyle="round-toggle").pack(anchor=tbc.W, pady=3)

    def _add_combobox(self, store: dict, parent, label: str, key: str, values: list[str], value: Any) -> None:
        row = tb.Frame(parent)
        row.pack(fill=tbc.X, pady=3)
        tb.Label(row, text=label, width=22).pack(side=tbc.LEFT)
        var = tb.StringVar(value=str(value) if value is not None else "")
        store[key] = var
        tb.Combobox(row, textvariable=var, values=values, state="readonly").pack(
            side=tbc.LEFT, fill=tbc.X, expand=tbc.YES
        )


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
    window = MainWindow()
    window.show()
    window.mainloop()
