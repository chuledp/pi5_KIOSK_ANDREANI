#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
VLC / MPV AutoPlay Studio (Sync & OSC Edition)
Herramienta visual para configurar reproducción automática y sincronización por red / OSC para instalaciones artísticas.
Diseñado para Raspberry Pi 5 y Raspberry Pi OS (Debian Bookworm).
"""

import os
import sys
import shutil
import subprocess
import time
import webbrowser
import tkinter as tk
from tkinter import ttk, filedialog, messagebox
from typing import Optional, Dict, Any

from core.profile_manager import ProfileManager, DEFAULT_OSC_MAPPINGS
from core.autostart import AutostartManager, build_vlc_command
from core.dual_display import detect_hdmi_outputs, enable_dual_hdmi_mirror
from core.sync_runner import SyncDaemon
from core.osc_receiver import OSCReceiver
from core.web_control.discovery import get_local_ip
from core.web_control import start_web_control, WebControlServer
from core.kiosk_guardian import (
    get_system_hardening_status,
    enable_phase_cut_protection,
    disable_phase_cut_protection,
    apply_projector_handshake_fix,
)
try:
    from core.scarlett_mixer import (
        detect_scarlett_card,
        configure_scarlett_8i6_hardware,
        apply_scarlett_mix_levels,
        launch_scarlett_gui,
    )
    HAS_SCARLETT_GUI = True
except ImportError:
    HAS_SCARLETT_GUI = False

# Paleta de colores Dark Theme Profesional
THEME = {
    "bg": "#12141a",
    "surface": "#1a1d24",
    "card": "#242832",
    "card_border": "#353a47",
    "primary": "#3b82f6",
    "primary_hover": "#2563eb",
    "success": "#10b981",
    "success_hover": "#059669",
    "danger": "#ef4444",
    "danger_hover": "#dc2626",
    "purple": "#8b5cf6",
    "teal": "#14b8a6",
    "amber": "#f59e0b",
    "text": "#f9fafb",
    "text_muted": "#9ca3af",
    "text_dim": "#6b7280"
}

def detect_binaries():
    return {
        "mpv": bool(shutil.which("mpv")),
        "vlc": bool(shutil.which("vlc") or shutil.which("cvlc") or os.path.exists("/Applications/VLC.app/Contents/MacOS/VLC"))
    }

class VLCAutoPlayApp(tk.Tk):
    def __init__(self):
        super().__init__()

        self.title("AutoPlay Studio • Pi 5 + Focusrite Scarlett 8i6 (6 Salidas & OSC)")
        self.geometry("1040x830")
        self.minsize(940, 740)
        self.configure(bg=THEME["bg"])

        # Inicializar managers
        self.profile_mgr = ProfileManager()
        self.autostart_mgr = AutostartManager()
        self.local_ip = get_local_ip()
        
        self.current_profile_id: Optional[str] = None
        self.active_daemon: Optional[SyncDaemon] = None
        self.live_monitor_receiver: Optional[OSCReceiver] = None
        self.web_server: Optional[WebControlServer] = None

        self._init_styles()
        self._build_header()
        self._build_main_layout()
        self._build_osc_monitor()
        self._build_footer()

        # Cargar perfiles iniciales
        self.reload_profiles_list()
        
        active_prof = self.profile_mgr.get_active_profile()
        if active_prof:
            self.select_profile(active_prof["id"])
            if active_prof.get("dual_hdmi_enabled", True):
                enable_dual_hdmi_mirror(active_prof)

        self.update_autostart_badge()
        self.update_guardian_status()
        self._start_live_osc_listener()
        self._start_or_restart_web_control()

        self.protocol("WM_DELETE_WINDOW", self.on_close)

    def _init_styles(self):
        style = ttk.Style(self)
        style.theme_use("clam")

        style.configure(".", background=THEME["bg"], foreground=THEME["text"], font=("Helvetica", 10))
        style.configure("Surface.TFrame", background=THEME["surface"])
        style.configure("Card.TFrame", background=THEME["card"], relief="flat")
        
        style.configure("Title.TLabel", font=("Helvetica", 17, "bold"), foreground=THEME["text"], background=THEME["surface"])
        style.configure("Subtitle.TLabel", font=("Helvetica", 9), foreground=THEME["text_muted"], background=THEME["surface"])
        style.configure("CardTitle.TLabel", font=("Helvetica", 11, "bold"), foreground=THEME["text"], background=THEME["card"])
        style.configure("CardText.TLabel", font=("Helvetica", 9), foreground=THEME["text_muted"], background=THEME["card"])
        style.configure("CardTextDim.TLabel", font=("Helvetica", 8, "italic"), foreground=THEME["text_dim"], background=THEME["card"])
        
        style.configure("Card.TCheckbutton", background=THEME["card"], foreground=THEME["text"], font=("Helvetica", 10))
        style.map("Card.TCheckbutton", background=[('active', THEME["card"])], foreground=[('active', THEME["primary"])])

        style.configure("Card.TRadiobutton", background=THEME["card"], foreground=THEME["text"], font=("Helvetica", 10))
        style.map("Card.TRadiobutton", background=[('active', THEME["card"])], foreground=[('active', THEME["primary"])])

        style.configure("Horizontal.TScale", background=THEME["card"], troughcolor=THEME["surface"])

    def _build_header(self):
        header_frame = tk.Frame(self, bg=THEME["surface"], padx=20, pady=12, relief="ridge", bd=1)
        header_frame.pack(fill=tk.X, side=tk.TOP)

        title_box = tk.Frame(header_frame, bg=THEME["surface"])
        title_box.pack(side=tk.LEFT)

        lbl_title = ttk.Label(title_box, text="🎬 AutoPlay Studio • Dual Optoma HDMI + Sync & OSC", style="Title.TLabel")
        lbl_title.pack(anchor="w")

        lbl_sub = ttk.Label(
            title_box,
            text="Kiosk con Doble Salida HDMI Espejada (HDMI 1 + HDMI 2) + Sincronización por Red y Cues OSC",
            style="Subtitle.TLabel"
        )
        lbl_sub.pack(anchor="w", pady=(2, 0))

        # Badge de estado de arranque
        self.badge_frame = tk.Frame(header_frame, bg=THEME["card"], padx=14, pady=6, bd=1, relief="solid")
        self.badge_frame.pack(side=tk.RIGHT)

        self.lbl_badge_dot = tk.Label(self.badge_frame, text="●", font=("Helvetica", 14), bg=THEME["card"], fg=THEME["danger"])
        self.lbl_badge_dot.pack(side=tk.LEFT, padx=(0, 6))

        self.lbl_badge_text = tk.Label(
            self.badge_frame,
            text="Arranque Inactivo",
            font=("Helvetica", 10, "bold"),
            bg=THEME["card"],
            fg=THEME["text"]
        )
        self.lbl_badge_text.pack(side=tk.LEFT)

        # Badge destacado de IP Local para conectar la Tablet Samsung
        self.ip_badge_frame = tk.Frame(header_frame, bg=THEME["card"], padx=12, pady=6, bd=1, relief="solid")
        self.ip_badge_frame.pack(side=tk.RIGHT, padx=(0, 10))

        self.lbl_header_ip = tk.Label(
            self.ip_badge_frame,
            text=f"🌐 IP: {self.local_ip}",
            font=("Helvetica", 10, "bold"),
            bg=THEME["card"],
            fg=THEME["primary"]
        )
        self.lbl_header_ip.pack(side=tk.LEFT)

    def _build_main_layout(self):
        local_ip = self.local_ip
        container = tk.Frame(self, bg=THEME["bg"], padx=14, pady=10)
        container.pack(fill=tk.BOTH, expand=True)

        # ========================================================
        # COLUMNA IZQUIERDA: Perfiles
        # ========================================================
        left_col = tk.Frame(container, bg=THEME["surface"], width=250, padx=12, pady=12, bd=1, relief="ridge")
        left_col.pack(side=tk.LEFT, fill=tk.Y, padx=(0, 10))
        left_col.pack_propagate(False)

        lbl_prof = tk.Label(
            left_col,
            text="PERFILES DE OBRA",
            font=("Helvetica", 10, "bold"),
            bg=THEME["surface"],
            fg=THEME["text_muted"]
        )
        lbl_prof.pack(anchor="w", pady=(0, 6))

        list_frame = tk.Frame(left_col, bg=THEME["card"])
        list_frame.pack(fill=tk.BOTH, expand=True)

        self.profile_listbox = tk.Listbox(
            list_frame,
            bg=THEME["card"],
            fg=THEME["text"],
            selectbackground=THEME["primary"],
            selectforeground="#ffffff",
            bd=0,
            highlightthickness=0,
            font=("Helvetica", 10),
            activestyle="none"
        )
        self.profile_listbox.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        self.profile_listbox.bind("<<ListboxSelect>>", self.on_profile_selected)

        scrollbar = tk.Scrollbar(list_frame, orient="vertical", command=self.profile_listbox.yview, bg=THEME["surface"])
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
        self.profile_listbox.config(yscrollcommand=scrollbar.set)

        btn_box = tk.Frame(left_col, bg=THEME["surface"])
        btn_box.pack(fill=tk.X, pady=(8, 0))

        btn_new = tk.Button(
            btn_box,
            text="+ Nuevo",
            command=self.action_new_profile,
            bg=THEME["primary"],
            fg="#ffffff",
            relief="flat",
            font=("Helvetica", 9, "bold"),
            cursor="hand2"
        )
        btn_new.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 2))

        btn_dup = tk.Button(
            btn_box,
            text="Duplicar",
            command=self.action_duplicate_profile,
            bg=THEME["card"],
            fg=THEME["text"],
            relief="flat",
            font=("Helvetica", 9),
            cursor="hand2"
        )
        btn_dup.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=2)

        btn_del = tk.Button(
            btn_box,
            text="Eliminar",
            command=self.action_delete_profile,
            bg=THEME["card"],
            fg=THEME["danger"],
            relief="flat",
            font=("Helvetica", 9),
            cursor="hand2"
        )
        btn_del.pack(side=tk.RIGHT, fill=tk.X, expand=True, padx=(2, 0))

        # ========================================================
        # COLUMNA DERECHA: Configuración con Pestañas/Tarjetas
        # ========================================================
        right_col = tk.Frame(container, bg=THEME["bg"])
        right_col.pack(side=tk.RIGHT, fill=tk.BOTH, expand=True)

        # Tarjeta 1: Header Perfil
        card_header = tk.Frame(right_col, bg=THEME["surface"], padx=14, pady=8, bd=1, relief="ridge")
        card_header.pack(fill=tk.X, pady=(0, 8))

        tk.Label(
            card_header,
            text="Nombre:",
            bg=THEME["surface"],
            fg=THEME["text_muted"],
            font=("Helvetica", 10, "bold")
        ).pack(side=tk.LEFT, padx=(0, 8))

        self.entry_prof_name = tk.Entry(
            card_header,
            bg=THEME["card"],
            fg=THEME["text"],
            insertbackground="#ffffff",
            bd=1,
            relief="solid",
            font=("Helvetica", 11)
        )
        self.entry_prof_name.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 8))
        self.entry_prof_name.bind("<FocusOut>", self.on_name_change)
        self.entry_prof_name.bind("<Return>", self.on_name_change)

        # Tarjeta 2: Archivo a reproducir
        card_file = tk.Frame(right_col, bg=THEME["card"], padx=14, pady=10, bd=1, relief="ridge")
        card_file.pack(fill=tk.X, pady=(0, 8))

        ttk.Label(card_file, text="1. Archivo o Carpeta de Medios", style="CardTitle.TLabel").pack(anchor="w")

        file_row = tk.Frame(card_file, bg=THEME["card"])
        file_row.pack(fill=tk.X, pady=(6, 0))

        self.entry_file_path = tk.Entry(
            file_row,
            bg=THEME["surface"],
            fg=THEME["text"],
            insertbackground="#ffffff",
            bd=1,
            relief="solid",
            font=("Helvetica", 10)
        )
        self.entry_file_path.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 8))
        self.entry_file_path.bind("<FocusOut>", self.save_current_settings)

        btn_browse_file = tk.Button(
            file_row,
            text="Elegir Archivo...",
            command=self.browse_file,
            bg=THEME["primary"],
            fg="#ffffff",
            relief="flat",
            font=("Helvetica", 9, "bold"),
            cursor="hand2",
            padx=8
        )
        btn_browse_file.pack(side=tk.LEFT, padx=(0, 4))

        btn_browse_dir = tk.Button(
            file_row,
            text="Elegir Carpeta...",
            command=self.browse_directory,
            bg=THEME["card_border"],
            fg=THEME["text"],
            relief="flat",
            font=("Helvetica", 9),
            cursor="hand2",
            padx=8
        )
        btn_browse_dir.pack(side=tk.LEFT)

        # Tarjeta 3: Configuración de Red y OSC
        card_net = tk.Frame(right_col, bg=THEME["card"], padx=14, pady=10, bd=1, relief="ridge")
        card_net.pack(fill=tk.X, pady=(0, 8))

        row_net_top = tk.Frame(card_net, bg=THEME["card"])
        row_net_top.pack(fill=tk.X)

        ttk.Label(row_net_top, text="2. Rol en Red & Sincronización OSC", style="CardTitle.TLabel").pack(side=tk.LEFT)

        btn_mappings = tk.Button(
            row_net_top,
            text="⚙ Mapear Rutas OSC...",
            command=self.open_osc_mappings_dialog,
            bg=THEME["card_border"],
            fg=THEME["text"],
            relief="flat",
            font=("Helvetica", 8, "bold"),
            cursor="hand2",
            padx=8
        )
        btn_mappings.pack(side=tk.RIGHT)

        # Variables de Red
        self.var_network_role = tk.StringVar(value="follower")
        self.var_osc_port = tk.IntVar(value=9000)
        self.var_broadcast_ip = tk.StringVar(value="255.255.255.255")
        self.var_engine = tk.StringVar(value="mpv")
        self.var_hwdec_mode = tk.StringVar(value="drm-copy")

        # Banner informativo destacado de IP Local y Acceso Tablet
        net_info_box = tk.Frame(card_net, bg=THEME["surface"], padx=10, pady=6)
        net_info_box.pack(fill=tk.X, pady=(4, 6))

        self.lbl_net_ip_info = tk.Label(
            net_info_box,
            text=f"📍 IP de esta Pi: {local_ip}  |  📱 Panel Tablet: http://{local_ip}:8080 (PIN: 1234)",
            bg=THEME["surface"],
            fg=THEME["success"],
            font=("Helvetica", 9, "bold")
        )
        self.lbl_net_ip_info.pack(side=tk.LEFT)

        roles_row = tk.Frame(card_net, bg=THEME["card"])
        roles_row.pack(fill=tk.X, pady=(4, 4))

        rb1 = ttk.Radiobutton(
            roles_row,
            text="📻 Receptor OSC (Follower)",
            variable=self.var_network_role,
            value="follower",
            command=self.on_role_change,
            style="Card.TRadiobutton"
        )
        rb1.pack(side=tk.LEFT, padx=(0, 16))

        rb2 = ttk.Radiobutton(
            roles_row,
            text="📡 Emisor (Master Pi)",
            variable=self.var_network_role,
            value="master",
            command=self.on_role_change,
            style="Card.TRadiobutton"
        )
        rb2.pack(side=tk.LEFT, padx=(0, 16))

        rb3 = ttk.Radiobutton(
            roles_row,
            text="🔌 Autónomo (Sin red)",
            variable=self.var_network_role,
            value="standalone",
            command=self.on_role_change,
            style="Card.TRadiobutton"
        )
        rb3.pack(side=tk.LEFT)

        # Campos de puerto y broadcast
        net_fields_row = tk.Frame(card_net, bg=THEME["card"])
        net_fields_row.pack(fill=tk.X, pady=(4, 0))

        tk.Label(net_fields_row, text="Puerto UDP OSC:", bg=THEME["card"], fg=THEME["text_muted"], font=("Helvetica", 9)).pack(side=tk.LEFT, padx=(0, 4))
        self.entry_port = tk.Entry(net_fields_row, width=8, bg=THEME["surface"], fg=THEME["text"], bd=1, relief="solid")
        self.entry_port.pack(side=tk.LEFT, padx=(0, 16))
        self.entry_port.bind("<FocusOut>", self.save_current_settings)

        self.lbl_bcast = tk.Label(net_fields_row, text="IP Broadcast:", bg=THEME["card"], fg=THEME["text_muted"], font=("Helvetica", 9))
        self.lbl_bcast.pack(side=tk.LEFT, padx=(0, 4))
        self.entry_bcast = tk.Entry(net_fields_row, width=16, bg=THEME["surface"], fg=THEME["text"], bd=1, relief="solid")
        self.entry_bcast.pack(side=tk.LEFT, padx=(0, 16))
        self.entry_bcast.bind("<FocusOut>", self.save_current_settings)

        tk.Label(net_fields_row, text="Motor:", bg=THEME["card"], fg=THEME["text_muted"], font=("Helvetica", 9)).pack(side=tk.LEFT, padx=(0, 4))
        self.combo_engine = ttk.Combobox(net_fields_row, values=["mpv", "vlc"], width=6, state="readonly", textvariable=self.var_engine)
        self.combo_engine.pack(side=tk.LEFT, padx=(0, 14))
        self.combo_engine.bind("<<ComboboxSelected>>", self.save_current_settings)

        tk.Label(net_fields_row, text="H.265 HW:", bg=THEME["card"], fg=THEME["text_muted"], font=("Helvetica", 9)).pack(side=tk.LEFT, padx=(0, 4))
        self.combo_hwdec = ttk.Combobox(
            net_fields_row,
            values=["drm-copy", "no", "drm", "auto-safe"],
            width=10,
            state="readonly",
            textvariable=self.var_hwdec_mode
        )
        self.combo_hwdec.pack(side=tk.LEFT)
        self.combo_hwdec.bind("<<ComboboxSelected>>", self.save_current_settings)

        # Fila de Control Web para Tablet Samsung y Mantenimiento
        tablet_fields_row = tk.Frame(card_net, bg=THEME["card"])
        tablet_fields_row.pack(fill=tk.X, pady=(8, 2))

        tk.Label(tablet_fields_row, text="Sala / Dispositivo:", bg=THEME["card"], fg=THEME["text_muted"], font=("Helvetica", 9)).pack(side=tk.LEFT, padx=(0, 4))
        self.entry_device_name = tk.Entry(tablet_fields_row, width=14, bg=THEME["surface"], fg=THEME["text"], bd=1, relief="solid")
        self.entry_device_name.pack(side=tk.LEFT, padx=(0, 10))
        self.entry_device_name.bind("<FocusOut>", self.save_current_settings)

        tk.Label(tablet_fields_row, text="Piso:", bg=THEME["card"], fg=THEME["text_muted"], font=("Helvetica", 9)).pack(side=tk.LEFT, padx=(0, 4))
        self.var_device_floor = tk.StringVar(value="Planta Baja")
        self.combo_device_floor = ttk.Combobox(
            tablet_fields_row,
            values=["Planta Baja", "1er Piso", "2do Piso", "3er Piso", "Subsuelo"],
            width=11,
            state="readonly",
            textvariable=self.var_device_floor
        )
        self.combo_device_floor.pack(side=tk.LEFT, padx=(0, 10))
        self.combo_device_floor.bind("<<ComboboxSelected>>", self.save_current_settings)

        self.var_web_control_enabled = tk.BooleanVar(value=True)
        cb_web = ttk.Checkbutton(
            tablet_fields_row,
            text="📱 Web Tablet",
            variable=self.var_web_control_enabled,
            command=self.save_current_settings,
            style="Card.TCheckbutton"
        )
        cb_web.pack(side=tk.LEFT, padx=(0, 6))

        tk.Label(tablet_fields_row, text="PIN:", bg=THEME["card"], fg=THEME["text_muted"], font=("Helvetica", 9)).pack(side=tk.LEFT, padx=(0, 4))
        self.entry_web_pin = tk.Entry(tablet_fields_row, width=5, bg=THEME["surface"], fg=THEME["text"], bd=1, relief="solid")
        self.entry_web_pin.pack(side=tk.LEFT, padx=(0, 10))
        self.entry_web_pin.bind("<FocusOut>", self.save_current_settings)

        self.lbl_web_url = tk.Label(
            tablet_fields_row,
            text="http://localhost:8080",
            bg=THEME["card"],
            fg=THEME["primary"],
            font=("Helvetica", 9, "underline"),
            cursor="hand2"
        )
        self.lbl_web_url.pack(side=tk.LEFT)
        self.lbl_web_url.bind("<Button-1>", lambda e: self.open_web_control_browser())

        # Tarjeta 4: Ajustes de Exhibición
        card_opts = tk.Frame(right_col, bg=THEME["card"], padx=14, pady=10, bd=1, relief="ridge")
        card_opts.pack(fill=tk.X, pady=(0, 8))

        ttk.Label(card_opts, text="3. Ajustes de Pantalla & Sonido", style="CardTitle.TLabel").pack(anchor="w")

        self.var_loop = tk.BooleanVar(value=True)
        self.var_fullscreen = tk.BooleanVar(value=True)
        self.var_hide_osd = tk.BooleanVar(value=True)
        self.var_hide_mouse = tk.BooleanVar(value=True)
        self.var_no_audio = tk.BooleanVar(value=False)
        self.var_audio_boost = tk.BooleanVar(value=True)
        self.var_scarlett_enabled = tk.BooleanVar(value=True)
        self.var_scarlett_12 = tk.IntVar(value=120)
        self.var_scarlett_34 = tk.IntVar(value=120)
        self.var_scarlett_sub = tk.IntVar(value=130)
        self.var_dual_hdmi = tk.BooleanVar(value=True)
        self.var_dual_mode = tk.StringVar(value="mirror")
        self.var_dual_res = tk.StringVar(value="auto")
        self.var_delay = tk.IntVar(value=5)
        self.var_volume = tk.IntVar(value=150)

        chk_grid = tk.Frame(card_opts, bg=THEME["card"])
        chk_grid.pack(fill=tk.X, pady=(4, 6))

        cb1 = ttk.Checkbutton(chk_grid, text="Bucle infinito (Loop)", variable=self.var_loop, command=self.save_current_settings, style="Card.TCheckbutton")
        cb1.grid(row=0, column=0, sticky="w", padx=(0, 20), pady=2)

        cb2 = ttk.Checkbutton(chk_grid, text="Pantalla completa", variable=self.var_fullscreen, command=self.save_current_settings, style="Card.TCheckbutton")
        cb2.grid(row=0, column=1, sticky="w", padx=(0, 20), pady=2)

        cb5 = ttk.Checkbutton(chk_grid, text="🔊 Boost + Limitador", variable=self.var_audio_boost, command=self._on_audio_boost_toggle, style="Card.TCheckbutton")
        cb5.grid(row=0, column=2, sticky="w", pady=2)

        cb3 = ttk.Checkbutton(chk_grid, text="Ocultar título / OSD", variable=self.var_hide_osd, command=self.save_current_settings, style="Card.TCheckbutton")
        cb3.grid(row=1, column=0, sticky="w", padx=(0, 20), pady=2)

        cb4 = ttk.Checkbutton(chk_grid, text="Ocultar cursor mouse", variable=self.var_hide_mouse, command=self.save_current_settings, style="Card.TCheckbutton")
        cb4.grid(row=1, column=1, sticky="w", padx=(0, 20), pady=2)

        cb6 = ttk.Checkbutton(chk_grid, text="📽️ 2 Salidas HDMI (Dual Optoma)", variable=self.var_dual_hdmi, command=self._on_dual_hdmi_toggle, style="Card.TCheckbutton")
        cb6.grid(row=1, column=2, sticky="w", pady=2)

        # Opciones Dual HDMI Optoma
        self.dual_hdmi_frame = tk.Frame(card_opts, bg=THEME["card"])
        self.dual_hdmi_frame.pack(fill=tk.X, pady=(2, 6))

        tk.Label(self.dual_hdmi_frame, text="Modo Dual:", bg=THEME["card"], fg=THEME["text_muted"], font=("Helvetica", 9)).pack(side=tk.LEFT, padx=(0, 4))
        self.combo_dual_mode = ttk.Combobox(
            self.dual_hdmi_frame,
            values=["mirror", "dual_mpv"],
            width=9,
            state="readonly",
            textvariable=self.var_dual_mode
        )
        self.combo_dual_mode.pack(side=tk.LEFT, padx=(0, 10))
        self.combo_dual_mode.bind("<<ComboboxSelected>>", self.save_current_settings)

        tk.Label(self.dual_hdmi_frame, text="Resolución:", bg=THEME["card"], fg=THEME["text_muted"], font=("Helvetica", 9)).pack(side=tk.LEFT, padx=(0, 4))
        self.combo_dual_res = ttk.Combobox(
            self.dual_hdmi_frame,
            values=["auto", "3840x2160", "3840x2160@30", "1920x1080", "1280x800", "1280x720"],
            width=13,
            state="readonly",
            textvariable=self.var_dual_res
        )
        self.combo_dual_res.pack(side=tk.LEFT, padx=(0, 10))
        self.combo_dual_res.bind("<<ComboboxSelected>>", self.save_current_settings)

        self.btn_detect_hdmi = tk.Button(
            self.dual_hdmi_frame,
            text="🔄 Detectar / Forzar Espejo",
            command=self.action_force_hdmi_mirror,
            bg=THEME["card_border"],
            fg=THEME["text"],
            relief="flat",
            font=("Helvetica", 8, "bold"),
            cursor="hand2",
            padx=6,
            pady=1
        )
        self.btn_detect_hdmi.pack(side=tk.LEFT, padx=(0, 8))

        self.lbl_hdmi_status = tk.Label(
            self.dual_hdmi_frame,
            text="HDMI 1+2",
            bg=THEME["card"],
            fg=THEME["teal"],
            font=("Helvetica", 8, "bold")
        )
        self.lbl_hdmi_status.pack(side=tk.LEFT)

        # Sliders
        slider_frame = tk.Frame(card_opts, bg=THEME["card"])
        slider_frame.pack(fill=tk.X)

        f_delay = tk.Frame(slider_frame, bg=THEME["card"])
        f_delay.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 14))

        self.lbl_delay_val = tk.Label(f_delay, text="Retardo de arranque: 5 seg", bg=THEME["card"], fg=THEME["text"], font=("Helvetica", 9, "bold"))
        self.lbl_delay_val.pack(anchor="w")

        scale_delay = ttk.Scale(f_delay, from_=0, to=30, orient="horizontal", variable=self.var_delay, command=self._on_delay_slide)
        scale_delay.pack(fill=tk.X)

        f_vol = tk.Frame(slider_frame, bg=THEME["card"])
        f_vol.pack(side=tk.RIGHT, fill=tk.X, expand=True)

        self.lbl_vol_val = tk.Label(f_vol, text="Volumen: 150% (Amplificado)", bg=THEME["card"], fg=THEME["amber"], font=("Helvetica", 9, "bold"))
        self.lbl_vol_val.pack(anchor="w")

        scale_vol = ttk.Scale(f_vol, from_=0, to=300, orient="horizontal", variable=self.var_volume, command=self._on_vol_slide)
        scale_vol.pack(fill=tk.X)

        # Sub-panel Focusrite Scarlett 8i6 (6 Salidas: 4 Analógicas + S/PDIF Subwoofer)
        scarlett_box = tk.Frame(card_opts, bg=THEME["surface"], padx=10, pady=8, bd=1, relief="solid")
        scarlett_box.pack(fill=tk.X, pady=(8, 0))

        scarlett_top = tk.Frame(scarlett_box, bg=THEME["surface"])
        scarlett_top.pack(fill=tk.X)

        cb_scarlett = ttk.Checkbutton(
            scarlett_top,
            text="🎛️ Ruteo Scarlett 8i6 (6 Salidas: Line 1-4 + S/PDIF Sub Samson 10\")",
            variable=self.var_scarlett_enabled,
            command=self._on_scarlett_toggle,
            style="Card.TCheckbutton"
        )
        cb_scarlett.pack(side=tk.LEFT)

        btn_scarlett_gui = tk.Button(
            scarlett_top,
            text="🎚️ Abrir Scarlett GUI",
            command=self.action_open_scarlett_gui,
            bg=THEME["card_border"],
            fg=THEME["text"],
            relief="flat",
            font=("Helvetica", 8, "bold"),
            cursor="hand2",
            padx=8,
            pady=2
        )
        btn_scarlett_gui.pack(side=tk.RIGHT, padx=(6, 0))

        btn_scarlett_route = tk.Button(
            scarlett_top,
            text="⚡ Auto-Rutear Scarlett (Mixes)",
            command=self.action_auto_route_scarlett,
            bg=THEME["purple"],
            fg="#ffffff",
            relief="flat",
            font=("Helvetica", 8, "bold"),
            cursor="hand2",
            padx=8,
            pady=2
        )
        btn_scarlett_route.pack(side=tk.RIGHT)

        # 3 Sliders de Ganancia por Par de Salidas (1-2, 3-4, Sub S/PDIF 5-6)
        scarlett_sliders = tk.Frame(scarlett_box, bg=THEME["surface"])
        scarlett_sliders.pack(fill=tk.X, pady=(6, 0))

        f_s12 = tk.Frame(scarlett_sliders, bg=THEME["surface"])
        f_s12.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 10))
        self.lbl_s12 = tk.Label(f_s12, text="Analógicas 1-2 (L/R): 120%", bg=THEME["surface"], fg=THEME["text"], font=("Helvetica", 8, "bold"))
        self.lbl_s12.pack(anchor="w")
        ttk.Scale(f_s12, from_=0, to=200, orient="horizontal", variable=self.var_scarlett_12, command=self._on_scarlett_slide).pack(fill=tk.X)

        f_s34 = tk.Frame(scarlett_sliders, bg=THEME["surface"])
        f_s34.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 10))
        self.lbl_s34 = tk.Label(f_s34, text="Analógicas 3-4 (L/R): 120%", bg=THEME["surface"], fg=THEME["text"], font=("Helvetica", 8, "bold"))
        self.lbl_s34.pack(anchor="w")
        ttk.Scale(f_s34, from_=0, to=200, orient="horizontal", variable=self.var_scarlett_34, command=self._on_scarlett_slide).pack(fill=tk.X)

        f_ssub = tk.Frame(scarlett_sliders, bg=THEME["surface"])
        f_ssub.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self.lbl_ssub = tk.Label(f_ssub, text="Sub S/PDIF 5-6 (Mono): 130%", bg=THEME["surface"], fg=THEME["amber"], font=("Helvetica", 8, "bold"))
        self.lbl_ssub.pack(anchor="w")
        ttk.Scale(f_ssub, from_=0, to=200, orient="horizontal", variable=self.var_scarlett_sub, command=self._on_scarlett_slide).pack(fill=tk.X)

        # Tarjeta 4: Blindaje Kiosk (Protección de Fase & Handshake Proyectores)
        card_guardian = tk.Frame(right_col, bg=THEME["card"], padx=14, pady=8, bd=1, relief="ridge")
        card_guardian.pack(fill=tk.X, pady=(0, 8))

        top_guard = tk.Frame(card_guardian, bg=THEME["card"])
        top_guard.pack(fill=tk.X)
        ttk.Label(top_guard, text="4. Blindaje Kiosk: Protección de Fase & Proyectores", style="CardTitle.TLabel").pack(side=tk.LEFT)

        btn_refresh_guard = tk.Button(
            top_guard,
            text="🔄 Actualizar",
            command=self.update_guardian_status,
            bg=THEME["card_border"],
            fg=THEME["text"],
            relief="flat",
            font=("Helvetica", 8),
            cursor="hand2",
            padx=6,
            pady=1
        )
        btn_refresh_guard.pack(side=tk.RIGHT)

        # Fila de Estado Visual
        status_guard_row = tk.Frame(card_guardian, bg=THEME["surface"], padx=8, pady=4)
        status_guard_row.pack(fill=tk.X, pady=(4, 6))

        self.lbl_guardian_sd_status = tk.Label(
            status_guard_row,
            text="Tarjeta SD: Verificando...",
            bg=THEME["surface"],
            fg=THEME["amber"],
            font=("Helvetica", 8, "bold")
        )
        self.lbl_guardian_sd_status.pack(side=tk.LEFT, padx=(0, 14))

        self.lbl_guardian_hdmi_status = tk.Label(
            status_guard_row,
            text="Proyectores: Verificando...",
            bg=THEME["surface"],
            fg=THEME["teal"],
            font=("Helvetica", 8, "bold")
        )
        self.lbl_guardian_hdmi_status.pack(side=tk.LEFT)

        # Fila de Botones de Blindaje
        btns_guard_row = tk.Frame(card_guardian, bg=THEME["card"])
        btns_guard_row.pack(fill=tk.X)

        self.btn_enable_protect = tk.Button(
            btns_guard_row,
            text="🛡️ Proteger SD (Modo Solo Lectura para Fase)",
            command=self.action_enable_phase_cut_protection,
            bg=THEME["teal"],
            fg="#ffffff",
            relief="flat",
            font=("Helvetica", 8, "bold"),
            cursor="hand2",
            padx=8,
            pady=3
        )
        self.btn_enable_protect.pack(side=tk.LEFT, padx=(0, 6))

        self.btn_disable_protect = tk.Button(
            btns_guard_row,
            text="🔓 Modo Mantenimiento (Permitir Escritura)",
            command=self.action_disable_phase_cut_protection,
            bg=THEME["card_border"],
            fg=THEME["text"],
            relief="flat",
            font=("Helvetica", 8),
            cursor="hand2",
            padx=8,
            pady=3
        )
        self.btn_disable_protect.pack(side=tk.LEFT, padx=(0, 6))

        self.btn_fix_handshake = tk.Button(
            btns_guard_row,
            text="📽️ Blindar Handshake Proyectores",
            command=self.action_apply_projector_handshake,
            bg=THEME["purple"],
            fg="#ffffff",
            relief="flat",
            font=("Helvetica", 8, "bold"),
            cursor="hand2",
            padx=8,
            pady=3
        )
        self.btn_fix_handshake.pack(side=tk.LEFT)

        # Tarjeta 5: Botones de Acción
        card_actions = tk.Frame(right_col, bg=THEME["surface"], padx=14, pady=10, bd=1, relief="ridge")
        card_actions.pack(fill=tk.BOTH, expand=True)

        ttk.Label(card_actions, text="5. Control de Arranque & Prueba en Vivo", style="CardTitle.TLabel").pack(anchor="w")

        action_btns = tk.Frame(card_actions, bg=THEME["surface"])
        action_btns.pack(fill=tk.X, pady=(8, 0))

        self.btn_autostart_toggle = tk.Button(
            action_btns,
            text="⚡ Activar este perfil en el Arranque",
            command=self.toggle_autostart,
            bg=THEME["success"],
            fg="#ffffff",
            relief="flat",
            font=("Helvetica", 10, "bold"),
            cursor="hand2",
            padx=14,
            pady=6
        )
        self.btn_autostart_toggle.pack(side=tk.LEFT, padx=(0, 10))

        self.btn_test = tk.Button(
            action_btns,
            text="▶ Probar Reproducción / Sync Ahora",
            command=self.toggle_test_playback,
            bg=THEME["primary"],
            fg="#ffffff",
            relief="flat",
            font=("Helvetica", 10, "bold"),
            cursor="hand2",
            padx=14,
            pady=6
        )
        self.btn_test.pack(side=tk.LEFT)

    def _build_osc_monitor(self):
        """Monitor en tiempo real de paquetes OSC entrantes."""
        mon_frame = tk.Frame(self, bg=THEME["surface"], padx=16, pady=4, bd=1, relief="ridge")
        mon_frame.pack(fill=tk.X, side=tk.BOTTOM)

        lbl_mon_title = tk.Label(
            mon_frame,
            text="📡 MONITOR OSC EN VIVO:",
            font=("Helvetica", 8, "bold"),
            bg=THEME["surface"],
            fg=THEME["purple"]
        )
        lbl_mon_title.pack(side=tk.LEFT, padx=(0, 8))

        self.lbl_osc_feed = tk.Label(
            mon_frame,
            text="Esperando paquetes en red local...",
            font=("Courier", 9),
            bg=THEME["surface"],
            fg=THEME["text_muted"]
        )
        self.lbl_osc_feed.pack(side=tk.LEFT, fill=tk.X, expand=True)

    def _build_footer(self):
        footer = tk.Frame(self, bg=THEME["bg"], padx=16, pady=4)
        footer.pack(fill=tk.X, side=tk.BOTTOM)

        self.lbl_status = tk.Label(footer, text="Listo.", bg=THEME["bg"], fg=THEME["text_muted"], font=("Helvetica", 9))
        self.lbl_status.pack(side=tk.LEFT)

        bins = detect_binaries()
        if HAS_SCARLETT_GUI:
            try:
                sc_info = detect_scarlett_card()
                sc_txt = f"Scarlett [{sc_info['card_id']}]" if sc_info.get("found") else "Scarlett [Sin detectar]"
            except Exception:
                sc_txt = "Audio Estándar"
        else:
            sc_txt = "Audio Estándar"
        status_txt = f"{sc_txt} | Motores: MPV [{'OK' if bins['mpv'] else 'Falta'}] | VLC [{'OK' if bins['vlc'] else 'Falta'}]"
        lbl_bins = tk.Label(footer, text=status_txt, bg=THEME["bg"], fg=THEME["text_dim"], font=("Helvetica", 8))
        lbl_bins.pack(side=tk.RIGHT)

    def _on_delay_slide(self, val):
        secs = int(float(val))
        self.lbl_delay_val.config(text=f"Retardo de arranque: {secs} seg")
        self.save_current_settings()

    def _update_vol_label(self, vol: int):
        if vol > 100:
            self.lbl_vol_val.config(text=f"Volumen: {vol}% (Boost activo)", fg=THEME["amber"])
        else:
            self.lbl_vol_val.config(text=f"Volumen: {vol}%", fg=THEME["text"])

    def _on_vol_slide(self, val):
        vol = int(float(val))
        prev_vol = 100
        if self.current_profile_id:
            prof = self.profile_mgr.get_profile(self.current_profile_id)
            if prof:
                prev_vol = int(prof.get("volume", 100))

        # Activar automáticamente el limitador si pasa de <=100% a >100%
        if prev_vol <= 100 and vol > 100 and not self.var_audio_boost.get():
            self.var_audio_boost.set(True)
            if self.active_daemon and self.active_daemon.mpv.is_running():
                self.active_daemon.mpv.set_audio_boost(True)

        self._update_vol_label(vol)
        self.save_current_settings()

        if self.active_daemon and self.active_daemon.mpv.is_running():
            self.active_daemon.mpv.set_volume(vol)

    def _on_audio_boost_toggle(self):
        self.save_current_settings()
        if self.active_daemon and self.active_daemon.mpv.is_running():
            prof = self.profile_mgr.get_profile(self.current_profile_id)
            if prof:
                self.active_daemon.mpv.update_audio_routing(prof)

    def _update_scarlett_labels(self, g12: int, g34: int, gsub: int):
        self.lbl_s12.config(
            text=f"Analógicas 1-2 (L/R): {g12}%",
            fg=THEME["amber"] if g12 > 100 else THEME["text"]
        )
        self.lbl_s34.config(
            text=f"Analógicas 3-4 (L/R): {g34}%",
            fg=THEME["amber"] if g34 > 100 else THEME["text"]
        )
        self.lbl_ssub.config(
            text=f"Sub S/PDIF 5-6 (Mono): {gsub}%",
            fg=THEME["amber"] if gsub > 100 else THEME["text"]
        )

    def _on_scarlett_slide(self, _val=None):
        g12 = int(float(self.var_scarlett_12.get()))
        g34 = int(float(self.var_scarlett_34.get()))
        gsub = int(float(self.var_scarlett_sub.get()))
        self._update_scarlett_labels(g12, g34, gsub)
        self.save_current_settings()

        if self.current_profile_id:
            prof = self.profile_mgr.get_profile(self.current_profile_id)
            if prof:
                if self.active_daemon and self.active_daemon.mpv.is_running():
                    self.active_daemon.mpv.update_audio_routing(prof)
                elif prof.get("scarlett_enabled", True):
                    apply_scarlett_mix_levels(prof)

    def _on_scarlett_toggle(self):
        self.save_current_settings()
        if self.current_profile_id:
            prof = self.profile_mgr.get_profile(self.current_profile_id)
            if prof:
                if prof.get("scarlett_enabled", True):
                    configure_scarlett_8i6_hardware(prof)
                if self.active_daemon and self.active_daemon.mpv.is_running():
                    self.active_daemon.mpv.update_audio_routing(prof)

    def action_auto_route_scarlett(self):
        self.save_current_settings()
        prof = self.profile_mgr.get_profile(self.current_profile_id) if self.current_profile_id else {}
        ok, msg = configure_scarlett_8i6_hardware(prof)
        if ok:
            self.set_status(msg)
            messagebox.showinfo("Scarlett 8i6 Configurada", msg)
        else:
            self.set_status(msg)
            messagebox.showwarning("Scarlett 8i6", msg)

    def action_open_scarlett_gui(self):
        ok, msg = launch_scarlett_gui()
        self.set_status(msg)
        if not ok:
            messagebox.showinfo("alsa-scarlett-gui", msg)

    def _on_dual_hdmi_toggle(self):
        self.save_current_settings()
        if self.var_dual_hdmi.get():
            self.action_force_hdmi_mirror()

    def action_force_hdmi_mirror(self):
        prof = self.profile_mgr.get_profile(self.current_profile_id) if self.current_profile_id else {}
        ok, msg = enable_dual_hdmi_mirror(prof)
        st = detect_hdmi_outputs()
        if hasattr(self, "lbl_hdmi_status"):
            self.lbl_hdmi_status.config(text=st["summary"])
        self.set_status(msg)

    def on_role_change(self):
        role = self.var_network_role.get()
        if role == "master":
            self.lbl_bcast.pack(side=tk.LEFT, padx=(0, 4))
            self.entry_bcast.pack(side=tk.LEFT, padx=(0, 16))
        else:
            self.lbl_bcast.pack_forget()
            self.entry_bcast.pack_forget()
        self.save_current_settings()
        self._restart_live_osc_listener()

    # ============================================================
    # LÓGICA DE PERFILES
    # ============================================================
    def reload_profiles_list(self):
        self.profile_listbox.delete(0, tk.END)
        active_id = self.profile_mgr.get_active_profile()
        active_id = active_id["id"] if active_id else None

        profiles = self.profile_mgr.get_profiles()
        for idx, p in enumerate(profiles):
            is_active = (p["id"] == active_id and self.profile_mgr.is_autostart_enabled())
            mark = "★ [BOOT] " if is_active else "  "
            role_icon = {"follower": "📻", "master": "📡", "standalone": "🔌"}.get(p.get("network_role", "follower"), "")
            self.profile_listbox.insert(tk.END, f"{mark}{role_icon} {p['name']}")
            if p["id"] == self.current_profile_id:
                self.profile_listbox.select_set(idx)

    def select_profile(self, profile_id: str):
        prof = self.profile_mgr.get_profile(profile_id)
        if not prof:
            return

        self.current_profile_id = profile_id

        self.entry_prof_name.delete(0, tk.END)
        self.entry_prof_name.insert(0, prof.get("name", ""))

        self.entry_file_path.delete(0, tk.END)
        self.entry_file_path.insert(0, prof.get("file_path", ""))

        self.var_network_role.set(prof.get("network_role", "follower"))
        self.entry_port.delete(0, tk.END)
        self.entry_port.insert(0, str(prof.get("osc_port", 9000)))

        self.entry_bcast.delete(0, tk.END)
        self.entry_bcast.insert(0, prof.get("osc_broadcast_ip", "255.255.255.255"))

        self.var_engine.set(prof.get("player_engine", "mpv"))
        self.var_hwdec_mode.set(prof.get("hwdec_mode", "drm-copy"))

        self.var_loop.set(prof.get("loop", True))
        self.var_fullscreen.set(prof.get("fullscreen", True))
        self.var_hide_osd.set(prof.get("hide_osd", True))
        self.var_hide_mouse.set(prof.get("hide_mouse", True))
        self.var_no_audio.set(prof.get("no_audio", False))
        self.var_audio_boost.set(prof.get("audio_boost", True))
        self.var_scarlett_enabled.set(prof.get("scarlett_enabled", True))

        g12 = int(prof.get("scarlett_gain_12", 120))
        g34 = int(prof.get("scarlett_gain_34", 120))
        gsub = int(prof.get("scarlett_gain_sub", 130))
        self.var_scarlett_12.set(g12)
        self.var_scarlett_34.set(g34)
        self.var_scarlett_sub.set(gsub)
        if hasattr(self, "_update_scarlett_labels"):
            self._update_scarlett_labels(g12, g34, gsub)

        self.var_dual_hdmi.set(prof.get("dual_hdmi_enabled", True))
        self.var_dual_mode.set(prof.get("dual_hdmi_mode", "mirror"))
        self.var_dual_res.set(prof.get("dual_hdmi_resolution", "auto"))

        st = detect_hdmi_outputs()
        if hasattr(self, "lbl_hdmi_status"):
            self.lbl_hdmi_status.config(text=st["summary"])

        delay = prof.get("delay_seconds", 5)
        self.var_delay.set(delay)
        self.lbl_delay_val.config(text=f"Retardo de arranque: {delay} seg")

        vol = int(prof.get("volume", 100))
        self.var_volume.set(vol)
        self._update_vol_label(vol)

        # Ajustes de Control Web para Tablet
        dev_name = prof.get("device_name") or prof.get("name", "Sala")
        self.entry_device_name.delete(0, tk.END)
        self.entry_device_name.insert(0, dev_name)

        self.var_device_floor.set(prof.get("device_floor", "Planta Baja"))
        self.var_web_control_enabled.set(prof.get("web_control_enabled", True))

        self.entry_web_pin.delete(0, tk.END)
        current_pin = str(prof.get("web_control_pin", "") or "")
        self.entry_web_pin.insert(0, current_pin)

        self.local_ip = get_local_ip()
        local_ip = self.local_ip
        web_port = prof.get("web_control_port", 8080)
        pin_label = f"PIN: {current_pin}" if current_pin else "Acceso Libre / Sin PIN"
        self.lbl_web_url.config(text=f"http://{local_ip}:{web_port}")
        if hasattr(self, "lbl_net_ip_info"):
            self.lbl_net_ip_info.config(text=f"📍 IP de esta Pi: {local_ip}  |  📱 Panel Tablet: http://{local_ip}:{web_port} ({pin_label})")
        if hasattr(self, "lbl_header_ip"):
            self.lbl_header_ip.config(text=f"🌐 IP: {local_ip}")

        self.on_role_change()

        profiles = self.profile_mgr.get_profiles()
        for idx, p in enumerate(profiles):
            if p["id"] == profile_id:
                self.profile_listbox.select_clear(0, tk.END)
                self.profile_listbox.select_set(idx)
                break

        self.update_autostart_badge()

    def on_profile_selected(self, event):
        sel = self.profile_listbox.curselection()
        if not sel:
            return
        idx = sel[0]
        profiles = self.profile_mgr.get_profiles()
        if 0 <= idx < len(profiles):
            self.select_profile(profiles[idx]["id"])

    def on_name_change(self, event=None):
        if not self.current_profile_id:
            return
        new_name = self.entry_prof_name.get().strip()
        if new_name:
            self.profile_mgr.update_profile(self.current_profile_id, {"name": new_name})
            self.reload_profiles_list()
            self.set_status(f"Perfil renombrado a: '{new_name}'")

    def save_current_settings(self, event=None):
        if not self.current_profile_id:
            return

        try:
            port = int(self.entry_port.get().strip() or "9000")
        except ValueError:
            port = 9000

        updates = {
            "file_path": self.entry_file_path.get().strip(),
            "network_role": self.var_network_role.get(),
            "osc_port": port,
            "osc_broadcast_ip": self.entry_bcast.get().strip() or "255.255.255.255",
            "player_engine": self.var_engine.get(),
            "hwdec_mode": self.var_hwdec_mode.get(),
            "loop": self.var_loop.get(),
            "fullscreen": self.var_fullscreen.get(),
            "hide_osd": self.var_hide_osd.get(),
            "hide_mouse": self.var_hide_mouse.get(),
            "no_audio": self.var_no_audio.get(),
            "audio_boost": self.var_audio_boost.get(),
            "scarlett_enabled": self.var_scarlett_enabled.get(),
            "scarlett_gain_12": int(self.var_scarlett_12.get()),
            "scarlett_gain_34": int(self.var_scarlett_34.get()),
            "scarlett_gain_sub": int(self.var_scarlett_sub.get()),
            "dual_hdmi_enabled": self.var_dual_hdmi.get(),
            "dual_hdmi_mode": self.var_dual_mode.get(),
            "dual_hdmi_resolution": self.var_dual_res.get(),
            "delay_seconds": int(self.var_delay.get()),
            "volume": int(self.var_volume.get()),
            "device_name": self.entry_device_name.get().strip() or "Sala",
            "device_floor": self.var_device_floor.get(),
            "web_control_enabled": self.var_web_control_enabled.get(),
            "web_control_pin": self.entry_web_pin.get().strip()
        }

        self.profile_mgr.update_profile(self.current_profile_id, updates)

        active = self.profile_mgr.get_active_profile()
        if active and active["id"] == self.current_profile_id and self.profile_mgr.is_autostart_enabled():
            self.autostart_mgr.enable(active)

        # Sincronizar o reiniciar servidor Web Control si cambiaron ajustes
        cur_port = int(updates.get("web_control_port", 8080) if "web_control_port" in updates else 8080)
        if self.web_server is None or self.web_server.port != cur_port or not self.var_web_control_enabled.get():
            self._start_or_restart_web_control()
        else:
            self.web_server.pin = self.entry_web_pin.get().strip()

        self.set_status("Configuración guardada.")

    def open_web_control_browser(self):
        self.local_ip = get_local_ip()
        prof = self.profile_mgr.get_profile(self.current_profile_id) or {}
        port = prof.get("web_control_port", 8080)
        ip = self.local_ip
        url = f"http://{ip}:{port}"
        try:
            webbrowser.open(url)
            self.set_status(f"Abriendo control web en: {url}")
        except Exception:
            pass

    def action_new_profile(self):
        new_prof = self.profile_mgr.add_profile("Nueva Instalación")
        self.reload_profiles_list()
        self.select_profile(new_prof["id"])
        self.set_status("Nuevo perfil creado.")

    def action_duplicate_profile(self):
        if not self.current_profile_id:
            return
        dup = self.profile_mgr.duplicate_profile(self.current_profile_id)
        if dup:
            self.reload_profiles_list()
            self.select_profile(dup["id"])
            self.set_status("Perfil duplicado.")

    def action_delete_profile(self):
        if not self.current_profile_id:
            return
        profiles = self.profile_mgr.get_profiles()
        if len(profiles) <= 1:
            messagebox.showwarning("Atención", "Debe existir al menos un perfil de instalación.")
            return

        prof = self.profile_mgr.get_profile(self.current_profile_id)
        if messagebox.askyesno("Confirmar", f"¿Estás seguro de eliminar el perfil '{prof['name']}'?"):
            self.profile_mgr.delete_profile(self.current_profile_id)
            active = self.profile_mgr.get_active_profile()
            self.reload_profiles_list()
            if active:
                self.select_profile(active["id"])
            self.set_status("Perfil eliminado.")

    def browse_file(self):
        filetypes = [
            ("Archivos de Video y Audio", "*.mp4 *.mkv *.mov *.hevc *.h265 *.m4v *.avi *.ts *.mp3 *.wav *.flac *.webm *.ogv"),
            ("Todos los archivos", "*.*")
        ]
        chosen = filedialog.askopenfilename(title="Seleccionar archivo", filetypes=filetypes)
        if chosen:
            self.entry_file_path.delete(0, tk.END)
            self.entry_file_path.insert(0, chosen)
            self.save_current_settings()
            self.set_status(f"Archivo seleccionado: {os.path.basename(chosen)}")

    def browse_directory(self):
        chosen = filedialog.askdirectory(title="Seleccionar carpeta de medios")
        if chosen:
            self.entry_file_path.delete(0, tk.END)
            self.entry_file_path.insert(0, chosen)
            self.save_current_settings()
            self.set_status(f"Carpeta seleccionada: {chosen}")

    # ============================================================
    # DIÁLOGO DE MAPEO DE RUTAS OSC
    # ============================================================
    def open_osc_mappings_dialog(self):
        if not self.current_profile_id:
            return
        prof = self.profile_mgr.get_profile(self.current_profile_id)
        if not prof:
            return

        mappings = prof.get("osc_mappings", dict(DEFAULT_OSC_MAPPINGS))

        dlg = tk.Toplevel(self)
        dlg.title("Mapeo Personalizado de Rutas OSC")
        dlg.geometry("520x460")
        dlg.configure(bg=THEME["surface"])
        dlg.transient(self)
        dlg.grab_set()

        lbl_desc = tk.Label(
            dlg,
            text="Configurá las rutas que recibirás desde TouchDesigner, Resolume o Reaper:",
            bg=THEME["surface"],
            fg=THEME["text"],
            font=("Helvetica", 9, "bold")
        )
        lbl_desc.pack(anchor="w", padx=16, pady=(14, 10))

        entries = {}
        form_frame = tk.Frame(dlg, bg=THEME["card"], padx=14, pady=10, bd=1, relief="ridge")
        form_frame.pack(fill=tk.BOTH, expand=True, padx=16, pady=4)

        row = 0
        actions = [
            ("/play", "Iniciar reproducción"),
            ("/pause", "Pausar"),
            ("/stop", "Detener al inicio"),
            ("/seek", "Saltar a segundo (/seek <float>)"),
            ("/position", "Posición normalizada (/position <0.0-1.0>)"),
            ("/cue", "Cargar obra/cue (/cue <id>)"),
            ("/volume", "Ajustar volumen (/volume <0-100>)"),
            ("/sync/clock", "Sincronización de reloj continuo")
        ]

        for action, desc in actions:
            curr_val = mappings.get(action, action)
            lbl = tk.Label(form_frame, text=f"{desc}:", bg=THEME["card"], fg=THEME["text_muted"], font=("Helvetica", 9))
            lbl.grid(row=row, column=0, sticky="w", pady=3)

            ent = tk.Entry(form_frame, width=28, bg=THEME["surface"], fg=THEME["text"], bd=1, relief="solid")
            ent.insert(0, curr_val)
            ent.grid(row=row, column=1, sticky="e", pady=3, padx=(10, 0))
            entries[action] = ent
            row += 1

        btn_row = tk.Frame(dlg, bg=THEME["surface"], pady=12)
        btn_row.pack(fill=tk.X, padx=16)

        def save_mappings():
            new_map = {}
            for act, ent in entries.items():
                val = ent.get().strip() or act
                new_map[act] = val
            self.profile_mgr.update_profile(self.current_profile_id, {"osc_mappings": new_map})
            self.set_status("Mapeo OSC actualizado.")
            dlg.destroy()

        def reset_defaults():
            for act, ent in entries.items():
                ent.delete(0, tk.END)
                ent.insert(0, DEFAULT_OSC_MAPPINGS.get(act, act))

        btn_save = tk.Button(btn_row, text="Guardar Mapeos", command=save_mappings, bg=THEME["primary"], fg="#ffffff", relief="flat", font=("Helvetica", 9, "bold"))
        btn_save.pack(side=tk.RIGHT, padx=(6, 0))

        btn_reset = tk.Button(btn_row, text="Restablecer Defaults", command=reset_defaults, bg=THEME["card"], fg=THEME["text"], relief="flat", font=("Helvetica", 9))
        btn_reset.pack(side=tk.RIGHT)

    # ============================================================
    # MONITOR OSC EN VIVO
    # ============================================================
    def _start_live_osc_listener(self):
        try:
            port = int(self.entry_port.get().strip() or "9000")
        except Exception:
            port = 9000

        self.live_monitor_receiver = OSCReceiver(port=port)

        def on_msg(addr, args):
            t_str = time.strftime("%H:%M:%S")
            args_str = ", ".join(f"{a:.2f}" if isinstance(a, float) else str(a) for a in args)
            text = f"[{t_str}] Recibido: {addr}  ({args_str if args_str else 'sin argumentos'})"
            self.after(0, lambda: self.lbl_osc_feed.config(text=text, fg=THEME["success"]))

        self.live_monitor_receiver.on_any(on_msg)
        try:
            self.live_monitor_receiver.start()
        except Exception as e:
            # Puerto en uso por otra app
            self.lbl_osc_feed.config(text=f"Puerto {port} ocupado por otra instancia", fg=THEME["amber"])

    def _restart_live_osc_listener(self):
        if self.live_monitor_receiver:
            self.live_monitor_receiver.stop()
            self.live_monitor_receiver = None
        self._start_live_osc_listener()

    def _start_or_restart_web_control(self):
        """Inicia o reinicia el servidor web táctil y beacon de auto-descubrimiento en app.py."""
        if self.web_server:
            try:
                self.web_server.stop()
            except Exception:
                pass
            self.web_server = None

        self.local_ip = get_local_ip()
        prof = self.profile_mgr.get_profile(self.current_profile_id) if self.current_profile_id else self.profile_mgr.get_active_profile()
        if not prof:
            return

        if hasattr(self, "var_web_control_enabled"):
            web_enabled = self.var_web_control_enabled.get()
        else:
            web_enabled = prof.get("web_control_enabled", True)

        if not web_enabled:
            return

        def get_gui_status() -> Dict[str, Any]:
            cur_prof = self.profile_mgr.get_profile(self.current_profile_id) if self.current_profile_id else self.profile_mgr.get_active_profile() or prof
            role = cur_prof.get("network_role", "follower")
            engine = cur_prof.get("player_engine", "mpv")
            try:
                port = int(self.entry_port.get().strip() or str(cur_prof.get("osc_port", 9000)))
            except Exception:
                port = int(cur_prof.get("osc_port", 9000))

            dev_name = self.entry_device_name.get().strip() if hasattr(self, "entry_device_name") else ""
            if not dev_name:
                dev_name = cur_prof.get("device_name") or cur_prof.get("name", "Raspberry Pi")

            dev_floor = self.var_device_floor.get() if hasattr(self, "var_device_floor") else cur_prof.get("device_floor", "Planta Baja")

            is_running = False
            is_paused = False
            time_pos = 0.0
            duration = 0.0
            volume = 100

            if self.active_daemon and self.active_daemon.mpv:
                is_running = self.active_daemon.mpv.is_running()
                is_paused = self.active_daemon.mpv.is_paused()
                time_pos = self.active_daemon.mpv.get_time_pos()
                duration = self.active_daemon.mpv.get_duration()
                volume = self.active_daemon.mpv.get_volume()
            else:
                try:
                    volume = int(self.var_volume.get())
                except Exception:
                    volume = int(cur_prof.get("volume", 100))

            status_str = "offline" if not is_running else ("paused" if is_paused else "playing")
            file_path = self.entry_file_path.get().strip() if hasattr(self, "entry_file_path") else cur_prof.get("file_path", "")

            return {
                "id": cur_prof.get("id", "pi-node"),
                "name": dev_name,
                "floor": dev_floor,
                "ip": self.local_ip,
                "port": int(cur_prof.get("web_control_port", 8080)),
                "osc_port": port,
                "status": status_str,
                "current_file": os.path.basename(file_path) if file_path else "Ninguno",
                "time_pos": max(0.0, float(time_pos)),
                "duration": max(0.0, float(duration)),
                "volume": int(volume),
                "engine": engine
            }

        def handle_gui_cmd(action: str, val: Any) -> bool:
            if action == "play":
                if self.active_daemon and self.active_daemon.mpv:
                    self.active_daemon.mpv.play()
                    return True
                else:
                    self.after(0, self.toggle_test_playback)
                    return True
            elif action == "pause":
                if self.active_daemon and self.active_daemon.mpv:
                    self.active_daemon.mpv.pause()
                    return True
            elif action == "toggle":
                if self.active_daemon and self.active_daemon.mpv:
                    self.active_daemon.mpv.toggle_pause()
                    return True
                else:
                    self.after(0, self.toggle_test_playback)
                    return True
            elif action == "stop":
                if self.active_daemon:
                    self.after(0, self.toggle_test_playback)
                    return True
            elif action == "reset":
                if self.active_daemon and self.active_daemon.mpv:
                    self.active_daemon.mpv.seek(0.0)
                    self.active_daemon.mpv.play()
                    return True
                else:
                    self.after(0, self.toggle_test_playback)
                    return True
            elif action == "seek" and val is not None:
                if self.active_daemon and self.active_daemon.mpv:
                    self.active_daemon.mpv.seek(float(val))
                    return True
            elif action == "volume" and val is not None:
                vol = int(val)
                self.after(0, lambda: self.var_volume.set(vol))
                if self.active_daemon and self.active_daemon.mpv:
                    self.active_daemon.mpv.set_volume(vol)
                    return True
            return False

        try:
            self.web_server = start_web_control(
                profile=prof,
                status_provider=get_gui_status,
                local_command_handler=handle_gui_cmd
            )
        except Exception as e:
            print(f"[WebControl] Error iniciando en app.py: {e}")

    # ============================================================
    # ARRANQUE AUTOMÁTICO (AUTOSTART)
    # ============================================================
    def update_autostart_badge(self):
        is_active = self.autostart_mgr.is_active() and self.profile_mgr.is_autostart_enabled()
        active_prof = self.profile_mgr.get_active_profile()

        if is_active and active_prof:
            self.lbl_badge_dot.config(fg=THEME["success"])
            self.lbl_badge_text.config(
                text=f"Boot ACTIVO: {active_prof['name']} [{active_prof.get('network_role','follower').upper()}]",
                fg=THEME["success"]
            )
            if self.current_profile_id == active_prof["id"]:
                self.btn_autostart_toggle.config(text="⏸ Desactivar Arranque", bg=THEME["danger"])
            else:
                self.btn_autostart_toggle.config(text="⚡ Cambiar Arranque a ESTE", bg=THEME["purple"])
        else:
            self.lbl_badge_dot.config(fg=THEME["danger"])
            self.lbl_badge_text.config(text="Arranque Inactivo", fg=THEME["text_muted"])
            self.btn_autostart_toggle.config(text="⚡ Activar este perfil en el Arranque", bg=THEME["success"])

    def toggle_autostart(self):
        if not self.current_profile_id:
            return

        self.save_current_settings()
        prof = self.profile_mgr.get_profile(self.current_profile_id)
        if not prof or not prof.get("file_path"):
            messagebox.showwarning("Atención", "Debés elegir un archivo de medios antes de activar el arranque.")
            return

        is_active = self.autostart_mgr.is_active() and self.profile_mgr.is_autostart_enabled()
        active_id = self.profile_mgr.get_active_profile()
        active_id = active_id["id"] if active_id else None

        if is_active and active_id == self.current_profile_id:
            self.autostart_mgr.disable()
            self.profile_mgr.set_autostart_enabled(False)
            self.set_status("Arranque automático desactivado.")
        else:
            self.profile_mgr.set_active_profile(self.current_profile_id)
            self.autostart_mgr.enable(prof)
            self.profile_mgr.set_autostart_enabled(True)
            self.set_status(f"¡Arranque configurado con '{prof['name']}'!")

        self.reload_profiles_list()
        self.update_autostart_badge()

    # ============================================================
    # PRUEBA EN VIVO CON SYNC & OSC
    # ============================================================
    def toggle_test_playback(self):
        if self.active_daemon is not None:
            # Detener prueba
            self.active_daemon.stop()
            self.active_daemon = None
            self.btn_test.config(text="▶ Probar Reproducción / Sync Ahora", bg=THEME["primary"])
            self.set_status("Prueba finalizada.")
            self._restart_live_osc_listener()
            return

        self.save_current_settings()
        prof = self.profile_mgr.get_profile(self.current_profile_id)
        if not prof or not prof.get("file_path"):
            messagebox.showwarning("Atención", "Por favor seleccioná un archivo de video o audio para probar.")
            return

        file_path = prof.get("file_path", "").strip()
        if not os.path.exists(file_path):
            messagebox.showerror(
                "Archivo no encontrado",
                f"No se encontró el archivo o carpeta configurado:\n\n{file_path}\n\nVerificá la ruta o volvé a elegir el archivo recodificado."
            )
            return

        # Pausar monitor pasivo para no colisionar con el puerto del daemon
        if self.live_monitor_receiver:
            self.live_monitor_receiver.stop()
            self.live_monitor_receiver = None

        self.set_status(f"Iniciando prueba en modo {prof.get('network_role', 'follower').upper()}...")
        try:
            self.active_daemon = SyncDaemon(self.profile_mgr, enable_web_control=False)
            started = self.active_daemon.start(profile_id=self.current_profile_id)
            if started is False:
                messagebox.showerror(
                    "Error de Reproducción",
                    "No se pudo iniciar el reproductor MPV o VLC.\nVerificá que el archivo de medios sea legible y que los reproductores estén instalados."
                )
                self.active_daemon.stop()
                self.active_daemon = None
                self.btn_test.config(text="▶ Probar Reproducción / Sync Ahora", bg=THEME["primary"])
                self.set_status("Error iniciando reproducción.")
                self._restart_live_osc_listener()
                return

            self.btn_test.config(text="⏹ Detener Prueba", bg=THEME["danger"])
            self.set_status(f"Prueba en curso con perfil '{prof['name']}'. Enviá comandos OSC al puerto {prof.get('osc_port', 9000)}.")
        except Exception as e:
            messagebox.showerror("Error", f"No se pudo iniciar la prueba: {e}")
            self.active_daemon = None
            self._restart_live_osc_listener()

    def update_guardian_status(self):
        """Actualiza las etiquetas visuales de blindaje de la tarjeta SD y de los proyectores."""
        try:
            st = get_system_hardening_status()
            sd_txt = st.get("sd_status_text", "SD: Desconocido")
            sd_col = THEME.get(st.get("sd_color", "text"), THEME["text"])
            self.lbl_guardian_sd_status.config(text=f"Tarjeta SD: {sd_txt}", fg=sd_col)

            hdmi_txt = st.get("hdmi_status_text", "Proyectores: Estándar")
            hdmi_col = THEME["success"] if st.get("projectors_hardened") else THEME["amber"]
            self.lbl_guardian_hdmi_status.config(text=f"Proyectores: {hdmi_txt}", fg=hdmi_col)
        except Exception as e:
            if hasattr(self, "lbl_guardian_sd_status"):
                self.lbl_guardian_sd_status.config(text=f"Error consultando blindaje: {e}", fg=THEME["danger"])

    def action_enable_phase_cut_protection(self):
        confirm = messagebox.askyesno(
            "Activar Protección contra Cortes de Fase",
            "¿Deseás activar la protección total para apagado directo desde la llave térmica?\n\n"
            "• La tarjeta SD se montará en modo Solo Lectura (OverlayFS en RAM).\n"
            "• Se desactivará la memoria Swap para evitar desgaste y corrupción de sectores.\n"
            "• Los logs del sistema se mantendrán en memoria volátil.\n"
            "• Se activará auto-reparación no interactiva en el arranque del kernel.\n\n"
            "Ningún corte de energía intempestivo podrá corromper el sistema operativo ni los videos.\n\n"
            "¿Proceder?",
            icon="warning"
        )
        if not confirm:
            return
        ok, msg = enable_phase_cut_protection()
        if ok:
            messagebox.showinfo("Blindaje de Fase Aplicado", msg)
        else:
            messagebox.showerror("Error", msg)
        self.update_guardian_status()

    def action_disable_phase_cut_protection(self):
        confirm = messagebox.askyesno(
            "Desactivar Protección (Modo Mantenimiento)",
            "¿Deseás entrar en Modo Mantenimiento (Lectura/Escritura)?\n\n"
            "• Te permitirá guardar nuevos videos, editar perfiles y actualizar el sistema.\n"
            "• Se requiere reiniciar la Raspberry Pi para que la SD vuelva a ser escribible.\n\n"
            "¿Proceder?",
            icon="question"
        )
        if not confirm:
            return
        ok, msg = disable_phase_cut_protection()
        if ok:
            messagebox.showinfo("Modo Mantenimiento", msg)
        else:
            messagebox.showerror("Error", msg)
        self.update_guardian_status()

    def action_apply_projector_handshake(self):
        selected_res = "1920x1080@60"
        if hasattr(self, "var_dual_res"):
            raw_res = (self.var_dual_res.get() or "").strip()
            if raw_res and raw_res != "auto":
                selected_res = raw_res if "@" in raw_res else f"{raw_res}@60"

        confirm = messagebox.askyesno(
            "Blindar Handshake y EDID de Proyectores",
            "¿Deseás configurar el kernel KMS (64-bit) y firmware para blindar la señal HDMI?\n\n"
            f"• Activará vc4.force_hotplug + señal digital permanente (video=HDMI-A-1:{selected_res}D).\n"
            "• Si el proyector está dando imagen ahora, capturará y congelará su EDID en /lib/firmware/edid/.\n"
            "• Agregará hdmi_force_hotplug=1 y config_hdmi_boost=7 bajo [all] en config.txt.\n"
            "• Soluciona el problema de proyectores siempre encendidos que requieren desenchufar la Pi.\n\n"
            "¿Aplicar configuración ahora?",
            icon="question"
        )
        if not confirm:
            return
        ok, msg = apply_projector_handshake_fix(resolution=selected_res, lock_edid=True)
        if ok:
            messagebox.showinfo("Handshake Blindado", msg)
        else:
            messagebox.showerror("Error", msg)
        self.update_guardian_status()

    def set_status(self, text: str):
        self.lbl_status.config(text=text)

    def on_close(self):
        if self.web_server:
            try:
                self.web_server.stop()
            except Exception:
                pass
            self.web_server = None
        if self.active_daemon:
            self.active_daemon.stop()
        if self.live_monitor_receiver:
            self.live_monitor_receiver.stop()
        self.destroy()

def main():
    app = VLCAutoPlayApp()
    app.mainloop()

if __name__ == "__main__":
    main()
