# SPDX-License-Identifier: GPL-3.0-or-later
"""Verify direct display link default in Gpu.java and render priority in display-relay.c."""

from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
GPU_JAVA = ROOT / "app/src/dev/idroid/panel/Gpu.java"
DISPLAY_RELAY_C = ROOT / "tools/display-relay.c"


def extract_block(source: str, signature: str) -> str:
    start = source.index(signature)
    brace = source.index("{", start)
    end = brace + 1
    depth = 1
    while depth:
        ch = source[end]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
        end += 1
    return source[start:end]


JAVA_HARNESS = """import java.util.*;

public class DirectDisplayTest {
    __METHOD__

    private static void check(boolean expected, List<String> cmd, String label) {
        boolean actual = shouldUseDirectDisplay(cmd);
        if (actual != expected) {
            throw new AssertionError(label + ": expected " + expected + ", got " + actual);
        }
    }

    public static void main(String[] args) {
        check(false, null, "null cmd");
        check(false, Collections.emptyList(), "empty cmd");
        check(false, Arrays.asList("/app/libgpuhost.so", "-v", "@probe"), "probe without --display");
        check(true, Arrays.asList("/app/libgpuhost.so", "--display", "/app/libidroidrelay.so", "@sock"),
              "normal app boot");
        check(false, Arrays.asList("/app/libgpuhost.so", "--env", "IDROID_DISPLAY_DIRECT=0",
              "--display", "/app/libidroidrelay.so", "@sock"), "explicit disable before --display");
        check(false, Arrays.asList("/app/libgpuhost.so", "--display", "/app/libidroidrelay.so",
              "--env", "IDROID_DISPLAY_DIRECT=0", "@sock"), "explicit disable after --display");
        check(false, Arrays.asList("/app/libgpuhost.so", "--env", "IDROID_DISPLAY_DIRECT=1",
              "--display", "/app/libidroidrelay.so", "@sock"), "explicit 1 left to gpu-host");
        check(true, Arrays.asList("/app/libgpuhost.so", "--env", "OTHER=IDROID_DISPLAY_DIRECT=0",
              "--display", "/app/libidroidrelay.so", "@sock"), "unrelated env var containing substring");
        check(true, Arrays.asList("/app/libgpuhost.so", "--env", "IDROID_DISPLAY_DIRECT_EXTRA=0",
              "--display", "/app/libidroidrelay.so", "@sock"), "env prefix mismatch");
        check(false, Arrays.asList("/app/libgpuhost.so", "--display", "libidroidrelay.so", "@sock"),
              "relative relay path");
        check(false, Arrays.asList("/app/libgpuhost.so", "--display", "/bin/sh /libidroidrelay.so", "@sock"),
              "whitespace in relay path");
        check(false, Arrays.asList("/app/libgpuhost.so", "--display", "/app/libidroidrelay.so\\t", "@sock"),
              "tab in relay path");
        check(false, Arrays.asList("/app/libgpuhost.so", "--display", "/app/xlibidroidrelay.so", "@sock"),
              "basename mismatch");
        check(false, Arrays.asList("/app/libgpuhost.so", "--display"), "trailing --display without value");
        check(true, Arrays.asList("/app/libgpuhost.so", "--display", "/app/libidroidrelay.so", "--env"),
              "trailing --env without value");
        check(false, Arrays.asList("/app/libgpuhost.so", "--env", "--display", "/app/libidroidrelay.so", "@sock"),
              "--display consumed as --env value");
    }
}
"""


class GpuDirectDisplayTest(unittest.TestCase):
    def test_gpu_java_enables_direct_display_in_launch(self):
        source = GPU_JAVA.read_text(encoding="utf-8")
        self.assertIn("static boolean shouldUseDirectDisplay(List<String> cmd)", source)
        launch = extract_block(source, "private static Process launch(List<String> cmd")
        self.assertRegex(
            launch,
            r'if\s*\(\s*shouldUseDirectDisplay\s*\(\s*cmd\s*\)\s*\)\s*'
            r'b\.environment\(\)\.put\(\s*"IDROID_DISPLAY_DIRECT"\s*,\s*"1"\s*\)\s*;',
        )

    def test_gpu_java_parses_display_and_env_tokens_accurately(self):
        source = GPU_JAVA.read_text(encoding="utf-8")
        helper = extract_block(source, "static boolean shouldUseDirectDisplay(List<String> cmd)")
        self.assertRegex(helper, r'"--display"\.equals\(|equals\("--display"\)')
        self.assertRegex(helper, r'"--env"\.equals\(|equals\("--env"\)')
        self.assertIn('startsWith("/")', helper)
        self.assertIn('endsWith("/libidroidrelay.so")', helper)
        self.assertIn('startsWith("IDROID_DISPLAY_DIRECT=")', helper)
        self.assertTrue(
            "isWhitespace" in helper or ("' '" in helper and "'\\t'" in helper),
            "shouldUseDirectDisplay must reject whitespace in --display path",
        )
        self.assertNotIn('cmd.contains("IDROID_DISPLAY_DIRECT', helper)

    def test_gpu_java_helper_behavior_when_jdk_available(self):
        source = GPU_JAVA.read_text(encoding="utf-8")
        helper = extract_block(source, "static boolean shouldUseDirectDisplay(List<String> cmd)")
        if not (shutil.which("javac") and shutil.which("java")):
            # Fallback static sanity: ensure loop advances past option values with ++i / i++
            self.assertRegex(helper, r'\+\+i|i\+\+|i\s*\+=\s*2')
            return
        with tempfile.TemporaryDirectory() as tmp:
            java_file = Path(tmp) / "DirectDisplayTest.java"
            java_file.write_text(JAVA_HARNESS.replace("__METHOD__", helper), encoding="utf-8")
            subprocess.run(["javac", "--release", "8", "-d", tmp, str(java_file)], check=True, timeout=30)
            subprocess.run(["java", "-cp", tmp, "DirectDisplayTest"], check=True, timeout=30)

    def test_display_relay_sets_render_priority(self):
        source = DISPLAY_RELAY_C.read_text(encoding="utf-8")
        self.assertIn("#include <sys/resource.h>", source)
        main_body = extract_block(source, "int main(int argc, char** argv)")
        host_pos = main_body.index("int host = (int)parsed_fd;")
        prio_match = re.search(r'setpriority\s*\(\s*PRIO_PROCESS\s*,\s*0\s*,\s*-8\s*\)', main_body)
        self.assertIsNotNone(prio_match, "display-relay.c must call setpriority(PRIO_PROCESS, 0, -8)")
        sock_pos = main_body.index("socket(AF_UNIX")
        self.assertGreater(prio_match.start(), host_pos)
        self.assertLess(prio_match.start(), sock_pos)


if __name__ == "__main__":
    unittest.main()
