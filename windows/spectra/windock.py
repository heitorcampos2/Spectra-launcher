"""Apps do Chrome/Edge "dentro" do Spectra (janela encaixada).

Os sites não deixam abrir em frame (e perderiam o login), então o app abre na janela real dele e o
Spectra a encaixa na própria área: a janela do app fica presa ao Spectra (dona da janela), por cima
dele, fora da barra de tarefas, e acompanha se o Spectra mover ou mudar de tamanho.

A barra de título do Chrome não dá para recortar (o Chrome desenha por uma camada de vídeo que ignora
o recorte do Windows), então o Spectra põe POR CIMA dela uma barrinha própria do mesmo tamanho, presa
ao app: Voltar, Início, Opções, o nome do app e os outros apps abertos. Assim o app usa a área toda.

Início esconde o app (continua aberto); abrir de novo mostra na hora. Ao fechar o Spectra, todos os
apps são soltos (voltam a ser janelas normais) e o Spectra para de mexer em janelas. Só Windows.
"""
import ctypes
import os
import queue
import threading
import time
from ctypes import wintypes

IS_WIN = os.name == "nt"
SPECTRA_ID = "HeitorCampos.Spectra"
GWL_EXSTYLE, GWLP_HWNDPARENT = -20, -8
WS_EX_APPWINDOW, WS_EX_TOOLWINDOW = 0x40000, 0x80
SW_HIDE, SW_SHOW, SW_RESTORE, SW_SHOWMINNOACTIVE, SW_SHOWNOACTIVATE = 0, 5, 9, 7, 4
SWP_NOZORDER, SWP_NOACTIVATE, SWP_FRAMECHANGED = 0x4, 0x10, 0x20
WM_CLOSE, WM_APPCOMMAND = 0x10, 0x319
APPCMD = {"back": 1, "forward": 2, "reload": 3}
TITLE_DIP = 32          # altura da barra de título de um app do Chrome (janela restaurada), em pixels lógicos

if IS_WIN:
    u32 = ctypes.windll.user32
    u32.GetWindowLongPtrW.restype = ctypes.c_ssize_t
    u32.GetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int]
    u32.SetWindowLongPtrW.restype = ctypes.c_ssize_t
    u32.SetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t]
    u32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]


def _dpi_aware():
    try:
        u32.SetThreadDpiAwarenessContext(ctypes.c_void_p(-4))   # pixels reais em todo monitor
    except (AttributeError, OSError):
        pass
    try:
        ctypes.windll.ole32.CoInitialize(None)
    except OSError:
        pass


def _title(h):
    n = u32.GetWindowTextLengthW(h)
    b = ctypes.create_unicode_buffer(n + 1)
    u32.GetWindowTextW(h, b, n + 1)
    return b.value


def _top_windows():
    """Janelas de primeiro nível do Chrome/Edge (classe Chrome_WidgetWin_1) com título."""
    out = []
    proto = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def cb(h, _):
        cls = ctypes.create_unicode_buffer(64)
        u32.GetClassNameW(h, cls, 64)
        if cls.value == "Chrome_WidgetWin_1" and _title(h):
            out.append(h)
        return True
    u32.EnumWindows(proto(cb), 0)
    return out


BROWSERS = ("chrome.exe", "msedge.exe", "brave.exe")


def _proc_name(h):
    """Nome do programa dono da janela (ex.: chrome.exe). O Claude desktop, o Spotify, o Teams etc. usam o mesmo
    tipo de janela do Chrome, então é isto que separa uma janela do navegador das janelas desses programas."""
    pid = wintypes.DWORD()
    u32.GetWindowThreadProcessId(h, ctypes.byref(pid))
    k32 = ctypes.windll.kernel32
    hp = k32.OpenProcess(0x1000, False, pid.value)      # PROCESS_QUERY_LIMITED_INFORMATION
    if not hp:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(520)
        n = wintypes.DWORD(520)
        if k32.QueryFullProcessImageNameW(hp, 0, buf, ctypes.byref(n)):
            return os.path.basename(buf.value).lower()
        return ""
    finally:
        k32.CloseHandle(hp)


