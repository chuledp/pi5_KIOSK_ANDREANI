"""
Kiosk Guardian: Blindaje de Sistema y Handshake HDMI/EDID para Raspberry Pi (Pi 3 / Pi 4 / Pi 5).
Módulo de protección para instalaciones artísticas, museos y galerías comerciales:
1. Protección contra Cortes Directos de Fase (Apagado por llave térmica sin Soft Power):
   - Soporte y gestión de OverlayFS (Root Filesystem en Modo Solo Lectura / RAM Overlay).
   - Desactivación de Swap (evita corrupción de sectores SD en cortes intempestivos).
   - Configuración de journald en modo volátil (RAM) y parámetros de auto-reparación
     en el arranque del kernel (fsck.mode=force, fsck.repair=yes, fastboot).
2. Resolución Definitiva de Handshake y EDID con Proyectores (Anti-Pantalla Negra):
   - Inyección en kernel/cmdline.txt de 'vc4.force_hotplug=1' (Pi 3 / 1 HDMI) o '=3' (Pi 4/5 / 2 HDMI)
     y 'video=HDMI-A-1:...D' (+ HDMI-A-2 si aplica), obligando al driver DRM/KMS (Raspberry Pi OS
     64-bit Bookworm/Bullseye) a mantener la salida digital TMDS activa incluso ante fallos HPD.
   - Captura y bloqueo opcional del EDID real del proyector en '/lib/firmware/edid/' + hook de
     initramfs + 'drm.edid_firmware=HDMI-A-1:edid/projector-hdmi1.bin' para proyectores siempre
     encendidos que cuelgan la negociación DDC/EDID al reiniciar.
   - Inyección en config.txt bajo sección '[all]' de 'hdmi_force_hotplug=1', 'hdmi_drive=2' y
     'config_hdmi_boost=7' para la etapa de firmware/boot y cables largos.
   - Watchdog en vivo para auto-renegociar y despertar proyectores en Wayland (wlr-randr) y X11 (xrandr).
"""

import glob
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from typing import Any, Dict, List, Optional, Tuple, Union

CMDLINE_FORCE_REPAIR = "fsck.mode=force fsck.repair=yes"
CMDLINE_FASTBOOT = "fastboot"
CMDLINE_HDMI_D = "video=HDMI-A-1:1920x1080@60D video=HDMI-A-2:1920x1080@60D"

EDID_MAGIC_HEADER = b"\x00\xff\xff\xff\xff\xff\xff\x00"
EDID_FIRMWARE_SUBDIR = "edid"
EDID_DEFAULT_FILENAME = "projector-hdmi1.bin"
INITRAMFS_EDID_HOOK_PATH = "/etc/initramfs-tools/hooks/kiosk-edid"
SYSTEMD_WATCHDOG_DIR = "/etc/systemd/system.conf.d"
SYSTEMD_WATCHDOG_FILENAME = "kiosk-watchdog.conf"

RE_HDMI1_D = re.compile(r"\bvideo=HDMI-A-1:[^\s]*D\b")
RE_HDMI1_TOKEN = re.compile(r"\bvideo=HDMI-A-1:[^\s]+")
RE_HDMI2_TOKEN = re.compile(r"\bvideo=HDMI-A-2:[^\s]+")
RE_VC4_HOTPLUG = re.compile(r"\bvc4\.force_hotplug=([0-9]+)\b")
RE_EDID_FIRMWARE = re.compile(r"\bdrm\.edid_firmware=HDMI-A-1:[^\s]+")
RE_BOOT_DELAY = re.compile(r"^\s*boot_delay\s*=\s*([0-9]+)", re.MULTILINE)
RE_HW_WATCHDOG = re.compile(r"^\s*dtparam\s*=\s*watchdog\s*=\s*on\b", re.MULTILINE)
RE_RUNTIME_WATCHDOG = re.compile(r"^\s*RuntimeWatchdogSec\s*=\s*[1-9]", re.MULTILINE)


def get_pi_model() -> str:
    """Retorna la cadena del modelo de Raspberry Pi desde device-tree (o vacío si no aplica)."""
    if not sys.platform.startswith("linux"):
        return ""
    for p in ("/proc/device-tree/model", "/sys/firmware/devicetree/base/model"):
        try:
            if os.path.exists(p):
                with open(p, "r", encoding="utf-8", errors="ignore") as f:
                    return f.read().replace("\x00", "").strip()
        except Exception:
            pass
    return ""


def is_raspberry_pi() -> bool:
    """Verifica si el sistema se está ejecutando en una Raspberry Pi."""
    if not sys.platform.startswith("linux"):
        return False
    if "raspberry pi" in get_pi_model().lower():
        return True
    try:
        if os.path.exists("/proc/cpuinfo"):
            with open("/proc/cpuinfo", "r", encoding="utf-8", errors="ignore") as f:
                if "raspberry" in f.read().lower():
                    return True
    except Exception:
        pass
    return False


def has_dual_hdmi() -> bool:
    """
    Detecta si el hardware posee doble salida HDMI (Pi 4 / Pi 5) o salida única (Pi 3 / Pi 2 / Zero).
    En entornos de desarrollo/tests fuera de Linux retorna True por compatibilidad.
    """
    if not sys.platform.startswith("linux"):
        return True

    # 1. Evidencia directa del kernel DRM
    if glob.glob("/sys/class/drm/card*-HDMI-A-2/status"):
        return True
    if glob.glob("/sys/class/drm/card*-HDMI-A-1/status"):
        # Existe HDMI-A-1 pero NO HDMI-A-2 -> hardware de 1 solo HDMI (ej. Raspberry Pi 3)
        return False

    # 2. Fallback por modelo de placa
    model = get_pi_model().lower()
    if any(m in model for m in ("raspberry pi 4", "raspberry pi 5", "compute module 4", "compute module 5", "pi 400", "pi 500")):
        return True
    if any(m in model for m in ("raspberry pi 3", "raspberry pi 2", "raspberry pi zero", "raspberry pi model")):
        return False
    return True


def _is_root() -> bool:
    return hasattr(os, "geteuid") and os.geteuid() == 0


