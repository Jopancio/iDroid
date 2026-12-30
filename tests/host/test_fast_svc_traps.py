# SPDX-License-Identifier: GPL-3.0-or-later
import pathlib
import re
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[2]
ENTRY_S = ROOT / "kernel" / "entry.S"
PROC_CPP = ROOT / "kernel" / "proc.cpp"
SIGNALS_CPP = ROOT / "kernel" / "signals.cpp"
SIGNALS_H = ROOT / "kernel" / "signals.h"
IPC_H = ROOT / "kernel" / "ipc.h"
TRAP_NAMES = ROOT / "kernel" / "gen" / "trap_names.inc"


def strip_c_comments(text: str) -> str:
    return re.sub(r"//.*?$|/\*.*?\*/", "", text, flags=re.S | re.M)


def extract_asm_func(text: str, name: str) -> str:
    m = re.search(rf"^{re.escape(name)}:\s*\n(.*?)\.size\s+{re.escape(name)},", text, flags=re.S | re.M)
    if not m:
        raise AssertionError(f"asm function {name!r} not found")
    return m.group(1)


def extract_asm_block(text: str, label: str, end_labels: tuple[str, ...]) -> str:
    m = re.search(rf"^{re.escape(label)}:\s*\n", text, flags=re.M)
    if not m:
        raise AssertionError(f"label {label!r} not found")
    rest = text[m.end() :]
    end = len(rest)
    for stop in end_labels:
        sm = re.search(rf"^{re.escape(stop)}:\s*$", rest, flags=re.M)
        if sm and sm.start() < end:
            end = sm.start()
    return rest[:end]