def _rect(h):
    r = wintypes.RECT()
    u32.GetWindowRect(h, ctypes.byref(r))
    return r.left, r.top, r.right, r.bottom


def _ext(h):
    e = wintypes.RECT()
    if ctypes.windll.dwmapi.DwmGetWindowAttribute(h, 9, ctypes.byref(e), ctypes.sizeof(e)) != 0:
        return _rect(h)
    return e.left, e.top, e.right, e.bottom


def _client(h):
    c = wintypes.RECT()
    u32.GetClientRect(h, ctypes.byref(c))
    p = wintypes.POINT(0, 0)
    u32.ClientToScreen(h, ctypes.byref(p))
    return p.x, p.y, p.x + c.right, p.y + c.bottom


EV_FOREGROUND, EV_MIN_START, EV_MIN_END, EV_LOCATION = 0x3, 0x16, 0x17, 0x800B
HWND_TOPMOST, HWND_NOTOPMOST = -1, -2
SWP_NOSIZE, SWP_NOMOVE = 0x1, 0x2
if IS_WIN:
    u32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.UINT]
WINEVENTPROC = ctypes.WINFUNCTYPE(None, wintypes.HANDLE, wintypes.DWORD, wintypes.HWND, wintypes.LONG, wintypes.LONG,
                                  wintypes.DWORD, wintypes.DWORD) if IS_WIN else None


def _foreground(h):
    """Traz a janela para a frente (o Windows só deixa quem já está na frente fazer isso; o Alt libera)."""
    u32.keybd_event(0x12, 0, 0, 0)
    u32.keybd_event(0x12, 0, 2, 0)
    u32.SetForegroundWindow(h)