def _run_privileged(
    cmd: List[str],
    timeout: float = 10.0,
    input_data: Optional[bytes] = None
) -> subprocess.CompletedProcess:
    """
    Ejecuta un comando de sistema con privilegios de root usando 'sudo -n' si el proceso
    actual no es root (ej. cuando se invoca desde app.py como usuario 'pi').
    """
    full_cmd = list(cmd)
    if sys.platform.startswith("linux") and not _is_root() and shutil.which("sudo"):
        full_cmd = ["sudo", "-n"] + full_cmd

    return subprocess.run(
        full_cmd,
        input=input_data,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=timeout,
        check=False
    )


def _write_file_privileged(path: str, content: Union[str, bytes]) -> Tuple[bool, str]:
    """
    Escribe un archivo directamente si el usuario tiene permisos (ej. root o archivos temporales de test),
    o automáticamente vía 'sudo -n tee' en Linux cuando falla por PermissionError.
    """
    raw_bytes = content.encode("utf-8") if isinstance(content, str) else content
    try:
        with open(path, "wb") as f:
            f.write(raw_bytes)
        return True, ""
    except PermissionError as pe:
        if sys.platform.startswith("linux") and shutil.which("sudo"):
            try:
                res = _run_privileged(["tee", path], timeout=10.0, input_data=raw_bytes)
                if res.returncode == 0:
                    return True, ""
                err = res.stderr.decode("utf-8", errors="ignore").strip()
                return False, f"No se pudo escribir {path} con sudo: {err or f'código {res.returncode}'}"
            except Exception as e:
                return False, f"Error ejecutando sudo tee en {path}: {e}"
        return False, f"Permiso denegado escribiendo {path}: {pe}"
    except Exception as e:
        return False, f"Error escribiendo {path}: {e}"


def _mkdir_privileged(path: str) -> Tuple[bool, str]:
    """Crea un directorio (recursivamente) usando sudo si es necesario."""
    try:
        os.makedirs(path, exist_ok=True)
        return True, ""
    except PermissionError as pe:
        if sys.platform.startswith("linux") and shutil.which("sudo"):
            try:
                res = _run_privileged(["mkdir", "-p", path], timeout=5.0)
                if res.returncode == 0:
                    return True, ""
                err = res.stderr.decode("utf-8", errors="ignore").strip()
                return False, f"No se pudo crear {path}: {err}"
            except Exception as e:
                return False, f"Error creando {path}: {e}"
        return False, f"Permiso denegado creando {path}: {pe}"
    except Exception as e:
        return False, f"Error creando {path}: {e}"


def get_boot_config_paths() -> Tuple[Optional[str], Optional[str]]:
    """
    Detecta las rutas activas de config.txt y cmdline.txt.
    Compatible con Debian Bookworm (Pi 5/4/3 64-bit en /boot/firmware/) y Bullseye/legacy (/boot/).
    """
    config_txt = None
    cmdline_txt = None

    for c in ("/boot/firmware/config.txt", "/boot/config.txt"):
        if os.path.exists(c):
            config_txt = c
            break

    for cl in ("/boot/firmware/cmdline.txt", "/boot/cmdline.txt"):
        if os.path.exists(cl):
            cmdline_txt = cl
            break

    return config_txt, cmdline_txt


def _ensure_boot_writable() -> Optional[str]:
    """
    Si la partición de boot (/boot o /boot/firmware) está montada en solo lectura (ro),
    la remonta temporalmente como rw para permitir actualizar configuraciones.
    Retorna el punto de montaje modificado para re-protegerlo posteriormente.
    """
    if not sys.platform.startswith("linux"):
        return None
    for mount_pt in ("/boot/firmware", "/boot"):
        try:
            with open("/proc/mounts", "r", encoding="utf-8", errors="ignore") as f:
                for line in f:
                    parts = line.split()
                    if len(parts) >= 4 and parts[1] == mount_pt and "ro" in parts[3].split(","):
                        _run_privileged(["mount", "-o", "remount,rw", mount_pt], timeout=5.0)
                        return mount_pt
        except Exception:
            pass
    return None


def _restore_boot_ro(mount_pt: Optional[str]) -> None:
    """Restaura el montaje en modo solo lectura si fue modificado."""
    if mount_pt and sys.platform.startswith("linux"):
        try:
            _run_privileged(["mount", "-o", "remount,ro", mount_pt], timeout=5.0)
        except Exception:
            pass


