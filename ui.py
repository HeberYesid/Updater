"""Interfaz de escritorio del parte semanal. El controlador ejecuta las operaciones."""

from datetime import datetime
from queue import Empty, SimpleQueue
from threading import Thread
import tkinter as tk
from tkinter import font, messagebox, ttk
from app import available


_PAPEL = "papel"
_SUPERFICIE = "superficie"
_TINTA = "tinta"
_SECUNDARIO = "secundario"
_AZUL = "azul"
_LINEA = "linea"
_ERROR = "error"
_AVISO = "aviso"

_TEMAS = {"system": "Sistema", "light": "Claro", "dark": "Oscuro"}
_PALETAS = {
    "light": dict(
        papel="#F3F5F8",
        superficie="#FFFFFF",
        tinta="#17243A",
        secundario="#47576C",
        azul="#1557A0",
        linea="#D5DDE7",
        error="#8B3028",
        aviso="#FFF2ED",
        borde="#758397",
        control="#FFFFFF",
        activo="#E6EFF9",
        pulsado="#D5E5F7",
        primario="#1557A0",
        primario_activo="#124883",
        primario_pulsado="#10396A",
        sobre_primario="#FFFFFF",
        deshabilitado="#E6EAF0",
        tenue="#586578",
    ),
    "dark": dict(
        papel="#141D2B",
        superficie="#1C293A",
        tinta="#EDF3FA",
        secundario="#B5C4D8",
        azul="#91C4FF",
        linea="#445670",
        error="#FFBBB0",
        aviso="#4A2B32",
        borde="#788DA8",
        control="#25354B",
        activo="#344B67",
        pulsado="#3D5878",
        primario="#91C4FF",
        primario_activo="#ACD3FF",
        primario_pulsado="#76AFEF",
        sobre_primario="#102238",
        deshabilitado="#263448",
        tenue="#A8B7CA",
    ),
}


def _tema_del_sistema(root, predeterminado):
    if root.tk.call("tk", "windowingsystem") == "win32":
        import winreg

        try:
            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize",
            ) as clave:
                valor, _tipo = winreg.QueryValueEx(clave, "AppsUseLightTheme")
            return "dark" if valor == 0 else "light"
        except OSError:
            pass
    return predeterminado


def _fecha(iso):
    if not iso:
        return "Sin fecha de revisión"
    try:
        fecha = datetime.fromisoformat(iso)
    except ValueError:
        return "Fecha de revisión no disponible"
    if fecha.tzinfo is not None:
        fecha = fecha.astimezone()
    return f"Última revisión: {fecha:%d/%m/%Y, %H:%M}"


def _revision(item):
    # No se relanza el mismo destino aunque cambie la lectura de la versión local.
    return (item["id"], item.get("latest"))


def _detalle(exc):
    return str(exc).strip() or type(exc).__name__