# ===================================================================================== barrinha do Spectra
class Bar:
    """Barrinha própria (tkinter, sem borda) por cima da barra de título do app encaixado.
    Toda a parte gráfica roda numa linha própria; as outras partes mandam pedidos pela fila."""

    GLYPH = {"back": "\uE72B", "home": "\uE80F", "more": "\uE712", "close": "\uE8BB"}

    def __init__(self, dock):
        self.dock = dock
        self.q = queue.Queue()
        self.colors = {"bg": "#16181d", "fg": "#ffffff", "accent": "#3b82f6", "chip": "#262a33"}
        self.hwnd = None
        self._t = None
        self._hooks = []

    def _ensure(self):
        if not self._t or not self._t.is_alive():
            self._t = threading.Thread(target=self._run, name="spectra-bar", daemon=True)
            self._t.start()

    def show(self, rect, owner, title, others):
        self._ensure()
        self.q.put(("show", rect, owner, title, tuple(others)))

    def hide(self):
        if self._t and self._t.is_alive():
            self.q.put(("hide",))

    def set_colors(self, **c):
        self.colors.update({k: v for k, v in c.items() if v})

    # ------------------------------------------------ linha do tkinter
    def _run(self):
        import tkinter as tk
        import tkinter.font as tkfont
        _dpi_aware()
        root = tk.Tk()
        root.withdraw()
        try:
            dpi = u32.GetDpiForSystem()
        except AttributeError:
            dpi = 96
        root.tk.call("tk", "scaling", dpi / 72)
        fams = set(tkfont.families(root))
        icon_font = "Segoe Fluent Icons" if "Segoe Fluent Icons" in fams else "Segoe MDL2 Assets"
        win = tk.Toplevel(root)
        win.overrideredirect(True)
        win.withdraw()
        state = {"sig": None}

        def hwnd_of():
            if not self.hwnd:
                win.update_idletasks()
                h = int(win.wm_frame(), 16)
                ex = u32.GetWindowLongPtrW(h, GWL_EXSTYLE)
                u32.SetWindowLongPtrW(h, GWL_EXSTYLE, (ex | WS_EX_TOOLWINDOW) & ~WS_EX_APPWINDOW)   # fora da barra de tarefas
                self.hwnd = h
            return self.hwnd

        # avisos do Windows (janela da frente, minimizar, mover): o Spectra reage na hora, sem prender janela nenhuma
        def on_event(_hook, event, hwnd, id_obj, _child, _thread, _time):
            try:
                self.dock._on_winevent(event, hwnd, id_obj)
            except Exception:  # noqa: BLE001
                pass
        cb = WINEVENTPROC(on_event)
        self._hooks = [cb,
                       u32.SetWinEventHook(EV_FOREGROUND, EV_FOREGROUND, None, cb, 0, 0, 0),
                       u32.SetWinEventHook(EV_MIN_START, EV_MIN_END, None, cb, 0, 0, 0),
                       u32.SetWinEventHook(EV_LOCATION, EV_LOCATION, None, cb, 0, 0, 0)]

        def act(a, key=None):
            threading.Thread(target=self.dock.action, args=(a, key), daemon=True).start()

        def menu(btn):
            c = self.colors
            m = tk.Menu(win, tearoff=0, bg="#1f232b", fg="#ffffff", activebackground=c["accent"], activeforeground="#ffffff",
                        bd=0, font=("Segoe UI", 10))
            m.add_command(label="Avançar", command=lambda: act("forward"))
            m.add_command(label="Recarregar a página", command=lambda: act("reload"))
            m.add_separator()
            m.add_command(label="Abrir em janela separada", command=lambda: act("undock"))
            m.add_command(label="Sempre abrir este app separado", command=lambda: act("exclude"))
            m.add_separator()
            m.add_command(label="Fechar o app", command=lambda: act("close"))
            m.tk_popup(btn.winfo_rootx(), btn.winfo_rooty() + btn.winfo_height())

        def build(title, others, height):
            for w in win.winfo_children():
                w.destroy()
            c = self.colors
            win.configure(bg=c["bg"])
            fs = max(9, round(height / (dpi / 96) * 0.30))

            def button(glyph, cmd):
                b = tk.Label(win, text=self.GLYPH[glyph], font=(icon_font, fs + 1), bg=c["bg"], fg=c["fg"], width=3, cursor="hand2")
                b.bind("<Enter>", lambda e: b.configure(bg=c["accent"]))
                b.bind("<Leave>", lambda e: b.configure(bg=c["bg"]))
                b.bind("<Button-1>", lambda e: cmd(b))
                b.pack(side="left", fill="y", padx=(0, 2))
            button("back", lambda b: act("back"))
            button("home", lambda b: act("home"))
            button("more", menu)
            tk.Frame(win, bg="#3a3f4a", width=1).pack(side="left", fill="y", pady=8, padx=(4, 10))
            tk.Label(win, text=title, font=("Segoe UI Semibold", fs), bg=c["bg"], fg=c["fg"]).pack(side="left")
            # ✕ no canto direito: fecha o app encaixado (vermelho ao passar o mouse, como o X do Windows)
            x = tk.Label(win, text=self.GLYPH["close"], font=(icon_font, fs), bg=c["bg"], fg=c["fg"], width=4, cursor="hand2")
            x.bind("<Enter>", lambda e: x.configure(bg="#c42b1c"))
            x.bind("<Leave>", lambda e: x.configure(bg=c["bg"]))
            x.bind("<Button-1>", lambda e: act("close"))
            x.pack(side="right", fill="y")
            if others:
                box = tk.Frame(win, bg=c["bg"])
                box.pack(side="right", fill="y", padx=(0, 8))
                tk.Label(box, text="Abertos:", font=("Segoe UI", fs - 1), bg=c["bg"], fg="#9aa3b2").pack(side="left", padx=(0, 4))
                for key, name in others:
                    short = name if len(name) <= 22 else name[:21] + "…"
                    chip = tk.Label(box, text=short, font=("Segoe UI", fs - 1), bg=c["chip"], fg=c["fg"], padx=10, cursor="hand2")
                    chip.bind("<Enter>", lambda e, w=chip: w.configure(bg=c["accent"]))
                    chip.bind("<Leave>", lambda e, w=chip: w.configure(bg=c["chip"]))
                    chip.bind("<Button-1>", lambda e, k=key: act("show", k))
                    chip.pack(side="left", fill="y", pady=6, padx=3)

        def poll():
            try:
                while True:
                    cmd = self.q.get_nowait()
                    if cmd[0] == "hide":
                        win.withdraw()
                    elif cmd[0] == "show":
                        _, (x, y, w, h), owner, title, others = cmd
                        sig = (title, others, h, tuple(self.colors.values()))
                        if sig != state["sig"]:
                            build(title, others, h)
                            state["sig"] = sig
                        win.geometry(f"{w}x{h}+{x}+{y}")
                        win.deiconify()
                        hw = hwnd_of()
                        u32.SetWindowPos(hw, None, x, y, w, h, SWP_NOACTIVATE)
                        self.dock.restack()          # barrinha por cima do app, app por cima do Spectra
            except queue.Empty:
                pass
            root.after(40, poll)

        root.after(40, poll)
        root.mainloop()


