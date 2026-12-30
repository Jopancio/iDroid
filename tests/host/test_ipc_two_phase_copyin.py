# SPDX-License-Identifier: GPL-3.0-or-later
import pathlib
import re
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[2]
IPC_CPP = ROOT / "kernel" / "ipc.cpp"


def strip_cpp_comments(text: str) -> str:
    return re.sub(r"//.*?$|/\*.*?\*/", "", text, flags=re.S | re.M)


def extract_block(text: str, marker: str) -> str:
    idx = text.find(marker)
    if idx == -1:
        raise AssertionError(f"marker not found: {marker!r}")
    brace = text.find("{", idx)
    if brace == -1:
        raise AssertionError(f"opening brace not found after: {marker!r}")
    depth = 0
    for pos in range(brace, len(text)):
        ch = text[pos]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[idx : pos + 1]
    raise AssertionError(f"unmatched brace for: {marker!r}")


class TestIpcTwoPhaseCopyin(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.raw = IPC_CPP.read_text(encoding="utf-8")
        cls.code = strip_cpp_comments(cls.raw)

    def test_staged_symbols_exist(self) -> None:
        self.assertIn("struct StagedMsg", self.code)
        self.assertRegex(self.code, r"uint64_t\s+stage_task_msg\s*\(")
        self.assertRegex(self.code, r"uint64_t\s+commit_staged_msg\s*\(")

    def test_commit_staged_msg_avoids_faults_allocs_and_audit_lock(self) -> None:
        body = extract_block(self.code, "uint64_t commit_staged_msg(")
        for forbidden in (
            "trap::copy_in",
            "shm::alloc_raw",
            "shm::make",
            "audit_auid_of",
            "free_msg_storage",
            "destroy_msg",
            "shm::free",
        ):
            self.assertNotIn(
                forbidden,
                body,
                f"commit_staged_msg must not call {forbidden} under ipc::g->lock",
            )

    def test_commit_staged_msg_clears_deallocs_and_releases_rights_on_error(self) -> None:
        body = extract_block(self.code, "uint64_t commit_staged_msg(")
        self.assertIn("staged.deallocs.clear()", body)
        self.assertIn("release_right(", body)
        self.assertIn("drop_send(", body)
        self.assertIn("m->ndesc = 0", body)
        self.assertIn("m->voucher_port = 0", body)
        self.assertIn("m->reply.port = 0", body)
        self.assertIn("staged.msg = nullptr", body)

    def test_staged_msg_dtor_frees_storage_and_restores_ndesc(self) -> None:
        struct_body = extract_block(self.code, "struct StagedMsg")
        self.assertIn("~StagedMsg()", struct_body)
        self.assertIn("free_msg_storage(msg)", struct_body)
        self.assertIn("ndesc_staged", struct_body)
        self.assertIn("msg->ndesc = ndesc_staged", struct_body)

    def test_stage_task_msg_uses_fault_safe_copy_in_and_preserves_error_order(self) -> None:
        body = extract_block(self.code, "uint64_t stage_task_msg(")
        self.assertIn("vm::range_in_guest", body)
        self.assertIn("trap::copy_in", body)
        self.assertIn("scan_msg_descriptors", body)
        self.assertIn("shm::make<Msg>()", body)
        self.assertIn("shm::alloc_raw", body)
        self.assertIn("mem_err_idx", body)
        self.assertIn("scan_err", body)
        self.assertIn("body_err", body)
        self.assertIn("ool_port_names", body)

        # commit_staged_msg must check voucher/local BEFORE scan_err, and descriptor loop BEFORE body_err.
        commit = extract_block(self.code, "uint64_t commit_staged_msg(")
        voucher_pos = commit.find("validate_voucher(")
        local_pos = commit.find("copyin(local,")
        scan_pos = commit.find("staged.scan_err")
        desc_pos = commit.find("staged.mem_err_idx")
        body_pos = commit.find("staged.body_err")
        self.assertTrue(0 <= voucher_pos < local_pos < scan_pos < desc_pos < body_pos)

    def test_mach_msg_stages_outside_ipchold_and_fast_copies_small_body(self) -> None:
        mach_body = extract_block(self.code, "uint64_t mach_msg(")
        send_branch = extract_block(mach_body, "if (a.options & 1)")

        # kKobj and invalid-dest pre-check MUST happen before audit_auid_of and fast_body copy_in
        # so MIG/IOKit kobject calls never touch audit_table()->lock or copy payload bytes.
        first_hold = send_branch.find("IpcHold")
        kobj_pos = send_branch.find("Kind::kKobj")
        audit_pos = send_branch.find("trap::audit_auid_of")
        self.assertNotEqual(first_hold, -1)
        self.assertNotEqual(kobj_pos, -1)
        self.assertNotEqual(audit_pos, -1)
        self.assertLess(first_hold, kobj_pos)
        self.assertLess(kobj_pos, audit_pos)

        # Invalid/dead pre-check must consume dead-name/dead-port refs via copyin identically.
        precheck_slice = send_branch[:audit_pos]
        self.assertIn("copyin(a.remote, remote_disp", precheck_slice)

        # Small non-complex sends pre-copy body onto stack outside IpcHold.
        self.assertIn("uint8_t fast_body[sizeof(Msg::small_body)]", send_branch)
        fast_copy_pos = send_branch.find("trap::copy_in(fast_body")
        self.assertNotEqual(fast_copy_pos, -1)
        self.assertLess(kobj_pos, fast_copy_pos)

        # StagedMsg must be declared strictly outside any IpcHold scope.
        staged_pos = send_branch.find("StagedMsg staged;")
        self.assertNotEqual(staged_pos, -1)
        self.assertLess(staged_pos, first_hold)

        stage_pos = send_branch.find("stage_task_msg(")
        self.assertNotEqual(stage_pos, -1)
        self.assertLess(kobj_pos, stage_pos)

        # Verify audit_auid_of, trap::copy_in(fast_body), and stage_task_msg are all outside IpcHold.
        brace_depth = 0
        hold_depths: list[int] = []
        i = 0
        found_stage = False
        found_audit = False
        found_fast_copy = False
        while i < len(send_branch):
            if send_branch.startswith("IpcHold", i):
                hold_depths.append(brace_depth)
            if send_branch.startswith("stage_task_msg(", i):
                found_stage = True
                self.assertEqual(hold_depths, [], "stage_task_msg must not run under IpcHold")
            if send_branch.startswith("trap::audit_auid_of(", i):
                found_audit = True
                self.assertEqual(hold_depths, [], "audit_auid_of must not run under IpcHold")
            if send_branch.startswith("trap::copy_in(fast_body", i):
                found_fast_copy = True
                self.assertEqual(hold_depths, [], "fast_body copy_in must not run under IpcHold")
            ch = send_branch[i]
            if ch == "{":
                brace_depth += 1
            elif ch == "}":
                brace_depth -= 1
                while hold_depths and hold_depths[-1] >= brace_depth:
                    hold_depths.pop()
            i += 1
        self.assertTrue(found_stage)
        self.assertTrue(found_audit)
        self.assertTrue(found_fast_copy)

        # Commit runs inside the send loop, qlimit checks deferred scan_err, and deallocs run after unlock.
        self.assertIn("commit_staged_msg(", send_branch)
        self.assertIn("staged.scan_err", send_branch)
        self.assertIn("staged.deallocs.run()", send_branch)


if __name__ == "__main__":
    unittest.main()
