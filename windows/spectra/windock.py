"""Apps do Chrome/Edge "dentro" do Spectra (janela encaixada).

Os sites não deixam abrir em frame (e perderiam o login), então o app abre na janela real dele e o
Spectra a encaixa na própria área: sem a barra de título do Chrome (recortada por uma região),
logo abaixo da barra do Spectra (Voltar, Início, Opções) e presa à janela do Spectra (dona da janela),
assim fica sempre por cima dele, some da barra de tarefas e acompanha se o Spectra mover ou mudar de
tamanho. Início esconde o app (continua aberto); abrir de novo mostra na hora. Só Windows.
"""
import ctypes
import os
import threading
import time
from ctypes import wintypes

IS_WIN = os.name == "nt"
SPECTRA_ID = "HeitorCampos.Spectra"
GWL_EXSTYLE, GWLP_HWNDPARENT = -20, -8
WS_EX_APPWINDOW = 0x40000
SW_HIDE, SW_SHOW, SW_RESTORE, SW_SHOWNA = 0, 5, 9, 8
SWP_NOZORDER, SWP_NOACTIVATE, SWP_SHOWWINDOW, SWP_FRAMECHANGED = 0x4, 0x10, 0x40, 0x20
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
    """Janelas de primeiro nível do Chrome/Edge (classe Chrome_WidgetWin_1), visíveis ou não."""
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


def _has_region(h):
    gdi = ctypes.windll.gdi32
    r = gdi.CreateRectRgn(0, 0, 0, 0)
    t = u32.GetWindowRgn(h, r)
    gdi.DeleteObject(r)
    return t > 1      # 2 = retângulo, 3 = complexa; 0/1 = sem recorte


