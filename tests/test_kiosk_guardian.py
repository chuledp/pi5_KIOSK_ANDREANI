"""
Tests unitarios para Kiosk Guardian (Protección de Fase / Read-Only & Handshake/EDID Proyectores).
"""

import os
import sys
import tempfile
import unittest
from unittest.mock import patch

from core.kiosk_guardian import (
    EDID_MAGIC_HEADER,
    HDMIWatchdog,
    apply_projector_handshake_fix,
    capture_and_lock_projector_edid,
    configure_boot_resilience,
    disable_phase_cut_protection,
    enable_phase_cut_protection,
    get_boot_config_paths,
    get_system_hardening_status,
    is_boot_readonly,
    is_overlayfs_active,
    is_overlayfs_configured,
    is_raspberry_pi,
    is_swap_disabled,
    is_valid_edid,
)


class TestKioskGuardian(unittest.TestCase):
    def test_status_structure(self):
        status = get_system_hardening_status()
        self.assertIsInstance(status, dict)
        for key in (
            "is_raspberry_pi",
            "pi_model",
            "dual_hdmi",
            "overlayfs_active",
            "swap_disabled",
            "boot_delay_configured",
            "hw_watchdog_configured",
            "vc4_force_hotplug",
            "edid_locked",
            "sd_status_text",
            "hdmi_status_text",
            "fully_protected",
            "projectors_hardened",
        ):
            self.assertIn(key, status)

    def test_apply_projector_handshake_dual_hdmi_pi5(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            cfg_path = os.path.join(tmp_dir, "config.txt")
            cmd_path = os.path.join(tmp_dir, "cmdline.txt")

            with open(cfg_path, "w", encoding="utf-8") as f:
                f.write("# Config inicial\n[pi4]\nmax_framebuffers=2\n")
            with open(cmd_path, "w", encoding="utf-8") as f:
                f.write("console=serial0,115200 console=tty1 root=PARTUUID=1234 fsck.repair=yes rootwait")

            with patch("core.kiosk_guardian.get_boot_config_paths", return_value=(cfg_path, cmd_path)), \
                 patch("core.kiosk_guardian.has_dual_hdmi", return_value=True), \
                 patch("core.kiosk_guardian.SYSTEMD_WATCHDOG_DIR", os.path.join(tmp_dir, "system.conf.d")):
                ok, msg = apply_projector_handshake_fix("1920x1080@60", lock_edid=False)
                self.assertTrue(ok)
                self.assertIn("HANDSHAKE", msg)

                with open(cmd_path, "r", encoding="utf-8") as f:
                    cmd_res = f.read()
                self.assertEqual(len(cmd_res.strip().splitlines()), 1)
                self.assertIn("vc4.force_hotplug=3", cmd_res)
                self.assertIn("video=HDMI-A-1:1920x1080@60D", cmd_res)
                self.assertIn("video=HDMI-A-2:1920x1080@60D", cmd_res)

                with open(cfg_path, "r", encoding="utf-8") as f:
                    cfg_res = f.read()
                self.assertIn("[all]", cfg_res)
                self.assertIn("hdmi_force_hotplug=1", cfg_res)
                self.assertIn("hdmi_drive=2", cfg_res)
                self.assertIn("config_hdmi_boost=7", cfg_res)

    def test_apply_projector_handshake_single_hdmi_pi3(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            cfg_path = os.path.join(tmp_dir, "config.txt")
            cmd_path = os.path.join(tmp_dir, "cmdline.txt")

            with open(cfg_path, "w", encoding="utf-8") as f:
                f.write("# Config Pi 3\narm_boost=1\n[cm4]\notg_mode=1\n")
            # Caso con PARTUUID (contiene 'D') y video=HDMI-A-1 sin bandera 'D'
            with open(cmd_path, "w", encoding="utf-8") as f:
                f.write("console=tty1 root=PARTUUID=ABCD-02 video=HDMI-A-1:1920x1080@60 rootwait")

            with patch("core.kiosk_guardian.get_boot_config_paths", return_value=(cfg_path, cmd_path)), \
                 patch("core.kiosk_guardian.has_dual_hdmi", return_value=False), \
                 patch("core.kiosk_guardian.SYSTEMD_WATCHDOG_DIR", os.path.join(tmp_dir, "system.conf.d")):
                # Antes de aplicar, NO debe dar falso positivo por la 'D' de PARTUUID
                st_before = get_system_hardening_status()
                self.assertFalse(st_before["hdmi_kms_forced"])
                self.assertFalse(st_before["vc4_force_hotplug"])
                self.assertFalse(st_before["projectors_hardened"])

                ok, msg = apply_projector_handshake_fix("1920x1080@60", lock_edid=False)
                self.assertTrue(ok)

                with open(cmd_path, "r", encoding="utf-8") as f:
                    cmd_res = f.read()
                self.assertEqual(len(cmd_res.strip().splitlines()), 1)
                self.assertIn("vc4.force_hotplug=1", cmd_res)
                self.assertIn("video=HDMI-A-1:1920x1080@60D", cmd_res)
                self.assertNotIn("HDMI-A-2", cmd_res)

                with open(cfg_path, "r", encoding="utf-8") as f:
                    cfg_res = f.read()
                self.assertIn("[all]", cfg_res)
                self.assertIn("hdmi_force_hotplug=1", cfg_res)
                self.assertIn("config_hdmi_boost=4", cfg_res)
                self.assertIn("boot_delay=10", cfg_res)
                self.assertIn("dtparam=watchdog=on", cfg_res)
                self.assertIn("# arm_boost=1", cfg_res)
                self.assertNotIn("hdmi_force_hotplug:1=1", cfg_res)

                st_after = get_system_hardening_status()
                self.assertTrue(st_after["hdmi_kms_forced"])
                self.assertTrue(st_after["vc4_force_hotplug"])
                self.assertTrue(st_after["projectors_hardened"])

    def test_capture_and_lock_edid(self):
        fake_edid = EDID_MAGIC_HEADER + (b"\x01" * 120)
        self.assertTrue(is_valid_edid(fake_edid))
        self.assertFalse(is_valid_edid(b"not-an-edid"))

        with tempfile.TemporaryDirectory() as tmp_dir:
            fw_dir = os.path.join(tmp_dir, "firmware")
            cfg_path = os.path.join(tmp_dir, "config.txt")
            cmd_path = os.path.join(tmp_dir, "cmdline.txt")
            with open(cfg_path, "w", encoding="utf-8") as f:
                f.write("[all]\n")
            with open(cmd_path, "w", encoding="utf-8") as f:
                f.write("console=tty1 root=PARTUUID=1234 rootwait\n")

            with patch("core.kiosk_guardian.get_boot_config_paths", return_value=(cfg_path, cmd_path)):
                ok, msg = capture_and_lock_projector_edid(
                    connector="HDMI-A-1",
                    firmware_dir=fw_dir,
                    edid_bytes=fake_edid,
                    update_initramfs=False
                )
                self.assertTrue(ok, msg)
                saved_path = os.path.join(fw_dir, "edid", "projector-hdmi1.bin")
                self.assertTrue(os.path.isfile(saved_path))
                with open(saved_path, "rb") as f:
                    self.assertEqual(f.read(), fake_edid)
                with open(cmd_path, "r", encoding="utf-8") as f:
                    cmd_res = f.read()
                self.assertIn("drm.edid_firmware=HDMI-A-1:edid/projector-hdmi1.bin", cmd_res)
                self.assertEqual(len(cmd_res.strip().splitlines()), 1)

    def test_configure_boot_resilience(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            cfg_path = os.path.join(tmp_dir, "config.txt")
            cmd_path = os.path.join(tmp_dir, "cmdline.txt")
            sd_dir = os.path.join(tmp_dir, "system.conf.d")
            with open(cfg_path, "w", encoding="utf-8") as f:
                f.write("# Pi 3 config\n[pi4]\nmax_framebuffers=2\n")
            with open(cmd_path, "w", encoding="utf-8") as f:
                f.write("console=tty1 rootwait\n")

            with patch("core.kiosk_guardian.get_boot_config_paths", return_value=(cfg_path, cmd_path)):
                ok, msg = configure_boot_resilience(boot_delay=5, watchdog_sec=15, systemd_conf_dir=sd_dir)
                self.assertTrue(ok, msg)

                with open(cfg_path, "r", encoding="utf-8") as f:
                    cfg_res = f.read()
                self.assertIn("[all]", cfg_res)
                self.assertIn("boot_delay=5", cfg_res)
                self.assertIn("dtparam=watchdog=on", cfg_res)

                wd_file = os.path.join(sd_dir, "kiosk-watchdog.conf")
                self.assertTrue(os.path.isfile(wd_file))
                with open(wd_file, "r", encoding="utf-8") as f:
                    wd_res = f.read()
                self.assertIn("RuntimeWatchdogSec=15s", wd_res)
                self.assertIn("ShutdownWatchdogSec=10min", wd_res)

    def test_phase_cut_protection_call(self):
        with patch("core.kiosk_guardian.sys.platform", "darwin"):
            ok, msg = enable_phase_cut_protection()
            self.assertTrue(ok)
            self.assertIsInstance(msg, str)

            ok_dis, msg_dis = disable_phase_cut_protection()
            self.assertIsInstance(ok_dis, bool)
            self.assertIsInstance(msg_dis, str)

    def test_hdmi_watchdog_lifecycle(self):
        watchdog = HDMIWatchdog(check_interval=0.2)
        watchdog.start()
        if sys.platform.startswith("linux"):
            self.assertIsNotNone(watchdog._thread)
            self.assertTrue(watchdog._thread.is_alive())
        else:
            self.assertIsNone(watchdog._thread)
        watchdog.stop()
        self.assertIsNone(watchdog._thread)


if __name__ == "__main__":
    unittest.main()