def is_overlayfs_active() -> bool:
    """Detecta si el sistema de archivos raíz (/) está montado actualmente como OverlayFS en RAM."""
    if not sys.platform.startswith("linux"):
        return False
    try:
        with open("/proc/mounts", "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                parts = line.split()
                if len(parts) >= 3 and parts[1] == "/":
                    if "overlay" in parts[0].lower() or "overlay" in parts[2].lower():
                        return True
    except Exception:
        pass
    return False


def is_overlayfs_configured() -> bool:
    """Verifica si OverlayFS está habilitado en raspi-config para el próximo arranque."""
    if shutil.which("raspi-config"):
        try:
            res = _run_privileged(["raspi-config", "nonint", "get_overlayfs"], timeout=3.0)
            return res.returncode == 0 and res.stdout.decode("utf-8", errors="ignore").strip() == "0"
        except Exception:
            pass
    return False


def is_boot_readonly() -> bool:
    """Verifica si la partición de boot está montada como solo lectura."""
    if not sys.platform.startswith("linux"):
        return False
    try:
        with open("/proc/mounts", "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                parts = line.split()
                if len(parts) >= 4 and parts[1] in ("/boot", "/boot/firmware"):
                    options = parts[3].split(",")
                    if "ro" in options:
                        return True
    except Exception:
        pass
    return False


def is_swap_disabled() -> bool:
    """Verifica si no hay memoria swap activa en el sistema."""
    if not sys.platform.startswith("linux"):
        return True
    try:
        with open("/proc/swaps", "r", encoding="utf-8", errors="ignore") as f:
            lines = [l.strip() for l in f if l.strip()]
            return len(lines) <= 1  # Solo cabecera
    except Exception:
        return True


def is_valid_edid(data: bytes) -> bool:
    """Valida que un bloque binario corresponda a un EDID válido (mínimo 128 bytes + cabecera estándar)."""
    return bool(data) and len(data) >= 128 and data[:8] == EDID_MAGIC_HEADER


def read_live_edid(connector: str = "HDMI-A-1") -> Optional[bytes]:
    """Lee el EDID vivo reportado por el kernel DRM para el conector HDMI indicado."""
    if not sys.platform.startswith("linux"):
        return None
    pattern = f"/sys/class/drm/card*-{connector}/edid"
    for edid_path in sorted(glob.glob(pattern)):
        try:
            with open(edid_path, "rb") as f:
                raw = f.read()
            if is_valid_edid(raw):
                return raw
        except Exception:
            pass
    return None


def _normalize_cmdline(raw_content: str) -> str:
    """Garantiza que cmdline.txt permanezca estrictamente en una sola línea limpia."""
    return " ".join(raw_content.replace("\r", " ").replace("\n", " ").split())


def get_system_hardening_status() -> Dict[str, Any]:
    """
    Devuelve un diagnóstico completo sobre las barreras contra corte de fase
    y el estado de handshake/EDID de proyectores.
    """
    overlay_active = is_overlayfs_active()
    overlay_config = is_overlayfs_configured()
    boot_ro = is_boot_readonly()
    swap_off = is_swap_disabled()
    is_rpi = is_raspberry_pi()
    pi_model = get_pi_model()
    dual_hdmi = has_dual_hdmi()

    config_txt, cmdline_txt = get_boot_config_paths()

    # Chequear cmdline.txt
    cmdline_content = ""
    if cmdline_txt and os.path.exists(cmdline_txt):
        try:
            with open(cmdline_txt, "r", encoding="utf-8", errors="ignore") as f:
                cmdline_content = f.read()
        except Exception:
            pass

    fsck_autorepair = "fsck.repair=yes" in cmdline_content
    kms_force_hdmi = bool(RE_HDMI1_D.search(cmdline_content))
    vc4_match = RE_VC4_HOTPLUG.search(cmdline_content)
    vc4_force_hotplug = bool(vc4_match and int(vc4_match.group(1)) in (1, 3))
    edid_locked = bool(RE_EDID_FIRMWARE.search(cmdline_content))

    # Chequear config.txt
    config_content = ""
    if config_txt and os.path.exists(config_txt):
        try:
            with open(config_txt, "r", encoding="utf-8", errors="ignore") as f:
                config_content = f.read()
        except Exception:
            pass

    hdmi_hotplug_forced = "hdmi_force_hotplug=1" in config_content
    hdmi_boost_set = "config_hdmi_boost=" in config_content
    boot_delay_configured = bool(RE_BOOT_DELAY.search(config_content))
    hw_watchdog_dtparam = bool(RE_HW_WATCHDOG.search(config_content))

    hw_watchdog_systemd = False
    for wd_conf in (
        os.path.join(SYSTEMD_WATCHDOG_DIR, SYSTEMD_WATCHDOG_FILENAME),
        "/etc/systemd/system.conf",
    ):
        if os.path.exists(wd_conf):
            try:
                with open(wd_conf, "r", encoding="utf-8", errors="ignore") as f:
                    if RE_RUNTIME_WATCHDOG.search(f.read()):
                        hw_watchdog_systemd = True
                        break
            except Exception:
                pass
    hw_watchdog_configured = hw_watchdog_dtparam and hw_watchdog_systemd

    # Evaluación global de protección contra corte de luz y proyectores
    fully_protected = overlay_active and swap_off and fsck_autorepair
    projectors_hardened = hdmi_hotplug_forced and kms_force_hdmi and vc4_force_hotplug

    if overlay_active:
        sd_status_text = "🛡️ PROTEGIDA (Modo Solo Lectura / OverlayFS Activo)"
        sd_color = "success"
    elif overlay_config:
        sd_status_text = "⏳ PROTECCIÓN PENDIENTE (Reinicio requerido)"
        sd_color = "amber"
    else:
        sd_status_text = "⚠️ MODO ESCRITURA (Vulnerable a corte directo sin soft power)"
        sd_color = "danger"

    if projectors_hardened and edid_locked:
        hdmi_status_text = "✓ HANDSHAKE + EDID BLINDADO (KMS + vc4.force_hotplug + EDID fijo)"
    elif projectors_hardened:
        hdmi_status_text = "✓ HANDSHAKE BLINDADO (KMS + vc4.force_hotplug activos)"
    else:
        hdmi_status_text = "⚠️ HANDSHAKE ESTÁNDAR (Falta blindaje KMS/Hotplug para proyectores)"

    return {
        "is_raspberry_pi": is_rpi,
        "pi_model": pi_model,
        "dual_hdmi": dual_hdmi,
        "overlayfs_active": overlay_active,
        "overlayfs_configured": overlay_config,
        "boot_readonly": boot_ro,
        "swap_disabled": swap_off,
        "fsck_autorepair": fsck_autorepair,
        "boot_delay_configured": boot_delay_configured,
        "hw_watchdog_configured": hw_watchdog_configured,
        "hdmi_hotplug_forced": hdmi_hotplug_forced,
        "hdmi_boost_configured": hdmi_boost_set,
        "hdmi_kms_forced": kms_force_hdmi,
        "vc4_force_hotplug": vc4_force_hotplug,
        "edid_locked": edid_locked,
        "fully_protected": fully_protected,
        "projectors_hardened": projectors_hardened,
        "sd_status_text": sd_status_text,
        "sd_color": sd_color,
        "hdmi_status_text": hdmi_status_text,
        "config_txt_path": config_txt,
        "cmdline_txt_path": cmdline_txt
    }


def configure_boot_resilience(
    boot_delay: Optional[int] = None,
    watchdog_sec: int = 15,
    systemd_conf_dir: Optional[str] = None
) -> Tuple[bool, str]:
    """
    Configura resiliencia de arranque frente a cortes/subidas de térmica en sala de exposición:
    1. 'boot_delay=10' en Pi 3 (o '5' en Pi 4/5) bajo [all] en config.txt: retrasa el inicio
       del kernel para dejar estabilizar la tensión 5V tras el pico de arranque de proyectores y luces.
    2. En Pi 3 (1 HDMI): comenta 'arm_boost=1' para evitar picos de corriente/brown-out en el
       paso de GPU (pantalla multicolor) al kernel ARM.
    3. Hardware Watchdog BCM2835/2837 ('dtparam=watchdog=on' en config.txt + drop-in de systemd
       RuntimeWatchdogSec=15s en /etc/systemd/system.conf.d/kiosk-watchdog.conf): si el sistema
       se cuelga al arrancar o en operación, el hardware reinicia automáticamente la Pi a los 15 s.
    """
    dual = has_dual_hdmi()
    default_delay = 5 if dual else 10
    safe_delay = max(0, min(30, int(default_delay if boot_delay is None else boot_delay)))
    # Límite físico del hardware watchdog Broadcom (bcm2835_wdt): 15 segundos máximo
    safe_wd = max(5, min(15, int(watchdog_sec)))
    target_sd_dir = systemd_conf_dir or SYSTEMD_WATCHDOG_DIR

    config_txt, _ = get_boot_config_paths()
    actions: List[str] = []
    errors: List[str] = []

    # 1. config.txt: boot_delay + dtparam=watchdog=on bajo [all] (+ bajar pico arm_boost en Pi 3)
    if config_txt and os.path.exists(config_txt):
        remounted = _ensure_boot_writable()
        try:
            with open(config_txt, "r", encoding="utf-8", errors="ignore") as f:
                cfg_content = f.read()

            updated_cfg = cfg_content
            changed_cfg = False

            # En Pi 3 (sin doble HDMI), desactivar arm_boost=1 reduce el pico de corriente en boot
            if not dual and re.search(r"^\s*arm_boost\s*=\s*1\b", updated_cfg, flags=re.MULTILINE):
                updated_cfg = re.sub(
                    r"^(\s*)(arm_boost\s*=\s*1\b)",
                    r"\1# \2  # Desactivado por Kiosk Guardian (evita brown-out en Pi 3)",
                    updated_cfg,
                    flags=re.MULTILINE
                )
                actions.append("arm_boost=1 desactivado para reducir pico de consumo al arrancar Pi 3")
                changed_cfg = True

            # Actualizar boot_delay si existe con valor menor al objetivo, o agregarlo bajo [all]
            lines_to_add: List[str] = []
            bd_match = RE_BOOT_DELAY.search(updated_cfg)
            if bd_match:
                if int(bd_match.group(1)) < safe_delay:
                    updated_cfg = RE_BOOT_DELAY.sub(f"boot_delay={safe_delay}", updated_cfg, count=1)
                    actions.append(f"boot_delay actualizado a {safe_delay}s en {os.path.basename(config_txt)}")
                    changed_cfg = True
            else:
                lines_to_add.append(f"boot_delay={safe_delay}")

            if not RE_HW_WATCHDOG.search(updated_cfg):
                lines_to_add.append("dtparam=watchdog=on")

            if lines_to_add:
                block = (
                    "\n[all]\n"
                    "# KIOSK GUARDIAN: Estabilidad de arranque (térmica) y Hardware Watchdog\n"
                    + "\n".join(lines_to_add)
                    + "\n"
                )
                updated_cfg = updated_cfg.rstrip() + "\n" + block
                actions.append(f"{', '.join(lines_to_add)} añadidos bajo [all] en {os.path.basename(config_txt)}")
                changed_cfg = True

            if changed_cfg:
                ok_cf, err_cf = _write_file_privileged(config_txt, updated_cfg)
                if not ok_cf:
                    errors.append(err_cf)
        except Exception as e:
            errors.append(f"Error actualizando {config_txt} con boot_delay/watchdog: {e}")
        finally:
            _restore_boot_ro(remounted)

    # 2. systemd drop-in: RuntimeWatchdogSec=15s + ShutdownWatchdogSec=10min
    run_systemd_write = sys.platform.startswith("linux") or (systemd_conf_dir is not None)
    if run_systemd_write:
        ok_dir, err_dir = _mkdir_privileged(target_sd_dir)
        if not ok_dir:
            errors.append(err_dir)
        else:
            wd_path = os.path.join(target_sd_dir, SYSTEMD_WATCHDOG_FILENAME)
            wd_content = (
                "# Kiosk Guardian: Hardware Watchdog automático (BCM2835/2837/2711)\n"
                "[Manager]\n"
                f"RuntimeWatchdogSec={safe_wd}s\n"
                "ShutdownWatchdogSec=10min\n"
            )
            need_write = True
            if os.path.exists(wd_path):
                try:
                    with open(wd_path, "r", encoding="utf-8", errors="ignore") as f:
                        if f.read() == wd_content:
                            need_write = False
                except Exception:
                    pass
            if need_write:
                ok_wd, err_wd = _write_file_privileged(wd_path, wd_content)
                if ok_wd:
                    actions.append(f"Watchdog de hardware systemd ({safe_wd}s) configurado en {wd_path}")
                else:
                    errors.append(err_wd)

    if errors:
        return False, "Error configurando boot_delay/watchdog: " + "; ".join(errors)
    if not actions:
        return True, f"Resiliencia de arranque (boot_delay={safe_delay} y Hardware Watchdog {safe_wd}s) ya estaba activa."
    return True, "; ".join(actions)


def enable_phase_cut_protection() -> Tuple[bool, str]:
    """
    Aplica todas las barreras necesarias para que la Raspberry Pi pueda apagarse
    directamente desde la térmica/fase sin riesgo alguno de corrupción de la SD:
    1. Desactiva Swap para evitar escrituras en flash.
    2. Configura systemd-journald en modo volátil (logs en RAM).
    3. Agrega auto-reparación no interactiva en cmdline.txt (fsck.mode=force fsck.repair=yes).
    4. Activa OverlayFS (Root filesystem en RAM) y Boot Read-Only.
    """
    if not sys.platform.startswith("linux"):
        return True, "Simulación: En Raspberry Pi OS se activará OverlayFS (Read-Only) y auto-reparación fsck."

    actions_taken: List[str] = []
    errors: List[str] = []

    # 1. Desactivar Swap
    try:
        if shutil.which("dphys-swapfile"):
            _run_privileged(["dphys-swapfile", "swapoff"], timeout=5.0)
            _run_privileged(["dphys-swapfile", "uninstall"], timeout=5.0)
        _run_privileged(["systemctl", "disable", "dphys-swapfile"], timeout=5.0)
        actions_taken.append("Swap desactivada")
    except Exception:
        pass

    # 2. Configurar journald en RAM
    journald_conf = "/etc/systemd/journald.conf"
    if os.path.exists(journald_conf):
        try:
            with open(journald_conf, "r", encoding="utf-8", errors="ignore") as f:
                j_content = f.read()
            if "Storage=volatile" not in j_content:
                j_content = re.sub(r"^#?Storage=.*", "Storage=volatile", j_content, flags=re.MULTILINE)
                if "Storage=volatile" not in j_content:
                    j_content += "\nStorage=volatile\nRuntimeMaxUse=16M\n"
                ok_j, err_j = _write_file_privileged(journald_conf, j_content)
                if ok_j:
                    actions_taken.append("Logs en RAM (journald volátil)")
                else:
                    errors.append(err_j)
        except Exception as e:
            errors.append(f"Error leyendo journald.conf: {e}")

    # 3. cmdline.txt: agregar fsck.mode=force fsck.repair=yes fastboot
    _, cmdline_txt = get_boot_config_paths()
    if cmdline_txt and os.path.exists(cmdline_txt):
        remounted = _ensure_boot_writable()
        try:
            with open(cmdline_txt, "r", encoding="utf-8", errors="ignore") as f:
                line = _normalize_cmdline(f.read())
            modified = False
            for opt in ("fsck.mode=force", "fsck.repair=yes", "fastboot"):
                if opt not in line:
                    line = f"{line} {opt}".strip()
                    modified = True
            if modified:
                ok_cl, err_cl = _write_file_privileged(cmdline_txt, line + "\n")
                if ok_cl:
                    actions_taken.append("Auto-reparación fsck agregada a cmdline.txt")
                else:
                    errors.append(err_cl)
        except Exception as e:
            errors.append(f"Error modificando cmdline.txt: {e}")
        finally:
            _restore_boot_ro(remounted)

    # 3b. Resiliencia de arranque ante picos de térmica (boot_delay + Hardware Watchdog 15s)
    ok_res, msg_res = configure_boot_resilience(watchdog_sec=15)
    if ok_res:
        actions_taken.append(msg_res)
    else:
        errors.append(msg_res)

    # 4. Habilitar OverlayFS y Boot Read-Only vía raspi-config (timeout 300s porque reconstruye initramfs en Pi 3)
    if shutil.which("raspi-config"):
        try:
            r1 = _run_privileged(["raspi-config", "nonint", "enable_overlayfs"], timeout=300.0)
            _run_privileged(["raspi-config", "nonint", "enable_bootro"], timeout=30.0)
            if r1.returncode == 0:
                actions_taken.append("OverlayFS activado (Modo Solo Lectura)")
            else:
                err_txt = r1.stderr.decode("utf-8", errors="ignore").strip()
                errors.append(f"raspi-config enable_overlayfs falló: {err_txt or r1.returncode}")
        except Exception as e:
            errors.append(f"Error habilitando OverlayFS vía raspi-config: {e}")

    if not actions_taken and errors:
        return False, "❌ No se pudo aplicar el blindaje de fase:\n" + "\n".join(f"• {e}" for e in errors)

    msg = (
        "✅ BARRERAS DE APAGADO POR FASE APLICADAS:\n"
        + "\n".join(f"• {a}" for a in actions_taken)
    )
    if errors:
        msg += "\n\n⚠️ Advertencias:\n" + "\n".join(f"• {e}" for e in errors)
    msg += "\n\n⚠️ IMPORTANTE: Reiniciá la Raspberry Pi para que la tarjeta SD quede 100% blindada en modo solo lectura."
    return True, msg


def disable_phase_cut_protection() -> Tuple[bool, str]:
    """
    Desactiva temporalmente el OverlayFS para entrar en 'Modo Mantenimiento',
    permitiendo guardar nuevos videos o cambiar configuraciones del sistema.
    """
    if not sys.platform.startswith("linux"):
        return True, "Simulación: En Raspberry Pi OS se desactivará OverlayFS para permitir escritura."

    if not shutil.which("raspi-config"):
        return False, "raspi-config no encontrado en este sistema."

    try:
        _run_privileged(["raspi-config", "nonint", "disable_bootro"], timeout=30.0)
        r2 = _run_privileged(["raspi-config", "nonint", "disable_overlayfs"], timeout=300.0)
        if r2.returncode == 0:
            return True, (
                "🔓 MODO MANTENIMIENTO PROGRAMADO:\n"
                "• OverlayFS se desactivará en el próximo arranque.\n"
                "• Podrás actualizar videos, configuraciones y software de forma permanente.\n\n"
                "⚠️ Reiniciá la Raspberry Pi para aplicar el modo de lectura/escritura."
            )
        return False, f"Error desactivando OverlayFS: {r2.stderr.decode('utf-8', errors='ignore')}"
    except Exception as e:
        return False, f"Excepción al desactivar OverlayFS: {e}"


def capture_and_lock_projector_edid(
    connector: str = "HDMI-A-1",
    firmware_dir: str = "/lib/firmware",
    edid_bytes: Optional[bytes] = None,
    update_initramfs: bool = True
) -> Tuple[bool, str]:
    """
    Captura el EDID real del proyector conectado (mientras da imagen), lo guarda en
    /lib/firmware/edid/projector-hdmi1.bin, actualiza el initramfs en Bookworm para evitar
    errores ENOENT (-2) en arranque temprano, e inyecta drm.edid_firmware=... en cmdline.txt.
    Esto elimina las pantallas negras en proyectores que permanecen siempre encendidos.
    """
    raw_edid = edid_bytes if edid_bytes is not None else read_live_edid(connector)
    if not is_valid_edid(raw_edid or b""):
        return (
            False,
            f"No se detectó un EDID válido activo en {connector}. "
            "Ejecutá esta captura cuando el proyector esté mostrando imagen para fijar su EDID."
        )

    rel_path = f"{EDID_FIRMWARE_SUBDIR}/{EDID_DEFAULT_FILENAME}"
    target_dir = os.path.join(firmware_dir, EDID_FIRMWARE_SUBDIR)
    target_file = os.path.join(firmware_dir, rel_path)

    ok_dir, err_dir = _mkdir_privileged(target_dir)
    if not ok_dir:
        return False, err_dir

    ok_w, err_w = _write_file_privileged(target_file, raw_edid)
    if not ok_w:
        return False, err_w

    # En Raspberry Pi OS Bookworm/Trixie (64-bit con auto_initramfs=1), el kernel carga vc4 desde initramfs:
    # debemos incluir /lib/firmware/edid/*.bin en el initramfs antes de activar drm.edid_firmware.
    update_initramfs_bin = shutil.which("update-initramfs")
    if not update_initramfs_bin and os.path.exists("/usr/sbin/update-initramfs"):
        update_initramfs_bin = "/usr/sbin/update-initramfs"
    if update_initramfs and sys.platform.startswith("linux") and update_initramfs_bin:
        hooks_dir = os.path.dirname(INITRAMFS_EDID_HOOK_PATH)
        if os.path.isdir(hooks_dir):
            hook_script = (
                "#!/bin/sh\n"
                "PREREQ=\"\"\n"
                "prereqs() { echo \"$PREREQ\"; }\n"
                "case \"$1\" in prereqs) prereqs; exit 0;; esac\n"
                ". /usr/share/initramfs-tools/hook-functions\n"
                "if [ -d /lib/firmware/edid ]; then\n"
                "    for f in /lib/firmware/edid/*.bin; do\n"
                "        [ -f \"$f\" ] && copy_file firmware \"$f\"\n"
                "    done\n"
                "fi\n"
            )
            ok_h, err_h = _write_file_privileged(INITRAMFS_EDID_HOOK_PATH, hook_script)
            if not ok_h:
                return False, f"EDID guardado en {target_file}, pero falló hook initramfs: {err_h}"
            _run_privileged(["chmod", "0755", INITRAMFS_EDID_HOOK_PATH], timeout=5.0)
            initramfs_cmd = [update_initramfs_bin, "-u"]
            if hasattr(os, "uname"):
                initramfs_cmd.extend(["-k", os.uname().release])
            try:
                res_init = _run_privileged(initramfs_cmd, timeout=300.0)
            except subprocess.TimeoutExpired:
                return (
                    False,
                    f"EDID guardado en {target_file}, pero 'update-initramfs' excedió el tiempo límite (300s). "
                    "No se agregó drm.edid_firmware a cmdline.txt para evitar fallo de arranque."
                )
            if res_init.returncode != 0:
                err_i = res_init.stderr.decode("utf-8", errors="ignore").strip()
                return (
                    False,
                    f"EDID guardado en {target_file}, pero 'update-initramfs -u' falló ({err_i}). "
                    "No se agregó drm.edid_firmware a cmdline.txt para evitar fallo de arranque."
                )

    _, cmdline_txt = get_boot_config_paths()
    if not cmdline_txt or not os.path.exists(cmdline_txt):
        return False, f"EDID guardado en {target_file}, pero no se encontró cmdline.txt."

    remounted = _ensure_boot_writable()
    try:
        with open(cmdline_txt, "r", encoding="utf-8", errors="ignore") as f:
            content = _normalize_cmdline(f.read())

        edid_param = f"drm.edid_firmware={connector}:{rel_path}"
        token_re = re.compile(rf"\bdrm\.edid_firmware={re.escape(connector)}:[^\s]+")
        if token_re.search(content):
            new_content = token_re.sub(edid_param, content)
        else:
            new_content = f"{content} {edid_param}".strip()

        ok_cl, err_cl = _write_file_privileged(cmdline_txt, new_content + "\n")
        if not ok_cl:
            return False, err_cl
    except Exception as e:
        return False, f"Error actualizando {cmdline_txt} con EDID: {e}"
    finally:
        _restore_boot_ro(remounted)

    return True, f"EDID del proyector capturado ({len(raw_edid)} bytes) y bloqueado en {target_file} ({edid_param})"


def apply_projector_handshake_fix(
    resolution: str = "1920x1080@60",
    lock_edid: bool = True
) -> Tuple[bool, str]:
    """
    Aplica configuración de kernel (KMS/DRM) y firmware para solucionar el handshake con proyectores:
    - En cmdline.txt (crítico en Raspberry Pi OS 64-bit / vc4-kms-v3d):
      * Inyecta 'vc4.force_hotplug=1' (Pi 3 / 1 HDMI) o 'vc4.force_hotplug=3' (Pi 4/5 / 2 HDMI).
      * Fuerza salida digital permanentemente activa ('video=HDMI-A-1:1920x1080@60D').
        La 'D' obliga al driver DRM a mantener el reloj TMDS encendido aunque el proyector esté
        en standby o no responda al HPD durante el reinicio.
      * Si 'lock_edid=True' y hay un proyector dando imagen con EDID válido, captura y congela
        su EDID en /lib/firmware/edid/projector-hdmi1.bin + initramfs + drm.edid_firmware.
    - En config.txt (bajo sección '[all]' para que no quede atrapado en [pi4]/[cm4]):
      * Activa 'hdmi_force_hotplug=1', 'hdmi_drive=2' y 'config_hdmi_boost=7' para la etapa
        temprana de bootloader/firmware y cables largos.
    """
    config_txt, cmdline_txt = get_boot_config_paths()
    dual = has_dual_hdmi()
    hotplug_mask = "3" if dual else "1"
    actions: List[str] = []
    notes: List[str] = []
    errors: List[str] = []
    remounted = _ensure_boot_writable()

    try:
        # 1. Configurar cmdline.txt (KMS DRM force hotplug + digital display)
        if cmdline_txt and os.path.exists(cmdline_txt):
            try:
                with open(cmdline_txt, "r", encoding="utf-8", errors="ignore") as f:
                    orig_content = _normalize_cmdline(f.read())

                content = orig_content
                target_hotplug = f"vc4.force_hotplug={hotplug_mask}"
                if RE_VC4_HOTPLUG.search(content):
                    content = RE_VC4_HOTPLUG.sub(target_hotplug, content)
                else:
                    content = f"{content} {target_hotplug}".strip()

                target_h1 = f"video=HDMI-A-1:{resolution}D"
                if RE_HDMI1_TOKEN.search(content):
                    content = RE_HDMI1_TOKEN.sub(target_h1, content)
                else:
                    content = f"{content} {target_h1}".strip()

                if dual:
                    target_h2 = f"video=HDMI-A-2:{resolution}D"
                    if RE_HDMI2_TOKEN.search(content):
                        content = RE_HDMI2_TOKEN.sub(target_h2, content)
                    else:
                        content = f"{content} {target_h2}".strip()

                if content != orig_content:
                    ok_cl, err_cl = _write_file_privileged(cmdline_txt, content + "\n")
                    if ok_cl:
                        ports_txt = "HDMI-A-1 + HDMI-A-2" if dual else "HDMI-A-1"
                        actions.append(
                            f"KMS DRM forzado ({target_hotplug}, {ports_txt}:{resolution}D) en {os.path.basename(cmdline_txt)}"
                        )
                    else:
                        errors.append(err_cl)
            except Exception as e:
                errors.append(f"Error procesando cmdline.txt: {e}")

        # 2. Configurar config.txt (Firmware HDMI Hotplug & Boost bajo [all])
        if config_txt and os.path.exists(config_txt):
            try:
                with open(config_txt, "r", encoding="utf-8", errors="ignore") as f:
                    cfg_content = f.read()

                if dual:
                    block = (
                        "\n[all]\n"
                        "# ========================================================\n"
                        "# KIOSK GUARDIAN: Handshake Proyectores (Anti-Pantalla Negra)\n"
                        "# ========================================================\n"
                        "hdmi_force_hotplug=1\n"
                        "hdmi_force_hotplug:0=1\n"
                        "hdmi_force_hotplug:1=1\n"
                        "hdmi_drive=2\n"
                        "hdmi_drive:0=2\n"
                        "hdmi_drive:1=2\n"
                        "config_hdmi_boost=7\n"
                        "config_hdmi_boost:0=7\n"
                        "config_hdmi_boost:1=7\n"
                        "hdmi_group=1\n"
                        "hdmi_mode=16\n"
                        "hdmi_group:0=1\n"
                        "hdmi_mode:0=16\n"
                        "hdmi_group:1=1\n"
                        "hdmi_mode:1=16\n"
                        "disable_overscan=1\n"
                        "# ========================================================\n"
                    )
                else:
                    block = (
                        "\n[all]\n"
                        "# ========================================================\n"
                        "# KIOSK GUARDIAN: Handshake Proyectores Pi 3 (Anti-Pantalla Negra)\n"
                        "# ========================================================\n"
                        "hdmi_force_hotplug=1\n"
                        "hdmi_drive=2\n"
                        "config_hdmi_boost=4\n"
                        "hdmi_group=1\n"
                        "hdmi_mode=16\n"
                        "disable_overscan=1\n"
                        "# ========================================================\n"
                    )

                new_cfg = cfg_content
                action_cfg = ""
                if "KIOSK GUARDIAN: Handshake Proyectores" not in cfg_content:
                    new_cfg = cfg_content.rstrip() + "\n" + block
                    action_cfg = f"HDMI Hotplug + Boost (7) bajo [all] inyectado en {os.path.basename(config_txt)}"
                elif "config_hdmi_boost" not in cfg_content:
                    boost_lines = (
                        "\n[all]\nconfig_hdmi_boost=7\nconfig_hdmi_boost:0=7\nconfig_hdmi_boost:1=7\n"
                        if dual else
                        "\n[all]\nconfig_hdmi_boost=7\n"
                    )
                    new_cfg = cfg_content.rstrip() + boost_lines
                    action_cfg = "config_hdmi_boost=7 bajo [all] añadido para cables largos de proyectores"

                if new_cfg != cfg_content:
                    ok_cf, err_cf = _write_file_privileged(config_txt, new_cfg)
                    if ok_cf:
                        actions.append(action_cfg)
                    else:
                        errors.append(err_cf)
            except Exception as e:
                errors.append(f"Error procesando config.txt: {e}")
    finally:
        _restore_boot_ro(remounted)

    # 3. Configurar resiliencia de arranque (boot_delay 10s en Pi 3 / 5s en Pi 4/5 + Hardware Watchdog 15s)
    if not errors:
        ok_res, msg_res = configure_boot_resilience(watchdog_sec=15)
        if ok_res and "ya estaba activa" not in msg_res:
            actions.append(msg_res)
        elif not ok_res:
            notes.append(msg_res)

    # 4. Opcional: Capturar y fijar el EDID vivo del proyector si está conectado y entregando EDID válido
    if lock_edid and sys.platform.startswith("linux") and not errors:
        live_edid = read_live_edid("HDMI-A-1")
        if live_edid:
            ok_edid, msg_edid = capture_and_lock_projector_edid("HDMI-A-1", edid_bytes=live_edid)
            if ok_edid:
                actions.append(msg_edid)
            else:
                notes.append(msg_edid)
        else:
            notes.append(
                "No se leyó EDID vivo en HDMI-A-1 en este momento (se aplicó vc4.force_hotplug + modo digital D). "
                "Cuando el proyector dé imagen, podés volver a ejecutar el blindaje para fijar también su EDID."
            )

    if errors:
        return (
            False,
            "❌ Error aplicando ajustes de handshake HDMI (verificá permisos sudo / partición /boot):\n"
            + "\n".join(f"• {e}" for e in errors)
        )

    if not actions:
        if not sys.platform.startswith("linux"):
            return True, "Simulación: Parámetros de handshake HDMI configurados para proyectores."
        base_msg = "La configuración de handshake KMS, vc4.force_hotplug y boost HDMI ya se encuentra activa."
        if notes:
            base_msg += "\n\nℹ️ Nota:\n" + "\n".join(f"• {n}" for n in notes)
        return True, base_msg

    msg = (
        "🎬 AJUSTES DE HANDSHAKE HDMI APLICADOS:\n"
        + "\n".join(f"• {a}" for a in actions)
    )
    if notes:
        msg += "\n\nℹ️ Nota:\n" + "\n".join(f"• {n}" for n in notes)
    msg += "\n\n✓ Reiniciá la Raspberry Pi para que el kernel KMS aplique la señal HDMI continua."
    return True, msg


def _reactivate_hdmi_outputs() -> None:
    """
    Re-activa salidas HDMI en vivo según el hardware (1 o 2 salidas) y el entorno gráfico
    (Wayland vía wlr-randr o X11 vía xrandr). Evita fallos en Pi 3 al no exigir HDMI-2.
    """
    if not sys.platform.startswith("linux"):
        return

    dual = has_dual_hdmi()
    if dual:
        try:
            from core.dual_display import enable_dual_hdmi_mirror
            enable_dual_hdmi_mirror()
            return
        except Exception:
            pass

    # Hardware de 1 sola salida HDMI (ej. Raspberry Pi 3)
    if shutil.which("wlr-randr"):
        for out_name in ("HDMI-A-1", "HDMI-1"):
            try:
                r = subprocess.run(
                    ["wlr-randr", "--output", out_name, "--on"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=2.5
                )
                if r.returncode == 0:
                    break
            except Exception:
                pass

    if shutil.which("xrandr"):
        env = dict(os.environ)
        env.setdefault("DISPLAY", ":0")
        for out_name in ("HDMI-1", "HDMI-A-1"):
            try:
                r = subprocess.run(
                    ["xrandr", "--output", out_name, "--auto"],
                    env=env,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=2.5
                )
                if r.returncode == 0:
                    break
            except Exception:
                pass


class HDMIWatchdog:
    """
    Watchdog en vivo que supervisa las salidas HDMI (HDMI-A-1 y, en Pi 4/5, HDMI-A-2).
    Si un proyector se enciende con retraso, pierde sincronismo o arranca con el conector
    conectado pero sin modo activo, re-ejecuta automáticamente la reactivación de salida
    (wlr-randr en Wayland y xrandr en X11) para restablecer la imagen de inmediato.
    """
    def __init__(self, check_interval: float = 3.0, on_reconnect_callback=None):
        self.check_interval = check_interval
        self.on_reconnect_callback = on_reconnect_callback
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._last_states: Dict[str, str] = {}

    def start(self):
        if not sys.platform.startswith("linux"):
            return
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run, daemon=True, name="HDMIWatchdog")
        self._thread.start()

    def stop(self):
        self._stop_event.set()
        if self._thread:
            self._thread.join(timeout=1.0)
            self._thread = None

    def _run(self):
        if not sys.platform.startswith("linux"):
            return

        last_reconnect_time = 0.0

        while not self._stop_event.is_set():
            try:
                changed = False
                now = time.time()
                status_files = sorted(glob.glob("/sys/class/drm/card*-HDMI-A-*/status"))
                for sf in status_files:
                    try:
                        with open(sf, "r", encoding="utf-8", errors="ignore") as f:
                            st = f.read().strip().lower()
                        prev = self._last_states.get(sf)
                        if prev is not None and prev != st and st == "connected":
                            # Cambio de estado detectado (disconnected -> connected)
                            changed = True
                        self._last_states[sf] = st

                        # Si está conectado pero el archivo 'mode' está vacío, re-armar salida
                        if st == "connected":
                            mode_path = os.path.join(os.path.dirname(sf), "mode")
                            if os.path.exists(mode_path):
                                with open(mode_path, "r", encoding="utf-8", errors="ignore") as mf:
                                    current_mode = mf.read().strip()
                                if not current_mode:
                                    changed = True
                    except Exception:
                        pass

                # Cooldown de 8 segundos entre re-activaciones para evitar sobrecarga
                if changed and (now - last_reconnect_time > 8.0):
                    last_reconnect_time = now
                    print("[HDMIWatchdog] Cambio o modo vacío en proyector/HDMI detectado. Re-activando salidas...")
                    _reactivate_hdmi_outputs()
                    if self.on_reconnect_callback:
                        try:
                            self.on_reconnect_callback()
                        except Exception:
                            pass

            except Exception:
                pass

            self._stop_event.wait(self.check_interval)


def _cli():
    import argparse
    import json

    parser = argparse.ArgumentParser(
        description="Kiosk Guardian CLI: Diagnóstico y blindaje HDMI/EDID y corte de fase para Raspberry Pi."
    )
    parser.add_argument("--status", action="store_true", help="Muestra el diagnóstico JSON actual.")
    parser.add_argument("--fix-hdmi", action="store_true", help="Aplica blindaje HDMI KMS + vc4.force_hotplug + EDID.")
    parser.add_argument("--resolution", default="1920x1080@60", help="Resolución HDMI forzada (default: 1920x1080@60).")
    parser.add_argument("--no-edid", action="store_true", help="No capturar/fijar EDID al ejecutar --fix-hdmi.")
    parser.add_argument("--capture-edid", action="store_true", help="Captura y bloquea el EDID vivo del proyector.")
    parser.add_argument("--boot-resilience", action="store_true", help="Configura boot_delay=5 y Hardware Watchdog (15s).")
    parser.add_argument("--protect-sd", action="store_true", help="Activa protección OverlayFS / Read-Only.")
    parser.add_argument("--unprotect-sd", action="store_true", help="Desactiva OverlayFS (Modo Mantenimiento).")

    args = parser.parse_args()

    if args.fix_hdmi:
        ok, msg = apply_projector_handshake_fix(resolution=args.resolution, lock_edid=not args.no_edid)
        print(msg)
        sys.exit(0 if ok else 1)
    elif args.capture_edid:
        ok, msg = capture_and_lock_projector_edid()
        print(msg)
        sys.exit(0 if ok else 1)
    elif args.boot_resilience:
        ok, msg = configure_boot_resilience()
        print(msg)
        sys.exit(0 if ok else 1)
    elif args.protect_sd:
        ok, msg = enable_phase_cut_protection()
        print(msg)
        sys.exit(0 if ok else 1)
    elif args.unprotect_sd:
        ok, msg = disable_phase_cut_protection()
        print(msg)
        sys.exit(0 if ok else 1)
    else:
        print(json.dumps(get_system_hardening_status(), indent=2, ensure_ascii=False))


if __name__ == "__main__":
    _cli()