# ===================================================================================== encaixe
class Dock:
    def __init__(self, on_exclude=None):
        self.lock = threading.RLock()
        self.items = {}      # key -> {hwnd, name, aumid, ex, rect, zoomed}
        self.active = None
        self.geom = {"bar": 0, "dpr": 1.0, "iw": 0, "ih": 0}
        self.title_adjust = 0
        self.on_exclude = on_exclude
        self.sp = None             # janela do Spectra
        self.suspended = False     # Spectra minimizado (app escondido junto)
        self.bar = Bar(self) if IS_WIN else None
        self._loop = None

    # ------------------------------------------------------------ janelas
    def _app_id(self, h):
        from .wintaskbar import window_app_id
        try:
            return window_app_id(h)
        except OSError:
            return None

    def spectra_hwnd(self):
        for h in _top_windows():
            if u32.IsWindowVisible(h) and _title(h) == "Spectra" and self._app_id(h) == SPECTRA_ID:
                return h
        return None

    def windows_of(self, aumid):
        """Janelas livres (sem dono) de um app; sem aumid: janelas em modo app do Chrome/Edge/Brave (nunca as de outros
        programas como o Claude desktop, nem as janelas normais do navegador)."""
        out = []
        for h in _top_windows():
            if not u32.IsWindowVisible(h) or u32.GetWindow(h, 4):
                continue
            if aumid:
                if self._app_id(h) == aumid:
                    out.append(h)
            elif (_proc_name(h) in BROWSERS and _title(h) != "Spectra"
                  and not _title(h).endswith(("Google Chrome", "Microsoft Edge", "Brave", "Chromium"))):
                out.append(h)
        return out

    def _page(self, sp):
        """Área da página do Spectra na tela (pixels reais), sem a barra de título dele."""
        g = self.geom
        cl, ct, cr, cb = _client(sp)
        dpr = g["dpr"] or 1.0
        if not g["ih"]:     # sem a medida da página: desconta a barra de título do Chrome (26 px lógicos maximizada, 32 + borda restaurada)
            s = (u32.GetDpiForWindow(sp) or 96) / 96
            ct += round(26 * s) if u32.IsZoomed(sp) else round(TITLE_DIP * s) + 1
        vw = round(g["iw"] * dpr) if g["iw"] else cr - cl
        vh = round(g["ih"] * dpr) if g["ih"] else cb - ct
        left = cl + max(0, (cr - cl - vw) // 2)
        top = max(ct, cb - vh) + round(g["bar"] * dpr)
        return left, top, left + min(vw, cr - cl), cb

    def _place(self, key, sp):
        """Põe o app sobre a página do Spectra (barra de título do app no topo da página) e a barrinha por cima dela."""
        it = self.items[key]
        h = it["hwnd"]
        x0, y0, x1, y1 = self._page(sp)
        if x1 - x0 < 80 or y1 - y0 < 80:
            return
        if u32.IsZoomed(h) or u32.IsIconic(h):
            u32.ShowWindow(h, SW_RESTORE)
        wl, wt, wr, wb = _rect(h)
        el, et, er, eb = _ext(h)
        bl, br, bt, bb = el - wl, wr - er, et - wt, wb - eb       # bordas invisíveis (de redimensionar)
        u32.SetWindowPos(h, 0, x0 - bl, y0 - bt, (x1 - x0) + bl + br, (y1 - y0) + bt + bb,
                         SWP_NOZORDER | SWP_NOACTIVATE | SWP_FRAMECHANGED)
        dpi = u32.GetDpiForWindow(h) or 96
        th = round(TITLE_DIP * dpi / 96) + 1 + self.title_adjust   # barra de título do app (+ borda de 1 px)
        others = [(k, x["name"]) for k, x in self.items.items() if k != key]
        if self.bar:
            self.bar.show((x0, y0, x1 - x0, th), h, it["name"], others)

    # ------------------------------------------------------------ ações
    def open(self, key, name, aumid, launch, timeout=10):
        """Abre (ou mostra) o app encaixado. `launch` abre o app do jeito normal. Devolve True se encaixou.
        aumid vazio (atalho de site aberto com --app=): encaixa a janela nova que aparecer."""
        if not IS_WIN:
            return False
        _dpi_aware()
        sp = self.spectra_hwnd()
        if not sp:
            return False
        with self.lock:
            it = self.items.get(key)
            if it and u32.IsWindow(it["hwnd"]):
                self._show(key, sp)
                return True
            self.items.pop(key, None)
        before = set(self.windows_of(aumid))
        taken = {it["hwnd"] for it in self.items.values()}
        words = [w for w in name.lower().replace("-", " ").split() if len(w) > 2][:2]
        launch()
        h, t0 = None, time.time()
        while time.time() - t0 < timeout:
            now = [x for x in self.windows_of(aumid) if x not in taken]
            new = [x for x in now if x not in before]
            if aumid:
                # só a janela que o Spectra abriu agora: uma janela do mesmo app que você abriu pela barra de tarefas
                # continua sendo sua (se o app só trouxer a janela já aberta para a frente, ela não é encaixada)
                if new:
                    h = new[0]
                    break
            else:
                # atalho de site: a janela nova cujo título tem o nome do app (ex.: "YouTube"); se nenhuma bater em 4 s,
                # aceita a única janela nova (evita pegar outro app aberto ao mesmo tempo)
                hit = [x for x in new if any(w in _title(x).lower() for w in words)]
                if hit or (len(new) == 1 and time.time() - t0 > 4):
                    h = (hit or new)[0]
                    break
            time.sleep(0.25)
        if not h:
            return False
        time.sleep(0.35)      # deixa o Chrome terminar de desenhar a janela
        with self.lock:
            self.items[key] = {"hwnd": h, "name": name, "aumid": aumid, "ex": u32.GetWindowLongPtrW(h, GWL_EXSTYLE),
                               "rect": _rect(h), "zoomed": bool(u32.IsZoomed(h))}
            self._show(key, sp)
        self._ensure_loop()
        return True

    # ------------------------------------------------------------ ordem das janelas (sem prender nenhuma)
    def restack(self):
        """Barrinha por cima do app e app por cima do Spectra. Quando outro programa vai para a frente, a barrinha
        deixa de ficar por cima de tudo e fica logo acima do app."""
        with self.lock:
            it = self.items.get(self.active)
            sp, b = self.sp, (self.bar.hwnd if self.bar else None)
            if not it or not sp or not b or self.suspended:
                return
            h = it["hwnd"]
            flags = SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE
            fg = u32.GetForegroundWindow()
            if fg in (sp, h, b):
                u32.SetWindowPos(sp, h, 0, 0, 0, 0, flags)               # Spectra logo abaixo do app
                u32.SetWindowPos(b, HWND_TOPMOST, 0, 0, 0, 0, flags)     # barrinha sempre visível
            else:
                u32.SetWindowPos(b, HWND_NOTOPMOST, 0, 0, 0, 0, flags)
                prev = u32.GetWindow(h, 3)                               # janela logo acima do app
                u32.SetWindowPos(b, prev if prev and prev != b else None, 0, 0, 0, 0, flags)

    def _on_winevent(self, event, hwnd, id_obj):
        if not self.active or not hwnd:
            return
        sp = self.sp
        if event == EV_FOREGROUND:
            self.restack()
        elif hwnd == sp and event == EV_MIN_START:
            self._suspend()
        elif hwnd == sp and event == EV_MIN_END:
            self._resume()
        elif hwnd == sp and event == EV_LOCATION and id_obj == 0 and not self.suspended:
            with self.lock:
                if self.active and not u32.IsIconic(sp):
                    self._place(self.active, sp)     # Spectra mudou de lugar ou de tamanho: o app vai junto

    def _suspend(self):
        """Spectra minimizado: o app e a barrinha somem junto (continuam abertos)."""
        with self.lock:
            it = self.items.get(self.active)
            if it and not self.suspended:
                self.suspended = True
                u32.ShowWindow(it["hwnd"], SW_HIDE)
                if self.bar:
                    self.bar.hide()

    def _resume(self):
        with self.lock:
            if self.suspended:
                self.suspended = False
                it = self.items.get(self.active)
                if it and self.sp and u32.IsWindow(it["hwnd"]):
                    self._place(self.active, self.sp)
                    u32.ShowWindow(it["hwnd"], SW_SHOWNOACTIVATE)

    def _show(self, key, sp):
        for k, it in self.items.items():
            if k != key and u32.IsWindowVisible(it["hwnd"]):
                u32.ShowWindow(it["hwnd"], SW_HIDE)
        h = self.items[key]["hwnd"]
        self.active, self.sp, self.suspended = key, sp, False
        self._place(key, sp)
        u32.ShowWindow(h, SW_SHOW)
        _foreground(h)

    def _hide_active(self):
        it = self.items.get(self.active)
        if it and u32.IsWindow(it["hwnd"]):
            u32.ShowWindow(it["hwnd"], SW_HIDE)
        if self.bar:
            self.bar.hide()
        self.active = None

    def action(self, act, key=None):
        if not IS_WIN:
            return
        _dpi_aware()
        with self.lock:
            key = key or self.active
            it = self.items.get(key)
            if act == "home":
                self._hide_active()
                sp = self.spectra_hwnd()
                if sp:
                    _foreground(sp)
                return
            if not it or not u32.IsWindow(it["hwnd"]):
                self.items.pop(key, None)
                if self.active == key:
                    self._hide_active()
                return
            h = it["hwnd"]
            if act in APPCMD:
                u32.PostMessageW(h, WM_APPCOMMAND, h, APPCMD[act] << 16)
                _foreground(h)
            elif act == "show":
                sp = self.spectra_hwnd()
                if sp:
                    self._show(key, sp)
            elif act == "close":
                self._release(key)
                u32.PostMessageW(h, WM_CLOSE, 0, 0)
            elif act == "undock":
                self._release(key, restore=True)
            elif act == "exclude":
                if self.on_exclude:
                    try:
                        self.on_exclude(key)
                    except Exception:  # noqa: BLE001
                        pass
                self._release(key, restore=True)

    def _release(self, key, restore=False, front=True):
        """Solta o app: tira o dono e devolve o tamanho de antes.
        front=False (Spectra fechando): o app vai para a barra de tarefas minimizado, sem pular na frente."""
        it = self.items.pop(key, None)
        if self.active == key:
            self.active = None
            if self.bar:
                self.bar.hide()
        if not it or not u32.IsWindow(it["hwnd"]):
            return
        h = it["hwnd"]
        u32.ShowWindow(h, SW_HIDE)
        u32.SetWindowRgn(h, None, True)          # versões antigas recortavam a barra de título
        u32.SetWindowLongPtrW(h, GWLP_HWNDPARENT, 0)
        u32.SetWindowLongPtrW(h, GWL_EXSTYLE, it["ex"])
        if restore:
            l, t, r, b = it["rect"]
            u32.SetWindowPos(h, 0, l, t, r - l, b - t, SWP_NOZORDER | SWP_NOACTIVATE | SWP_FRAMECHANGED)
            if front:
                u32.ShowWindow(h, 3 if it.get("zoomed") else SW_SHOW)
                _foreground(h)
            else:
                u32.ShowWindow(h, SW_SHOWMINNOACTIVE)   # fica na barra de tarefas, sem roubar a tela

    def release_all(self):
        """Ao fechar o Spectra: devolve todos os apps como janelas normais, minimizadas (nenhum é fechado) e para de
        acompanhar o Spectra. Depois disso o Spectra não mexe em janela nenhuma até você abrir um app por ele de novo."""
        if not IS_WIN:
            return
        _dpi_aware()
        with self.lock:
            for k in list(self.items):
                self._release(k, restore=True, front=False)
            self.active = None
            if self.bar:
                self.bar.hide()

    def close_spectra_window(self):
        if not IS_WIN:
            return
        _dpi_aware()
        sp = self.spectra_hwnd()
        if sp:
            u32.PostMessageW(sp, WM_CLOSE, 0, 0)

    def set_geom(self, g):
        with self.lock:
            for k in ("dpr", "iw", "ih"):
                if k in g:
                    try:
                        self.geom[k] = float(g[k])
                    except (TypeError, ValueError):
                        pass

    def set_colors(self, accent=None, bg=None):
        if self.bar:
            self.bar.set_colors(accent=accent, bg=bg)

    def state(self):
        with self.lock:
            return {"active": self.active, "suspended": self.suspended, "spectra": self.sp or 0,
                    "bar": (self.bar.hwnd or 0) if self.bar else 0,
                    "items": [{"key": k, "name": it["name"], "hwnd": it["hwnd"],
                               "visible": bool(u32.IsWindowVisible(it["hwnd"])) if IS_WIN else False}
                              for k, it in self.items.items()]}

    # ------------------------------------------------------------ acompanha o Spectra
    def _ensure_loop(self):
        if self._loop and self._loop.is_alive():
            return
        self._loop = threading.Thread(target=self._follow, name="windock", daemon=True)
        self._loop.start()

    def _follow(self):
        _dpi_aware()
        last = None
        while True:
            time.sleep(0.25)
            try:
                with self.lock:
                    if not self.items:
                        last = None
                        continue
                    for k in [k for k, it in self.items.items() if not u32.IsWindow(it["hwnd"])]:
                        self.items.pop(k, None)          # fechado pelo próprio app (Alt+F4, sair do site)
                        if self.active == k:
                            self._hide_active()
                    sp = self.spectra_hwnd() if not last or not u32.IsWindow(last[0]) else last[0]
                    if not sp or not u32.IsWindowVisible(sp):
                        for k in list(self.items):       # Spectra fechou: solta os apps (minimizados) e para
                            self._release(k, restore=True, front=False)
                        if self.bar:
                            self.bar.hide()
                        last = None
                        continue
                    self.sp = sp
                    if u32.IsIconic(sp):
                        self._suspend()                  # Spectra minimizado: app e barrinha somem junto
                        last = (sp, None)
                        continue
                    if self.suspended:
                        self._resume()
                    if not self.active:
                        last = (sp, None)
                        continue
                    sig = (sp, _client(sp), tuple(self.geom.values()), self.active, len(self.items))
                    if sig != last:
                        it = self.items.get(self.active)
                        if it and u32.IsWindowVisible(it["hwnd"]):
                            self._place(self.active, sp)
                        last = sig
            except Exception:  # noqa: BLE001
                time.sleep(1)