class _ParteSemanal:
    def __init__(self, root, controller):
        self.root = root
        self.controller = controller
        self.eventos = SimpleQueue()
        self.ocupado = False
        self.proteger_cierre = False
        self.vence = None
        self.informe = None
        self.desactualizado = False
        self.programada = None
        self.error_tarea = ""
        self.error_informe = ""
        self.error_portables = ""
        self.intentadas = {}
        self.items = []
        self.acciones = []
        self.envolturas = []

        root.title("Parte semanal")
        self.tema = self._preferencia_tema()
        self.tema_aplicado = None
        self.revision_tema = None
        rojo, verde, azul = root.winfo_rgb(root.cget("background"))
        luminosidad = 0.2126 * rojo + 0.7152 * verde + 0.0722 * azul
        self.tema_predeterminado = "dark" if luminosidad < 32768 else "light"
        self._estilos()
        self._colorear(root, background=_PAPEL)
        self._ventana()
        self._atajos()
        self._vigilar_tema()
        self.refrescar.focus_set()
        self._consultar(inicial=True)

    def _estilos(self):
        self.estilos = ttk.Style(self.root)
        # Los estilos nativos de Windows ignoran varios colores personalizados.
        self.estilos.theme_use("clam")

        familia = (
            "Segoe UI"
            if self.root.tk.call("tk", "windowingsystem") == "win32"
            else font.nametofont("TkDefaultFont", root=self.root).actual("family")
        )
        self.texto = (familia, 10)
        self.pequeno = (familia, 9)
        self.titulo = (familia, 27, "bold")
        self.subtitulo = (familia, 15, "bold")
        self.nombre = (familia, 13, "bold")
        self.fuerte = (familia, 10, "bold")
        self._aplicar_tema()

    def _preferencia_tema(self):
        leer = getattr(self.controller, "theme", None)
        valor, _error = self._llamar(leer) if callable(leer) else (None, "")
        return valor if isinstance(valor, str) and valor in _TEMAS else "system"

    def _cambiar_tema(self, _evento):
        etiqueta = self.valor_tema.get()
        tema = next(valor for valor, texto in _TEMAS.items() if texto == etiqueta)
        if tema == self.tema:
            return
        self.tema = tema
        self._cancelar_revision_tema()
        self._vigilar_tema()
        guardar = getattr(self.controller, "set_theme", None)
        if callable(guardar):
            _, error = self._llamar(guardar, tema)
            if error:
                messagebox.showwarning(
                    "Tema no guardado",
                    f"El tema se aplicó a esta ventana, pero no se pudo guardar.\n{error}",
                    parent=self.root,
                )

    def _vigilar_tema(self):
        self.revision_tema = None
        self._aplicar_tema()
        if self.tema == "system":
            self.revision_tema = self.root.after(2000, self._vigilar_tema)

    def _cancelar_revision_tema(self):
        if self.revision_tema is not None:
            self.root.after_cancel(self.revision_tema)
            self.revision_tema = None

    def _colorear(self, widget, **roles):
        widget._colores_parte = roles
        widget.configure(**{opcion: self.paleta[rol] for opcion, rol in roles.items()})
        return widget

    def _recolorear(self, widget):
        roles = getattr(widget, "_colores_parte", None)
        if roles:
            self._colorear(widget, **roles)
        for hijo in widget.winfo_children():
            self._recolorear(hijo)

    def _aplicar_tema(self):
        tema = self.tema
        if tema == "system":
            tema = _tema_del_sistema(self.root, self.tema_predeterminado)
        if tema != self.tema_aplicado:
            self.tema_aplicado = tema
            self.paleta = _PALETAS[tema]
            self._estilos_colores()
            self._recolorear(self.root)

    def _estilos_colores(self):
        p = self.paleta
        estilo = self.estilos
        for nombre, tipo, padding, normal, activo, pulsado, tinta in (
            (
                "Parte.TButton",
                self.texto,
                (9, 5),
                "control",
                "activo",
                "pulsado",
                _TINTA,
            ),
            (
                "PartePrincipal.TButton",
                self.fuerte,
                (10, 5),
                "primario",
                "primario_activo",
                "primario_pulsado",
                "sobre_primario",
            ),
        ):
            estilo.configure(
                nombre,
                font=tipo,
                padding=padding,
                background=p[normal],
                foreground=p[tinta],
                arrowcolor=p[tinta],
                focuscolor=p[tinta],
                bordercolor=p["borde"],
                lightcolor=p[normal],
                darkcolor=p[normal],
            )
            fondos = [
                ("disabled", p["deshabilitado"]),
                ("pressed", p[pulsado]),
                ("active", p[activo]),
                ("!disabled", p[normal]),
            ]
            estilo.map(
                nombre,
                background=fondos,
                lightcolor=fondos,
                darkcolor=fondos,
                foreground=[("disabled", p["tenue"]), ("!disabled", p[tinta])],
                bordercolor=[("focus", p[tinta]), ("disabled", p[_LINEA])],
            )
        estilo.configure(
            "Parte.TCheckbutton",
            font=self.texto,
            background=p[_PAPEL],
            foreground=p[_TINTA],
            focuscolor=p[_AZUL],
            indicatorbackground=p["control"],
            indicatorforeground=p[_TINTA],
            upperbordercolor=p["borde"],
            lowerbordercolor=p["borde"],
        )
        estilo.map(
            "Parte.TCheckbutton",
            foreground=[("disabled", p["tenue"]), ("!disabled", p[_TINTA])],
            indicatorbackground=[
                ("disabled", p["deshabilitado"]),
                ("pressed", p["pulsado"]),
                ("active", p["activo"]),
                ("!disabled", p["control"]),
            ],
            indicatorforeground=[("disabled", p["tenue"]), ("!disabled", p[_TINTA])],
        )
        estilo.configure(
            "Parte.Vertical.TScrollbar",
            background=p["control"],
            troughcolor=p[_SUPERFICIE],
            arrowcolor=p[_TINTA],
            bordercolor=p["borde"],
            lightcolor=p["control"],
            darkcolor=p["control"],
        )
        estilo.map(
            "Parte.Vertical.TScrollbar",
            background=[("pressed", p["pulsado"]), ("active", p["activo"])],
        )
        estilo.configure(
            "Parte.Horizontal.TProgressbar",
            background=p["primario"],
            troughcolor=p["deshabilitado"],
            bordercolor=p["borde"],
            lightcolor=p["primario"],
            darkcolor=p["primario"],
        )
        estilo.configure(
            "Parte.TCombobox",
            padding=(6, 4),
            background=p["control"],
            fieldbackground=p["control"],
            foreground=p[_TINTA],
            arrowcolor=p[_TINTA],
            bordercolor=p["borde"],
            lightcolor=p["control"],
            darkcolor=p["control"],
            selectbackground=p["activo"],
            selectforeground=p[_TINTA],
        )
        estilo.map(
            "Parte.TCombobox",
            background=[("active", p["activo"])],
            fieldbackground=[("readonly", p["control"])],
            foreground=[("readonly", p[_TINTA])],
            selectforeground=[("readonly", p[_TINTA])],
            selectbackground=[("readonly", p["activo"])],
            bordercolor=[("focus", p[_AZUL])],
        )
        if hasattr(self, "selector_tema"):
            self._colorear_lista_temas()

    def _ventana(self):
        r = self.root
        ancho = min(900, r.winfo_screenwidth() - 48)
        alto = min(740, r.winfo_screenheight() - 96)
        r.geometry(f"{ancho}x{alto}")
        r.minsize(min(510, ancho), min(420, alto))
        r.columnconfigure(0, weight=1)
        r.rowconfigure(3, weight=1)

        cabecera = self._colorear(tk.Frame(r), background=_PAPEL)
        cabecera.grid(row=0, column=0, sticky="ew", padx=24, pady=(18, 12))
        tema = self._colorear(tk.Frame(cabecera), background=_PAPEL)
        tema.pack(side="right", anchor="n", padx=(10, 0))
        self._etiqueta(tema, "Tema", self.pequeno, _SECUNDARIO, _PAPEL).pack(
            side="left", padx=(0, 6)
        )
        self.valor_tema = tk.StringVar(master=r, value=_TEMAS[self.tema])
        self.selector_tema = ttk.Combobox(
            tema,
            textvariable=self.valor_tema,
            values=tuple(_TEMAS.values()),
            state="readonly",
            width=8,
            font=self.texto,
            style="Parte.TCombobox",
        )
        self.selector_tema.pack(side="left")
        self._colorear_lista_temas()
        self.selector_tema.bind("<<ComboboxSelected>>", self._cambiar_tema)
        self._colorear(tk.Frame(cabecera, width=33, height=3), background=_AZUL).pack(
            anchor="w", pady=(0, 5)
        )
        self._etiqueta(cabecera, "Parte semanal", self.titulo, fondo=_PAPEL).pack(
            anchor="w"
        )
        self.fecha = self._etiqueta(
            cabecera, "Cargando el informe…", self.texto, _SECUNDARIO, _PAPEL
        )
        self.fecha.pack(anchor="w", pady=(2, 0))

        barra = self._colorear(tk.Frame(r), background=_PAPEL)
        barra.grid(row=1, column=0, sticky="ew", padx=24, pady=(0, 6))
        self.refrescar = self._boton(barra, "Refrescar", self._consultar)
        self.todas = self._boton(
            barra, "Actualizar todas", self._actualizar_todas, principal=True
        )
        self.portables = self._boton(
            barra, "Editar fuentes portables", self._editar_portables
        )
        self._barra_en_dos_lineas = None
        barra.bind("<Configure>", self._ajustar_barra)

        opciones = self._colorear(tk.Frame(r), background=_PAPEL)
        opciones.grid(row=2, column=0, sticky="ew", padx=24, pady=(0, 10))
        self.valor_tarea = tk.BooleanVar(master=r, value=False)
        self.tarea = ttk.Checkbutton(
            opciones,
            text="Tarea semanal",
            variable=self.valor_tarea,
            command=self._programar,
            style="Parte.TCheckbutton",
        )
        self.tarea.pack(side="left", padx=(0, 10))
        self.estado_tarea = self._etiqueta(
            opciones, "Consultando…", self.pequeno, _SECUNDARIO, _PAPEL
        )
        self.estado_tarea.pack(side="left")

        panel = self._colorear(
            tk.Frame(r, highlightthickness=1),
            background=_SUPERFICIE,
            highlightbackground=_LINEA,
        )
        panel.grid(row=3, column=0, sticky="nsew", padx=24)
        panel.columnconfigure(0, weight=1)
        panel.rowconfigure(0, weight=1)
        self.lienzo = self._colorear(
            tk.Canvas(
                panel,
                borderwidth=0,
                highlightthickness=2,
                takefocus=True,
                yscrollincrement=20,
            ),
            background=_SUPERFICIE,
            highlightbackground=_SUPERFICIE,
            highlightcolor=_AZUL,
        )
        self.lienzo.grid(row=0, column=0, sticky="nsew")
        scroll = ttk.Scrollbar(
            panel,
            orient="vertical",
            command=self.lienzo.yview,
            takefocus=False,
            style="Parte.Vertical.TScrollbar",
        )
        scroll.grid(row=0, column=1, sticky="ns")
        self.lienzo.configure(yscrollcommand=scroll.set)
        self.hoja = self._colorear(tk.Frame(self.lienzo), background=_SUPERFICIE)
        self.hoja.columnconfigure(0, weight=1)
        self.ventana_hoja = self.lienzo.create_window(
            0, 0, window=self.hoja, anchor="nw"
        )
        self.hoja.bind("<Configure>", self._limites)
        self.lienzo.bind("<Configure>", self._ajustar)

        pie = self._colorear(tk.Frame(r), background=_PAPEL)
        pie.grid(row=4, column=0, sticky="ew", padx=24, pady=(8, 10))
        pie.columnconfigure(0, weight=1)
        self.estado = self._etiqueta(
            pie, "Preparando el informe…", self.pequeno, _SECUNDARIO, _PAPEL
        )
        self.estado.grid(row=0, column=0, sticky="ew")
        self.progreso = ttk.Progressbar(
            pie,
            mode="indeterminate",
            length=110,
            takefocus=False,
            style="Parte.Horizontal.TProgressbar",
        )
        self.progreso.grid(row=0, column=1, sticky="e", padx=(12, 0))
        self.progreso.grid_remove()
        self.estado.bind("<Configure>", self._ajustar_pie)

    def _colorear_lista_temas(self):
        # Tk crea el Listbox emergente en Tcl y no expone sus colores en ttk.Style.
        selector = self.selector_tema
        lista = selector.tk.call("ttk::combobox::PopdownWindow", selector)
        p = self.paleta
        selector.tk.call(lista, "configure", "-background", p["borde"])
        selector.tk.call(
            f"{lista}.f.l",
            "configure",
            "-background",
            p["control"],
            "-foreground",
            p[_TINTA],
            "-selectbackground",
            p["activo"],
            "-selectforeground",
            p[_TINTA],
            "-font",
            self.texto,
        )

    def _etiqueta(self, padre, texto, tipo, color=_TINTA, fondo=_SUPERFICIE):
        return self._colorear(
            tk.Label(padre, text=texto, font=tipo, anchor="w", justify="left"),
            fg=color,
            bg=fondo,
        )

    def _boton(self, padre, texto, comando, principal=False):
        estilo = "PartePrincipal.TButton" if principal else "Parte.TButton"
        boton = ttk.Button(padre, text=texto, command=comando, style=estilo)

        def pulsar(_evento):
            boton.invoke()
            return "break"

        boton.bind("<Return>", pulsar)
        return boton

    def _ajustar_barra(self, evento):
        botones = (self.refrescar, self.todas, self.portables)
        dos_lineas = sum(boton.winfo_reqwidth() + 6 for boton in botones) > evento.width
        if self._barra_en_dos_lineas != dos_lineas:
            self._barra_en_dos_lineas = dos_lineas
            self.refrescar.grid(row=0, column=0, sticky="w", padx=(0, 6))
            self.todas.grid(row=0, column=1, sticky="w", padx=(0, 6))
            if dos_lineas:
                self.portables.grid(
                    row=1, column=0, columnspan=2, sticky="w", pady=(4, 0)
                )
            else:
                self.portables.grid(row=0, column=2, columnspan=1, sticky="w", pady=0)

    def _ajustar_pie(self, evento):
        limite = max(90, evento.width - 4)
        if int(self.estado.cget("wraplength")) != limite:
            self.estado.configure(wraplength=limite)

    def _atajos(self):
        self.root.protocol("WM_DELETE_WINDOW", self._cerrar)
        self.root.bind("<Control-KeyPress-r>", self._atajo_refrescar)
        self.root.bind("<Control-KeyPress-R>", self._atajo_refrescar)
        self.root.bind("<MouseWheel>", self._rueda)
        for tecla, cantidad, modo in (
            ("Up", -1, "units"),
            ("Down", 1, "units"),
            ("Prior", -1, "pages"),
            ("Next", 1, "pages"),
        ):
            self.lienzo.bind(
                f"<{tecla}>",
                lambda _e, n=cantidad, m=modo: self.lienzo.yview_scroll(n, m),
            )
        self.lienzo.bind("<Home>", lambda _e: self.lienzo.yview_moveto(0))
        self.lienzo.bind("<End>", lambda _e: self.lienzo.yview_moveto(1))

    def _atajo_refrescar(self, _evento):
        self._consultar()
        return "break"

    def _rueda(self, evento):
        if evento.widget is self.lienzo or str(evento.widget).startswith(
            f"{self.hoja}."
        ):
            if evento.delta:
                pasos = max(1, abs(evento.delta) // 120)
                self.lienzo.yview_scroll(-pasos if evento.delta > 0 else pasos, "units")
            return "break"
        return None

    def _limites(self, _evento=None):
        self.lienzo.configure(scrollregion=self.lienzo.bbox(self.ventana_hoja))

    def _ajustar(self, evento):
        self.lienzo.itemconfigure(self.ventana_hoja, width=evento.width - 4)
        self._ajustar_texto(evento.width)

    def _ajustar_texto(self, ancho):
        for etiqueta, margen in self.envolturas:
            etiqueta.configure(wraplength=max(100, min(860, ancho - margen)))

    def _mostrar_foco(self, evento):
        boton = evento.widget
        arriba = boton.winfo_rooty() - self.lienzo.winfo_rooty()
        abajo = arriba + boton.winfo_height()
        alto = self.lienzo.winfo_height()
        inicio = self.lienzo.canvasy(0)
        if arriba < 6:
            self.lienzo.yview_moveto(
                (inicio + arriba - 10) / max(1, self.hoja.winfo_height())
            )
        elif abajo > alto - 6:
            self.lienzo.yview_moveto(
                (inicio + abajo - alto + 14) / max(1, self.hoja.winfo_height())
            )

    def _cerrar(self):
        if self.proteger_cierre:
            messagebox.showinfo(
                "Operación en curso",
                "Espera a que termine la operación antes de cerrar el informe.",
                parent=self.root,
            )
            return
        if self.vence is not None:
            self.root.after_cancel(self.vence)
        self._cancelar_revision_tema()
        self.root.destroy()

    def _iniciar(self, texto, trabajo, resultado, *, escritura=False, total=0):
        if self.ocupado:
            return
        self.ocupado = True
        self.proteger_cierre = escritura
        self._controles()
        self.estado.configure(text=texto)
        self.progreso.configure(
            mode="determinate" if total else "indeterminate",
            maximum=total or 100,
            value=0,
        )
        self.progreso.grid()
        if not total:
            self.progreso.start(18)

        def ejecutar():
            try:
                valor = trabajo()
            except Exception as exc:
                self.eventos.put(("error", _detalle(exc)))
            else:
                self.eventos.put(("fin", valor))

        Thread(target=ejecutar, name="ParteSemanal", daemon=not escritura).start()
        self.vence = self.root.after(35, self._recibir, resultado)

    def _recibir(self, resultado):
        self.vence = None
        while True:
            try:
                tipo, valor = self.eventos.get_nowait()
            except Empty:
                self.vence = self.root.after(35, self._recibir, resultado)
                return
            if tipo == "avance":
                texto, completadas = valor
                self.estado.configure(text=texto)
                self.progreso.configure(value=completadas)
                continue
            self.ocupado = False
            self.proteger_cierre = False
            self.progreso.stop()
            self.progreso.grid_remove()
            resultado(valor, "") if tipo == "fin" else resultado(None, valor)
            self._controles()
            return

    @staticmethod
    def _llamar(funcion, *args):
        try:
            return funcion(*args), ""
        except Exception as exc:
            return None, _detalle(exc)

    def _consultar(self, inicial=False):
        def trabajo():
            consulta = self.controller.load if inicial else self.controller.scan
            return self._llamar(consulta), self._llamar(self.controller.scheduled)

        def listo(valor, error):
            informe, tarea = (
                valor if valor is not None else ((None, error), (None, error))
            )
            self._guardar_informe(*informe)
            self.programada, self.error_tarea = tarea
            self._dibujar(desde_arriba=True)
            self.estado.configure(
                text=(
                    "No se pudo cargar el informe."
                    if inicial and self.error_informe
                    else "No se pudo completar la revisión."
                    if self.error_informe
                    else "Informe cargado."
                    if inicial
                    else "Revisión terminada."
                )
            )

        texto = "Cargando el informe…" if inicial else "Buscando cambios…"
        self._iniciar(texto, trabajo, listo)

    def _guardar_informe(self, informe, error):
        self.error_informe = error
        self.desactualizado = bool(error)
        if informe is not None:
            self.informe = informe
            self.fecha.configure(text=_fecha(informe.get("checked_at")))
            vistos = set()
            self.items = []
            for item in informe.get("items", []):
                identidad = item["id"]
                if identidad not in vistos and available(item):
                    self.items.append(item)
                    vistos.add(identidad)
        elif self.informe is None:
            self.fecha.configure(text=_fecha(""))

    def _programar(self):
        if self.ocupado or self.programada is None:
            return
        habilitar = self.valor_tarea.get()
        self.valor_tarea.set(self.programada)

        def trabajo():
            _, error = self._llamar(self.controller.schedule, habilitar)
            actual, lectura = self._llamar(self.controller.scheduled)
            if not error and not lectura and actual != habilitar:
                error = "La tarea no quedó en el estado solicitado."
            return actual, "\n".join(filter(None, (error, lectura)))

        def listo(valor, error):
            self.programada, self.error_tarea = (
                valor if valor is not None else (None, error)
            )
            self._dibujar()
            self.estado.configure(
                text="No se pudo cambiar la tarea."
                if self.error_tarea
                else "Tarea semanal guardada."
            )

        self._iniciar("Guardando la tarea semanal…", trabajo, listo, escritura=True)

    def _editar_portables(self):
        def listo(_valor, error):
            self.error_portables = error
            self._dibujar()
            self.estado.configure(
                text=(
                    "No se pudo abrir el editor."
                    if error
                    else "Refresca después de guardar las fuentes portables."
                )
            )

        self._iniciar(
            "Abriendo el editor de fuentes…",
            self.controller.edit_portables,
            listo,
            escritura=True,
        )

    def _pendientes(self):
        if self.desactualizado:
            return []
        return [
            item
            for item in self.items
            if item.get("actionable") and _revision(item) not in self.intentadas
        ]

    def _actualizar_todas(self):
        self._actualizar(self._pendientes())

    def _actualizar(self, items):
        if self.ocupado:
            return
        permitidas = {_revision(item) for item in self._pendientes()}
        items = [item for item in items if _revision(item) in permitidas]
        total = len(items)
        if not total:
            return
        if total == 1:
            pregunta = f"¿Quieres actualizar {items[0]['name']} a {items[0]['latest']}?"
        else:
            pregunta = (
                f"¿Quieres actualizar los {total} elementos disponibles, uno por uno?"
            )
        if not messagebox.askyesno(
            "Confirmar actualización", pregunta, default="no", parent=self.root
        ):
            return

        def trabajo():
            resultados = []
            for indice, item in enumerate(items, start=1):
                self.eventos.put(
                    (
                        "avance",
                        (
                            f"Actualizando {indice}/{total}: {item['name'][:48]}",
                            indice - 1,
                        ),
                    )
                )
                _, error = self._llamar(self.controller.update, item)
                resultados.append((item, error))
            self.eventos.put(
                ("avance", ("Comprobando el resultado de la revisión…", total))
            )
            return resultados, self._llamar(self.controller.scan)

        def listo(valor, error):
            resultados, informe = (
                valor
                if valor is not None
                else (
                    [(item, error) for item in items],
                    (None, error),
                )
            )
            for item, fallo in resultados:
                self.intentadas[_revision(item)] = (item["name"], fallo)
            self._guardar_informe(*informe)
            self._dibujar()
            fallos = sum(bool(fallo) for _item, fallo in resultados)
            estado = f"Actualizaciones completadas: {total - fallos}. Fallos: {fallos}."
            if self.error_informe:
                estado = "Consulta los resultados: no se pudo refrescar el informe."
            self.estado.configure(text=estado)

        self._iniciar(
            "Preparando la actualización…", trabajo, listo, escritura=True, total=total
        )

    def _controles(self):
        pendientes = {_revision(item) for item in self._pendientes()}
        tarea = (
            "Estado desconocido"
            if self.programada is None
            else "Habilitada"
            if self.programada
            else "Deshabilitada"
        )
        self.valor_tarea.set(bool(self.programada))
        self.estado_tarea.configure(text=tarea)
        for boton, habilitado in (
            (self.refrescar, True),
            (self.todas, bool(pendientes)),
            (self.portables, True),
            (self.tarea, self.programada is not None),
            *(
                (boton, revision is None or revision in pendientes)
                for boton, revision in self.acciones
            ),
        ):
            boton.state(
                ["!disabled" if habilitado and not self.ocupado else "disabled"]
            )

    def _dibujar(self, desde_arriba=False):
        foco = self.root.focus_get()
        posicion = 0 if desde_arriba else self.lienzo.yview()[0]
        foco_en_lista = foco is not None and str(foco).startswith(f"{self.hoja}.")
        for hijo in self.hoja.winfo_children():
            hijo.destroy()
        self.envolturas.clear()
        self.acciones.clear()

        encabezado = self._colorear(tk.Frame(self.hoja), background=_SUPERFICIE)
        encabezado.pack(fill="x", padx=20, pady=(14, 10))
        self._etiqueta(encabezado, "Cambios detectados", self.subtitulo).pack(
            side="left"
        )
        cambios = [item for item in self.items if not item.get("age_hold")]
        en_espera = [item for item in self.items if item.get("age_hold")]
        cantidad = len(cambios)
        if self.informe is not None:
            texto = f"{cantidad} cambio" if cantidad == 1 else f"{cantidad} cambios"
            self._etiqueta(encabezado, texto, self.pequeno, _SECUNDARIO).pack(
                side="right", pady=(4, 0)
            )

        avisos = []
        if self.error_informe:
            introduccion = (
                "Se muestra el último informe. " if self.informe is not None else ""
            )
            avisos.append(
                f"No se pudo revisar el informe. {introduccion}Pulsa Refrescar para volver a consultar.\n{self.error_informe}"
            )
        if self.error_tarea:
            avisos.append(f"Tarea semanal: {self.error_tarea}")
        if self.error_portables:
            avisos.append(f"Fuentes portables: {self.error_portables}")
        avisos.extend(str(aviso) for aviso in (self.informe or {}).get("warnings", []))
        visibles = {_revision(item) for item in self.items}
        for revision, (nombre, error) in self.intentadas.items():
            if error and revision not in visibles:
                avisos.append(f"No se pudo actualizar {nombre}: {error}")
        for aviso in avisos:
            self._parrafo(
                self.hoja,
                aviso,
                self.texto,
                _ERROR,
                fondo=_AVISO,
                padx=20,
                pady=(0, 6),
                interior=8,
            )

        if not cambios and not en_espera:
            if self.informe is None or not self.informe.get("checked_at"):
                titulo = "Informe no disponible"
                texto = (
                    "Pulsa Refrescar para buscar cambios en las fuentes configuradas."
                )
            elif avisos:
                titulo = "Sin cambios confirmados"
                texto = "Revisa los avisos antes de dar la revisión por completa."
            else:
                titulo = "Sin cambios detectados"
                texto = "La última revisión no encontró diferencias de versión."
            self._parrafo(self.hoja, titulo, self.nombre, _TINTA, padx=20, pady=(12, 2))
            self._parrafo(
                self.hoja, texto, self.texto, _SECUNDARIO, padx=20, pady=(0, 20)
            )
        for item in cambios:
            self._fila(item)

        if en_espera:
            self._parrafo(
                self.hoja, "En espera", self.subtitulo, _TINTA, padx=20, pady=(14, 4)
            )
        for item in en_espera:
            self._fila(item)

        inciertos = [
            r
            for r in (self.informe or {}).get("items", [])
            if r.get("update_available", False) is None
        ]
        if inciertos:
            self._parrafo(
                self.hoja,
                "Sin versión comprobable",
                self.subtitulo,
                _TINTA,
                padx=20,
                pady=(14, 4),
            )
            for row in inciertos:
                self._parrafo(
                    self.hoja,
                    f"{row['name']} · {row['source']}",
                    self.fuerte,
                    _TINTA,
                    padx=20,
                    pady=(6, 0),
                )
                self._parrafo(
                    self.hoja,
                    row.get("notes") or "No se pudo comparar con la versión instalada.",
                    self.texto,
                    _SECUNDARIO,
                    padx=20,
                    pady=(1, 8),
                )

        self._ajustar_texto(self.lienzo.winfo_width())
        self.hoja.update_idletasks()
        self._limites()
        self.lienzo.yview_moveto(posicion)
        if foco_en_lista:
            self.lienzo.focus_set()

    def _parrafo(
        self,
        padre,
        texto,
        tipo,
        color,
        *,
        fondo=_SUPERFICIE,
        padx=0,
        pady=0,
        interior=0,
    ):
        etiqueta = self._etiqueta(padre, texto, tipo, color, fondo)
        etiqueta.configure(padx=interior, pady=interior)
        etiqueta.pack(fill="x", padx=padx, pady=pady)
        self.envolturas.append((etiqueta, 56 + 2 * interior))

    def _fila(self, item):
        fila = self._colorear(tk.Frame(self.hoja), background=_SUPERFICIE)
        fila.pack(fill="x", padx=20, pady=(0, 12))
        self._colorear(tk.Frame(fila, height=1), background=_LINEA).pack(
            fill="x", pady=(0, 10)
        )
        self._parrafo(fila, str(item["name"]), self.nombre, _TINTA)
        actual = item.get("current") or "No disponible"
        self._parrafo(
            fila,
            f"Instalada: {actual}     →     Disponible: {item['latest']}",
            self.fuerte,
            _AZUL,
            pady=(3, 0),
        )
        fuente = item.get("source") or "No indicada"
        self._parrafo(fila, f"Fuente: {fuente}", self.pequeno, _SECUNDARIO, pady=(3, 0))
        if item.get("used_by"):
            usos = ", ".join(map(str, item["used_by"]))
            self._parrafo(
                fila, f"Usado por: {usos}", self.pequeno, _SECUNDARIO, pady=(1, 0)
            )
        self._parrafo(
            fila,
            str(
                item.get("notes") or "Sin notas de versión disponibles en esta fuente."
            ),
            self.texto,
            _TINTA,
            pady=(5, 0),
        )

        revision = _revision(item)
        intento = self.intentadas.get(revision)
        if intento is not None:
            _, error = intento
            texto = (
                f"Falló la actualización: {error}\nVerifica la instalación antes de volver a intentarlo."
                if error
                else "Actualización ejecutada; el informe aún muestra las mismas versiones."
            )
            self._parrafo(
                fila, texto, self.texto, _ERROR if error else _SECUNDARIO, pady=(5, 0)
            )
        elif not item.get("actionable"):
            self._parrafo(
                fila,
                "Sin actualización desde el informe.",
                self.pequeno,
                _SECUNDARIO,
                pady=(5, 0),
            )

        url = item.get("url")
        puede_actualizar = item.get("actionable") and intento is None
        if puede_actualizar or url:
            botones = self._colorear(tk.Frame(fila), background=_SUPERFICIE)
            botones.pack(fill="x", pady=(6, 0))
            if puede_actualizar:
                boton = self._boton(
                    botones, "Actualizar", lambda: self._actualizar([item])
                )
                boton.pack(side="left", padx=(0, 7))
                boton.bind("<FocusIn>", self._mostrar_foco)
                self.acciones.append((boton, revision))
            if url:
                boton = self._boton(
                    botones, "Copiar enlace de la fuente", lambda: self._copiar(url)
                )
                boton.pack(side="left")
                boton.bind("<FocusIn>", self._mostrar_foco)
                self.acciones.append((boton, None))

    def _copiar(self, url):
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(str(url))
        except tk.TclError:
            self.estado.configure(text="No se pudo copiar el enlace de la fuente.")
        else:
            self.estado.configure(text="Enlace copiado al portapapeles.")


def run_ui(controller):
    """Abre la ventana en el hilo principal y espera hasta que se cierre."""
    root = tk.Tk()
    _ParteSemanal(root, controller)
    root.mainloop()