class TestFastSvcTraps(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.entry_raw = ENTRY_S.read_text(encoding="utf-8")
        cls.entry = strip_c_comments(cls.entry_raw)
        cls.fast_svc = extract_asm_func(cls.entry, "idroid_fast_svc_entry")
        cls.fast_entry = cls.fast_svc.split(".Lfast_svc_slow:", 1)[0]
        cls.proc = strip_c_comments(PROC_CPP.read_text(encoding="utf-8"))
        cls.signals = strip_c_comments(SIGNALS_CPP.read_text(encoding="utf-8"))
        cls.signals_h = strip_c_comments(SIGNALS_H.read_text(encoding="utf-8"))
        cls.ipc_h = strip_c_comments(IPC_H.read_text(encoding="utf-8"))
        cls.trap_names = TRAP_NAMES.read_text(encoding="utf-8")

    def test_trap_numbers_match_generated_table(self) -> None:
        task_self = int(re.search(r"\bM_task_self_trap\s*=\s*(\d+)", self.trap_names).group(1))
        host_self = int(re.search(r"\bM_host_self_trap\s*=\s*(\d+)", self.trap_names).group(1))
        getpid = int(re.search(r"\bB_getpid\s*=\s*(\d+)", self.trap_names).group(1))

        self.assertEqual((task_self, host_self, getpid), (28, 29, 20))
        self.assertRegex(self.fast_entry, rf"\badd\s+[xw]15,\s*[xw]16,\s*#{task_self}\b")
        self.assertRegex(self.fast_entry, rf"\badd\s+[xw]15,\s*[xw]16,\s*#{host_self}\b")
        # B_getpid must check the full 64-bit x16 so 0x80000000 platform calls or
        # negative Mach traps cannot falsely match.
        self.assertRegex(
            self.fast_entry,
            rf"\b(?:sub\s+x15,\s*x16,\s*#{getpid}\s*\n\s*cbz\s+x15,\s*\.Lfast_|cmp\s+x16,\s*#{getpid}\s*\n\s*b\.eq\s+\.Lfast_)",
        )
        # Entry dispatch must load full 64-bit x16 from TH_TMP16.
        self.assertRegex(self.fast_entry, r"\bldr\s+x16,\s*\[x17,\s*#TH_TMP16\]")

    def test_dispatch_preserves_nzcv_before_slow_path(self) -> None:
        # Must not clobber guest NZCV with cmp/adds/subs/ands before jumping to .Lfast_svc_slow.
        pre_pending = self.fast_entry.split(".Lfast_pending_check:", 1)[0]
        self.assertNotRegex(pre_pending, r"\b(cmp|cmn|tst|adds|subs|ands|bics)\b")

    def test_return_constants_match_ipc_header(self) -> None:
        k_task = int(re.search(r"\bkTaskName\s*=\s*(0x[0-9a-fA-F]+|\d+)", self.ipc_h).group(1), 0)
        k_host = int(re.search(r"\bkHostName\s*=\s*(0x[0-9a-fA-F]+|\d+)", self.ipc_h).group(1), 0)
        self.assertEqual((k_task, k_host), (0x103, 0x203))

        task_blk = extract_asm_block(
            self.fast_entry, ".Lfast_task_self", (".Lfast_host_self", ".Lfast_getpid", ".Lfast_svc_ret")
        )
        host_blk = extract_asm_block(
            self.fast_entry, ".Lfast_host_self", (".Lfast_getpid", ".Lfast_svc_ret")
        )
        self.assertRegex(task_blk, rf"\bmov\s+x0,\s*#0x{k_task:x}\b")
        self.assertRegex(host_blk, rf"\bmov\s+x0,\s*#0x{k_host:x}\b")
        # task_self and host_self must leave NZCV untouched.
        self.assertNotRegex(task_blk, r"\bmsr\s+nzcv\b|\b(cmp|cmn|tst|adds|subs|ands|bics)\b")
        self.assertNotRegex(host_blk, r"\bmsr\s+nzcv\b|\b(cmp|cmn|tst|adds|subs|ands|bics)\b")

    def test_getpid_loads_pid_bails_nonpositive_and_clears_carry(self) -> None:
        getpid_blk = extract_asm_block(self.fast_entry, ".Lfast_getpid", (".Lfast_svc_ret",))
        self.assertRegex(getpid_blk, r"\badrp\s+x15,\s*g_fast_guest_pid\b")
        self.assertRegex(getpid_blk, r"\bldrsw\s+x(?:0|15),\s*\[x15,\s*:lo12:g_fast_guest_pid\]")
        self.assertRegex(getpid_blk, r"\bcbz\s+w(?:0|15),\s*\.Lfast_svc_slow\b")
        self.assertRegex(getpid_blk, r"\btbnz\s+w(?:0|15),\s*#31,\s*\.Lfast_svc_slow\b")
        # Sys::ok(pid) in kernel/trap.cpp sets x0 = pid and x1 = 0.
        self.assertRegex(getpid_blk, r"\bmov\s+x1,\s*xzr\b")
        # Clear carry bit 29 (C) in NZCV on BSD success using valid immediate AND (not BIC #imm).
        self.assertRegex(getpid_blk, r"\bmrs\s+x15,\s*nzcv\b")
        self.assertRegex(getpid_blk, r"\band\s+x15,\s*x15,\s*#~\(1\s*<<\s*29\)")
        self.assertRegex(getpid_blk, r"\bmsr\s+nzcv,\s*x15\b")
        # AArch64 has no immediate form of general-purpose BIC.
        self.assertNotRegex(self.entry, r"\bbic\s+[xw]\d+,\s*[xw]\d+,\s*#")
        # Guest x0 must not be clobbered before the <= 0 bailout.
        if re.search(r"\bldrsw\s+x0,", getpid_blk):
            self.fail("getpid must check g_fast_guest_pid <= 0 before overwriting guest x0")

    def test_shared_pending_work_checks_and_trivial_gate(self) -> None:
        # All three trivial traps must gate on g_fast_trivial_svc and go through the
        # exact same pending-work bailout checks as .Lfast_time.
        for sym in (
            "g_fast_trivial_svc",
            "g_fast_time_mode",
            "TH_SUSPEND",
            "g_task_hold",
            "g_need_reap_children",
            "g_sigchld_autoreap",
            "TH_PENDING_SIGS",
            "g_pending_guest_sigs",
            "TH_SIGMASK",
        ):
            self.assertIn(sym, self.fast_entry, f"missing {sym} in fast-svc entry")

        trivial_gate = extract_asm_block(
            self.fast_entry, ".Lfast_check_trivial", (".Lfast_pending_check",)
        )
        self.assertRegex(trivial_gate, r"\badrp\s+x15,\s*g_fast_trivial_svc\b")
        self.assertRegex(trivial_gate, r"\bldrb\s+w15,\s*\[x15,\s*:lo12:g_fast_trivial_svc\]")
        self.assertRegex(trivial_gate, r"\bcbz\s+w15,\s*\.Lfast_svc_slow\b")

        # Shared pending check must precede .Lfast_time, .Lfast_task_self, .Lfast_host_self, .Lfast_getpid.
        pending_pos = self.fast_entry.find(".Lfast_pending_check:")
        self.assertNotEqual(pending_pos, -1)
        for lbl in (".Lfast_time:", ".Lfast_task_self:", ".Lfast_host_self:", ".Lfast_getpid:"):
            pos = self.fast_entry.find(lbl)
            self.assertNotEqual(pos, -1, f"missing {lbl}")
            self.assertGreater(pos, pending_pos, f"{lbl} must follow .Lfast_pending_check:")

        # Return epilogue must restore x15, x16, and branch through x17.
        ret_blk = extract_asm_block(self.fast_entry, ".Lfast_svc_ret", ())
        self.assertRegex(ret_blk, r"\bldr\s+x15,\s*\[x17,\s*#TH_TMP15\]")
        self.assertRegex(ret_blk, r"\bldr\s+x16,\s*\[x17,\s*#TH_TMP16\]")
        self.assertRegex(ret_blk, r"\bldr\s+x17,\s*\[x17,\s*#TH_FAST_MC\s*\+\s*MC_PC\]")
        self.assertRegex(ret_blk, r"\bbr\s+x17\b")

    def test_fast_guest_pid_exported_and_updated(self) -> None:
        self.assertRegex(
            self.proc,
            r'extern\s+"C"\s+__attribute__\(\(visibility\("hidden"\)\)\)\s+int32_t\s+g_fast_guest_pid\s*=\s*0\s*;',
        )
        # Updated in init_first, spawn child, fork child, and exec.
        stores = re.findall(r"__atomic_store_n\(&g_fast_guest_pid,", self.proc)
        self.assertGreaterEqual(len(stores), 4, f"expected >= 4 g_fast_guest_pid stores, got {len(stores)}")

    def test_fast_trivial_svc_exported_and_gated(self) -> None:
        self.assertRegex(
            self.signals,
            r'extern\s+"C"\s+__attribute__\(\(visibility\("hidden"\)\)\)\s+uint8_t\s+g_fast_trivial_svc\s*=\s*0\s*;',
        )
        self.assertIn("void update_fast_trivial_svc();", self.signals_h)
        fn_m = re.search(r"void\s+update_fast_trivial_svc\s*\(\)\s*\{([^}]*)\}", self.signals)
        self.assertIsNotNone(fn_m)
        body = fn_m.group(1)
        self.assertIn("!log_on(Log::kTrap)", body)
        self.assertIn("!log_on(Log::kEnter)", body)
        self.assertIn("!g_nprobes", body)
        self.assertIn("__atomic_store_n(&g_fast_trivial_svc", body)

        # Must be called on probe/log/fork/exec/init transitions.
        calls = re.findall(r"\bupdate_fast_trivial_svc\(\)", self.signals)
        self.assertGreaterEqual(len(calls), 5, f"expected >= 5 calls in signals.cpp, got {len(calls)}")


if __name__ == "__main__":
    unittest.main()
