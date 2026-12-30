# SPDX-License-Identifier: GPL-3.0-or-later
"""Verify default thermal-guarded --home-cores and --adaptive-phase boot flags and opt-outs."""

from pathlib import Path
import re
import unittest


ROOT = Path(__file__).resolve().parents[2]
PANEL = ROOT / "app/src/dev/idroid/panel"
KERNEL = ROOT / "kernel"


class BootPerfFlagsContractTest(unittest.TestCase):
    def setUp(self) -> None:
        self.main_cpp = (KERNEL / "main.cpp").read_text(encoding="utf-8")
        self.kernel_java = (PANEL / "Kernel.java").read_text(encoding="utf-8")
        self.boot_stats = (PANEL / "BootStats.java").read_text(encoding="utf-8")

    def test_main_cpp_supports_opt_out_flags(self) -> None:
        usage_m = re.search(r"void usage\(\)\s*\{[\s\S]*?\n\}", self.main_cpp)
        self.assertIsNotNone(usage_m)
        usage_body = usage_m.group(0)
        self.assertIn("[--no-home-cores]", usage_body)
        self.assertIn("[--no-adaptive-phase]", usage_body)

        self.assertRegex(
            self.main_cpp,
            r'else\s+if\s*\(\s*!strcmp\(\s*argv\[i\]\s*,\s*"--no-home-cores"\s*\)\s*\)\s*home_placement\s*=\s*false\s*;',
        )
        self.assertRegex(
            self.main_cpp,
            r'else\s+if\s*\(\s*!strcmp\(\s*argv\[i\]\s*,\s*"--no-adaptive-phase"\s*\)\s*\)\s*iokit::g_adaptive_phase\s*=\s*false\s*;',
        )

    def test_boot_stats_option_widths_and_has_option(self) -> None:
        width_m = re.search(r"static int optionWidth\(String arg\)[\s\S]*?\n    \}", self.boot_stats)
        self.assertIsNotNone(width_m)
        width_body = width_m.group(0)
        self.assertIn('"--home-cores".equals(arg)', width_body)
        self.assertIn('"--no-home-cores".equals(arg)', width_body)
        self.assertIn('"--adaptive-phase".equals(arg)', width_body)
        self.assertIn('"--no-adaptive-phase".equals(arg)', width_body)

        has_m = re.search(
            r"static boolean hasOption\(java\.util\.List<String> args,\s*String\.\.\. flags\)[\s\S]*?\n    \}",
            self.boot_stats,
        )
        self.assertIsNotNone(has_m)
        has_body = has_m.group(0)
        self.assertIn('"--".equals(option)', has_body)
        self.assertIn("optionWidth(option)", has_body)

    def test_kernel_java_enables_defaults_with_opt_out_guards(self) -> None:
        boot_m = re.search(r"private static State boot\(Context c, boolean safe\)[\s\S]*?\n    \}", self.kernel_java)
        self.assertIsNotNone(boot_m)
        boot_body = boot_m.group(0)

        self.assertRegex(
            boot_body,
            r'!safe\s*&&\s*!cpuDisplay\s*&&\s*device\.ios\(\)\s*&&\s*program\.isEmpty\(\)\s*'
            r'&&\s*!BootStats\.hasOption\(extra,\s*"--home-cores",\s*"--no-home-cores"\)[\s\S]{0,80}?cmd\.add\("--home-cores"\)',
        )
        self.assertRegex(
            boot_body,
            r'!safe\s*&&\s*!cpuDisplay\s*&&\s*(?:android\.os\.)?Build\.VERSION\.SDK_INT\s*>=\s*33\s*&&\s*program\.isEmpty\(\)\s*'
            r'&&\s*!BootStats\.hasOption\(extra,\s*"--adaptive-phase",\s*"--no-adaptive-phase",\s*"--no-frame-pace",\s*"--glass-lead"\)[\s\S]{0,80}?cmd\.add\("--adaptive-phase"\)',
        )


if __name__ == "__main__":
    unittest.main()