class Dock:
    def __init__(self):
        self.lock = threading.RLock()
        self.items = {}      # key -> {hwnd, name, aumid, ex, rect}
        self.active = None
        self.geom = {"bar": 56, "dpr": 1.0, "iw": 0, "ih": 0}
        self.title_adjust = 0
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
        return [h for h in _top_windows() if u32.IsWindowVisible(h) and not u32.GetWindow(h, 4) and self._app_id(h) == aumid]

    def _target(self, sp):
        """Retângulo (tela, pixels reais) onde o conteúdo do app deve ficar: a página do Spectra abaixo da barra."""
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

    def _place(self, h, sp):
        x0, y0, x1, y1 = self._target(sp)
        if x1 - x0 < 50 or y1 - y0 < 50:
            return
        if u32.IsZoomed(h) or u32.IsIconic(h):
            u32.ShowWindow(h, SW_RESTORE)
        # bordas invisíveis (redimensionar) e a borda visível de 1 px do Chrome
        wl, wt, wr, wb = _rect(h)
        el, et, er, eb = _ext(h)
        bl, br, bb = (el - wl) + 1, (wr - er) + 1, (wb - eb) + 1
        dpi = u32.GetDpiForWindow(h) or 96
        bt = (et - wt) + round(TITLE_DIP * dpi / 96) + 1 + self.title_adjust
        w, hh = x1 - x0, y1 - y0
        flags = SWP_NOACTIVATE | SWP_FRAMECHANGED
        u32.SetWindowPos(h, 0, x0 - bl, y0 - bt, w + bl + br, hh + bt + bb, flags | SWP_NOZORDER)
        rgn = ctypes.windll.gdi32.CreateRectRgn(bl, bt, bl + w, bt + hh)
        u32.SetWindowRgn(h, rgn, True)      # o Windows passa a ser dono da região

    # ------------------------------------------------------------ ações
    def open(self, key, name, aumid, launch, timeout=15):
        """Abre (ou mostra) o app encaixado. `launch` abre o app do jeito normal. Devolve True se encaixou."""
        if not IS_WIN or not aumid:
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
        launch()
        h, t0 = None, time.time()
        while time.time() - t0 < timeout:
            now = self.windows_of(aumid)
            new = [x for x in now if x not in before]
            if new or (now and time.time() - t0 > 1.5):
                h = (new or now)[0]
                break
            time.sleep(0.25)
        if not h:
            return False
        time.sleep(0.35)      # deixa o Chrome terminar de desenhar a janela
        with self.lock:
            ex = u32.GetWindowLongPtrW(h, GWL_EXSTYLE)
            self.items[key] = {"hwnd": h, "name": name, "aumid": aumid, "ex": ex, "rect": _rect(h), "zoomed": bool(u32.IsZoomed(h))}
            u32.ShowWindow(h, SW_HIDE)
            u32.SetWindowLongPtrW(h, GWL_EXSTYLE, ex & ~WS_EX_APPWINDOW)   # fora da barra de tarefas
            u32.SetWindowLongPtrW(h, GWLP_HWNDPARENT, sp)                   # sempre por cima do Spectra
            self._show(key, sp)
        self._ensure_loop()
        return True

    def _show(self, key, sp):
        for k, it in self.items.items():
            if k != key and u32.IsWindowVisible(it["hwnd"]):
                u32.ShowWindow(it["hwnd"], SW_HIDE)
        h = self.items[key]["hwnd"]
        self.active = key
        self._place(h, sp)
        u32.ShowWindow(h, SW_SHOW)
        u32.SetForegroundWindow(h)

    def action(self, act, key=None):
        if not IS_WIN:
            return
        _dpi_aware()
        with self.lock:
            key = key or self.active
            it = self.items.get(key)
            if act == "home":
                if it:
                    u32.ShowWindow(it["hwnd"], SW_HIDE)
                self.active = None
                sp = self.spectra_hwnd()
                if sp:
                    u32.SetForegroundWindow(sp)
                return
            if not it or not u32.IsWindow(it["hwnd"]):
                self.items.pop(key, None)
                if self.active == key:
                    self.active = None
                return
            h = it["hwnd"]
            if act in APPCMD:
                u32.PostMessageW(h, WM_APPCOMMAND, h, APPCMD[act] << 16)
                u32.SetForegroundWindow(h)
            elif act == "show":
                sp = self.spectra_hwnd()
                if sp:
                    self._show(key, sp)
            elif act == "peek":           # esconde por um instante (menu do Spectra por cima)
                u32.ShowWindow(h, SW_HIDE)
            elif act == "close":
                self._release(key)
                u32.PostMessageW(h, WM_CLOSE, 0, 0)
            elif act == "undock":
                self._release(key, restore=True)

    def _release(self, key, restore=False):
        it = self.items.pop(key, None)
        if self.active == key:
            self.active = None
        if not it or not u32.IsWindow(it["hwnd"]):
            return
        h = it["hwnd"]
        u32.ShowWindow(h, SW_HIDE)
        u32.SetWindowRgn(h, None, True)
        u32.SetWindowLongPtrW(h, GWLP_HWNDPARENT, 0)
        u32.SetWindowLongPtrW(h, GWL_EXSTYLE, it["ex"])
        if restore:
            l, t, r, b = it["rect"]
            u32.SetWindowPos(h, 0, l, t, r - l, b - t, SWP_NOZORDER | SWP_FRAMECHANGED)
            u32.ShowWindow(h, 3 if it.get("zoomed") else SW_SHOW)
            u32.SetForegroundWindow(h)

    def release_all(self):
        """Ao fechar o Spectra: devolve os apps como janelas normais (sem fechar nenhum)."""
        if not IS_WIN:
            return
        _dpi_aware()
        with self.lock:
            for k in list(self.items):
                self._release(k, restore=True)

    def set_geom(self, g):
        with self.lock:
            for k in ("bar", "dpr", "iw", "ih"):
                if k in g:
                    try:
                        self.geom[k] = float(g[k])
                    except (TypeError, ValueError):
                        pass

    def state(self):
        with self.lock:
            return {"active": self.active,
                    "items": [{"key": k, "name": it["name"]} for k, it in self.items.items()]}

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
                            self.active = None
                    sp = self.spectra_hwnd() if not last or not u32.IsWindow(last[0]) else last[0]
                    if not sp:
                        for k in list(self.items):       # Spectra fechou sem avisar: devolve os apps
                            self._release(k, restore=True)
                        last = None
                        continue
                    if u32.IsIconic(sp) or not self.active:
                        last = (sp, None)
                        continue
                    sig = (sp, _client(sp), tuple(self.geom.values()), self.active)
                    it = self.items.get(self.active)
                    # o Chrome às vezes desfaz o recorte (ex.: ao ativar a janela): aí encaixa de novo
                    lost = bool(it) and u32.IsWindowVisible(it["hwnd"]) and not _has_region(it["hwnd"])
                    if sig != last or lost:
                        if it and u32.IsWindowVisible(it["hwnd"]):
                            self._place(it["hwnd"], sp)
                        last = sig
            except Exception:  # noqa: BLE001
                time.sleep(1)
