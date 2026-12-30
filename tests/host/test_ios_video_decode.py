# SPDX-License-Identifier: GPL-3.0-or-later
"""Verify default hardware AVC/HEVC decode, multi-session, and IOSurface video transfer on iPhone."""

from pathlib import Path
import re
import unittest


ROOT = Path(__file__).resolve().parents[2]
PANEL = ROOT / "app/src/dev/idroid/panel"
KERNEL = ROOT / "kernel"


class IosVideoDecodeContractTest(unittest.TestCase):
    def setUp(self) -> None:
        self.avc_h = (KERNEL / "avc.h").read_text(encoding="utf-8")
        self.avc_cpp = (KERNEL / "avc.cpp").read_text(encoding="utf-8")
        self.bsd_cpp = (KERNEL / "bsd.cpp").read_text(encoding="utf-8")
        self.video_link = (PANEL / "VideoDecoderLink.java").read_text(encoding="utf-8")
        self.kernel_java = (PANEL / "Kernel.java").read_text(encoding="utf-8")
        self.boot_stats = (PANEL / "BootStats.java").read_text(encoding="utf-8")

    def test_avc_header_defines_surfaces_admitted(self) -> None:
        self.assertRegex(
            self.avc_h,
            r"inline\s+std::atomic<bool>\s+surfaces_admitted\s*\{\s*false\s*\}\s*;",
        )

    def test_bsd_open_bridge_records_surfaces_admitted(self) -> None:
        m = re.search(r"Sys open_bridge\([\s\S]*?\n\}", self.bsd_cpp)
        self.assertIsNotNone(m)
        body = m.group(0)
        self.assertRegex(
            body,
            r"avc::surfaces_admitted\.store\(\s*\(\w+\s*&\s*avc::kSurfaces\)\s*!=\s*0\s*,\s*std::memory_order_release\s*\)",
        )
        # Mixed-version compatibility: kSurfaces remains strictly required on macOS only.
        self.assertIn("if (avc::active.mac) required |= avc::kSurfaces;", self.bsd_cpp)

    def test_bsd_send_video_surface_allows_ios(self) -> None:
        m = re.search(r"Sys send_video_surface\([\s\S]*?\n\}", self.bsd_cpp)
        self.assertIsNotNone(m)
        body = m.group(0)
        self.assertNotIn("avc::active.mac", body)
        self.assertIn("if (!avc::registered.load() || !arg) return Sys::fail(d::EINVAL_);", body)
        # Existing security checks must remain intact.
        self.assertIn("SO_PEERCRED", body)
        self.assertIn("iosurface::ram_pixels", body)
        self.assertIn("gpu::surface_ram", body)

    def test_avc_cpp_loads_and_negotiates_surfaces_on_ios(self) -> None:
        load_m = re.search(r"bool load\(unsigned codec\)[\s\S]*?\n  \}", self.avc_cpp)
        self.assertIsNotNone(load_m)
        load_body = load_m.group(0)
        self.assertNotIn("if (active.mac)", load_body)
        self.assertIn('symbol<decltype(CVPixelBufferGetIOSurface)>("CVPixelBufferGetIOSurface")', load_body)
        self.assertIn('symbol<decltype(IOSurfaceGetID)>("IOSurfaceGetID")', load_body)
        self.assertIn('symbol<decltype(ioctl)>("ioctl")', load_body)

        cfg_m = re.search(r"bool configure\(\)[\s\S]*?\n  \}", self.avc_cpp)
        self.assertIsNotNone(cfg_m)
        cfg_body = cfg_m.group(0)
        self.assertRegex(
            cfg_body,
            r"surfaces\s*=\s*\(active\.mac\s*\|\|\s*surfaces_admitted\.load\(std::memory_order_acquire\)\)\s*&&\s*"
            r"api\.CVPixelBufferGetIOSurface\s*&&\s*api\.IOSurfaceGetID\s*&&\s*api\.ioctl\s*;",
        )

    def test_video_decoder_link_multisession_surfaces_and_filtering(self) -> None:
        self.assertRegex(self.video_link, r"static\s+final\s+int\s+MAX_SESSIONS\s*=\s*4\s*;")
        self.assertIn("current.size() >= MAX_SESSIONS", self.video_link)
        self.assertNotIn("current.size() >= (mac ? 2 : 1)", self.video_link)

        self.assertNotIn('if (stream.surfaces && !mac) throw new IOException("Unexpected surface request");', self.video_link)

        for_boot = re.search(r"static VideoDecoderLink forBoot\([\s\S]*?\n    \}", self.video_link)
        self.assertIsNotNone(for_boot)
        for_boot_body = for_boot.group(0)
        self.assertIn("requested.removeIf(flag -> !link.supportsFlag(flag));", for_boot_body)
        self.assertNotIn("if (mac) requested.removeIf", for_boot_body)

        caps = re.search(r"private static int capabilities\(boolean mac\)[\s\S]*?\n    \}", self.video_link)
        self.assertIsNotNone(caps)
        caps_body = caps.group(0)
        self.assertRegex(
            caps_body,
            r"if\s*\(\s*mac\s*\|\|\s*\(mask\s*&\s*\(AvcProtocol\.AVC\s*\|\s*AvcProtocol\.HEVC\)\)\s*!=\s*0\s*\)\s*\{?\s*mask\s*\|=\s*AvcProtocol\.SURFACES\s*;",
        )

    def test_boot_stats_recognizes_no_video_decoder(self) -> None:
        m = re.search(r"static int optionWidth\(String arg\)[\s\S]*?\n    \}", self.boot_stats)
        self.assertIsNotNone(m)
        self.assertIn('"--no-video-decoder".equals(arg)', m.group(0))

    def test_kernel_java_defaults_and_opt_out(self) -> None:
        take = re.search(r"private static java\.util\.List<String> takeDecoderOptions\([\s\S]*?\n    \}", self.kernel_java)
        self.assertIsNotNone(take)
        take_body = take.group(0)
        self.assertIn('"--no-video-decoder"', take_body)

        boot = re.search(r"private static State boot\(Context c, boolean safe\)[\s\S]*?\n    \}", self.kernel_java)
        self.assertIsNotNone(boot)
        boot_body = boot.group(0)
        self.assertIn('"--avc-decoder"', boot_body)
        self.assertIn('"--hevc-decoder"', boot_body)
        self.assertIn("device == Device.PHONE && !safe && program.isEmpty()", boot_body)
        self.assertIn("VideoDecoderLink.forBoot(home,", boot_body)


if __name__ == "__main__":
    unittest.main()
