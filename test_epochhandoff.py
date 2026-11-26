# -*- coding: utf-8 -*-
"""epochhandoff 的 unittest 套件。

通过子进程驱动 JSON CLI，覆盖：
  * 正常升级路径；
  * 逐一从每个持久化边界（原子动作之间）的盘面镜像恢复；
  * 已自检但寄存器尚未推进的边界；
  * 更高世代替换未确认候选时的中断；
  * 已确认候选先提交、再处理更高世代（含中断）；
  * 重复投递已完成升级与世代回退拒绝；
  * 介质读失败（仅验证步骤、不改盘面、可重试）；
  * 不可信清单拒绝；
  * 回退窗口与回收条件。
"""

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.abspath(__file__))
EPOCH = os.path.join(ROOT, "epochhandoff.py")
DEVICE_CLASS = "workstation-x"

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_MEDIA = 74
EXIT_POWER_LOSS = 75


def run_cli(*args):
    proc = subprocess.run([sys.executable, EPOCH, *args],
                          capture_output=True, text=True)
    try:
        out = json.loads(proc.stdout)
    except json.JSONDecodeError:
        raise AssertionError("CLI 输出不是 JSON。\nargs=%r\nstdout=%s\nstderr=%s"
                             % (args, proc.stdout, proc.stderr))
    return proc.returncode, out


def snapshot_tree(root):
    snap = {}
    for dirpath, _dirnames, filenames in os.walk(root):
        for name in filenames:
            path = os.path.join(dirpath, name)
            rel = os.path.relpath(path, root)
            with open(path, "rb") as fh:
                snap[rel] = hashlib.sha256(fh.read()).hexdigest()
    return snap


class EpochHandoffTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        self.trusted = os.path.join(self.root, "trusted.json")
        self.fw = {}
        for gen in (1, 2, 3):
            path = os.path.join(self.root, "fw-g%d.json" % gen)
            code, out = run_cli("make-firmware", "--out", path,
                                "--manifest-id", "fw-g%d" % gen,
                                "--device-class", DEVICE_CLASS,
                                "--generation", str(gen),
                                "--block-count", "3",
                                "--trust-file", self.trusted)
            self.assertEqual(code, EXIT_OK, out)
            self.fw[gen] = path
        evil = os.path.join(self.root, "fw-evil.json")
        code, out = run_cli("make-firmware", "--out", evil,
                            "--manifest-id", "fw-evil",
                            "--device-class", DEVICE_CLASS,
                            "--generation", "9")
        self.assertEqual(code, EXIT_OK, out)
        self.fw_evil = evil
        self._devices = 0

    def tearDown(self):
        self.tmp.cleanup()

    # -- 辅助 ---------------------------------------------------------------

    def new_device(self):
        self._devices += 1
        disk = os.path.join(self.root, "disk%d" % self._devices)
        code, out = run_cli("init", "--disk", disk,
                            "--device-class", DEVICE_CLASS,
                            "--firmware", self.fw[1],
                            "--trusted", self.trusted)
        self.assertEqual(code, EXIT_OK, out)
        return disk

    def upgrade(self, disk, fw, crash_after=None, read_failures=0):
        args = ["upgrade", "--disk", disk, "--firmware", fw,
                "--trusted", self.trusted,
                "--read-failures", str(read_failures)]
        if crash_after is not None:
            args += ["--crash-after", str(crash_after)]
        return run_cli(*args)

    def recover(self, disk, fw=None):
        args = ["recover", "--disk", disk, "--trusted", self.trusted]
        if fw is not None:
            args += ["--firmware", fw]
        return run_cli(*args)

    def boot(self, disk):
        return run_cli("boot", "--disk", disk, "--trusted", self.trusted)

    def status(self, disk):
        code, out = run_cli("status", "--disk", disk, "--trusted", self.trusted)
        self.assertEqual(code, EXIT_OK, out)
        return out

    def full_upgrade_actions(self, fw):
        """在一次性设备上测出完整升级所需的原子动作总数。"""
        disk = self.new_device()
        code, out = self.upgrade(disk, fw)
        self.assertEqual(code, EXIT_OK, out)
        return out["actions_performed"]

    def boundary_phases(self, fw, total):
        """每个持久化边界（crash-after n）之后的 status 阶段。"""
        phases = []
        for n in range(total):
            disk = self.new_device()
            code, out = self.upgrade(disk, fw, crash_after=n)
            self.assertEqual(code, EXIT_POWER_LOSS, out)
            phases.append(self.status(disk)["phase"])
        return phases

    def assert_final_state(self, disk, generation, preferred, slot):
        st = self.status(disk)
        self.assertEqual(st["register"], generation)
        self.assertEqual(st["preferred"], preferred)
        self.assertEqual(st["phase"], "idle")
        self.assertEqual(st["slots"][slot]["generation"], generation)
        self.assertTrue(st["slots"][slot]["confirmed"])
        self.assertFalse(st["slots"][other_slot(slot)]["manifest_present"])
        code, b = self.boot(disk)
        self.assertEqual(code, EXIT_OK, b)
        self.assertEqual(b["booted"], slot)
        self.assertEqual(b["generation"], generation)
        self.assertFalse(b["fallback"])

    # -- 基本路径 -------------------------------------------------------------

    def test_happy_path_upgrade(self):
        disk = self.new_device()
        code, b = self.boot(disk)
        self.assertEqual(code, EXIT_OK, b)
        self.assertEqual((b["booted"], b["generation"]), ("A", 1))

        code, out = self.upgrade(disk, self.fw[2])
        self.assertEqual(code, EXIT_OK, out)
        self.assertEqual(out["register"], 2)
        self.assertEqual(out["preferred"], "B")
        self.assertEqual(out["phase"], "idle")
        self.assert_final_state(disk, 2, "B", "B")

    def test_recovery_from_every_persistence_boundary(self):
        total = self.full_upgrade_actions(self.fw[2])
        self.assertGreaterEqual(total, 8)
        seen_phases = set()
        for n in range(total):
            disk = self.new_device()
            code, out = self.upgrade(disk, self.fw[2], crash_after=n)
            self.assertEqual(code, EXIT_POWER_LOSS, out)
            self.assertEqual(out["actions_performed"], n)
            # 不变式：任何可断电中间点都保有至少一个合法槽
            code, b = self.boot(disk)
            self.assertEqual(code, EXIT_OK, b)
            self.assertIn(b["generation"], (1, 2))
            seen_phases.add(self.status(disk)["phase"])
            # 恢复（携带相同固件 = 重试）驱动升级完成
            code, r = self.recover(disk, fw=self.fw[2])
            self.assertEqual(code, EXIT_OK, r)
            self.assertEqual(r["register"], 2)
            self.assertEqual(r["phase"], "idle")
            self.assert_final_state(disk, 2, "B", "B")
        # 边界集合中必须包含“已自检但寄存器尚未推进”
        self.assertIn("confirmed_pending_register", seen_phases)
        self.assertIn("candidate_pending_selftest", seen_phases)

    def test_confirmed_pending_register_boundary(self):
        total = self.full_upgrade_actions(self.fw[2])
        phases = self.boundary_phases(self.fw[2], total)
        n_confirm = phases.index("confirmed_pending_register")

        disk = self.new_device()
        code, out = self.upgrade(disk, self.fw[2], crash_after=n_confirm)
        self.assertEqual(code, EXIT_POWER_LOSS, out)
        st = self.status(disk)
        # 已自检但寄存器尚未推进：进度宣称由盘面元数据支持
        self.assertEqual(st["phase"], "confirmed_pending_register")
        self.assertEqual(st["register"], 1)
        self.assertEqual(st["preferred"], "A")
        self.assertTrue(st["slots"]["B"]["confirmed"])
        self.assertEqual(st["slots"]["B"]["selftest_record"]["generation"], 2)
        # 试启动未修改正常引导首选槽；确认前仍可回退到旧槽
        code, b = self.boot(disk)
        self.assertEqual((b["booted"], b["generation"]), ("A", 1))
        # 纯恢复（无需固件）即可完成提交
        code, r = self.recover(disk)
        self.assertEqual(code, EXIT_OK, r)
        self.assertEqual(r["register"], 2)
        self.assert_final_state(disk, 2, "B", "B")

    def test_register_boundary_eliminates_old_generation(self):
        total = self.full_upgrade_actions(self.fw[2])
        n_reg = None
        for n in range(total):
            disk = self.new_device()
            code, out = self.upgrade(disk, self.fw[2], crash_after=n)
            self.assertEqual(code, EXIT_POWER_LOSS, out)
            if self.status(disk)["register"] == 2:
                n_reg = n
                break
        self.assertIsNotNone(n_reg)
        st = self.status(disk)
        # 寄存器已推进而首选槽尚未切换：旧世代失去可引导资格
        self.assertEqual(st["preferred"], "A")
        self.assertFalse(st["slots"]["A"]["bootable"])
        code, b = self.boot(disk)
        self.assertEqual(code, EXIT_OK, b)
        self.assertEqual((b["booted"], b["generation"]), ("B", 2))
        self.assertTrue(b["fallback"])
        code, r = self.recover(disk)
        self.assertEqual(code, EXIT_OK, r)
        self.assert_final_state(disk, 2, "B", "B")

    def test_rollback_window_and_reclaim_conditions(self):
        total = self.full_upgrade_actions(self.fw[2])
        phases = self.boundary_phases(self.fw[2], total)
        n_candidate = phases.index("candidate_pending_selftest")

        disk = self.new_device()
        code, out = self.upgrade(disk, self.fw[2], crash_after=n_candidate)
        self.assertEqual(code, EXIT_POWER_LOSS, out)
        st = self.status(disk)
        # 确认前：旧槽完好（不允许回收），首选槽未变，可回退
        self.assertTrue(st["slots"]["A"]["manifest_present"])
        self.assertEqual(st["preferred"], "A")
        code, b = self.boot(disk)
        self.assertEqual((b["booted"], b["generation"]), ("A", 1))
        # 完成后：旧槽被回收
        code, r = self.recover(disk, fw=self.fw[2])
        self.assertEqual(code, EXIT_OK, r)
        st = self.status(disk)
        self.assertFalse(st["slots"]["A"]["manifest_present"])
        self.assertEqual(st["slots"]["A"]["files"], [])

    # -- 更高世代替换 ---------------------------------------------------------

    def test_higher_generation_replaces_unconfirmed_candidate(self):
        total = self.full_upgrade_actions(self.fw[2])
        phases = self.boundary_phases(self.fw[2], total)
        n_manifest = phases.index("candidate_pending_selftest")

        # 先测出替换运行（g2 候选未确认时投递 g3）的动作总数
        disk = self.new_device()
        code, out = self.upgrade(disk, self.fw[2], crash_after=n_manifest)
        self.assertEqual(code, EXIT_POWER_LOSS, out)
        code, out = self.upgrade(disk, self.fw[3])
        self.assertEqual(code, EXIT_OK, out)
        total_replace = out["actions_performed"]
        self.assertEqual(out["register"], 3)
        self.assert_final_state(disk, 3, "B", "B")

        # 逐一在替换过程的每个持久化边界断电并恢复
        for m in range(total_replace):
            disk = self.new_device()
            code, out = self.upgrade(disk, self.fw[2], crash_after=n_manifest)
            self.assertEqual(code, EXIT_POWER_LOSS, out)
            code, out = self.upgrade(disk, self.fw[3], crash_after=m)
            self.assertEqual(code, EXIT_POWER_LOSS, out)
            self.assertEqual(out["actions_performed"], m)
            code, b = self.boot(disk)
            self.assertEqual(code, EXIT_OK, b)
            # 早期边界旧槽可引导；靠后的边界替换可能已提交完成
            self.assertIn(b["generation"], (1, 3))
            code, r = self.recover(disk, fw=self.fw[3])
            self.assertEqual(code, EXIT_OK, r)
            self.assertEqual(r["register"], 3)
            self.assert_final_state(disk, 3, "B", "B")

    def test_confirmed_candidate_commits_before_higher_generation(self):
        total = self.full_upgrade_actions(self.fw[2])
        phases = self.boundary_phases(self.fw[2], total)
        n_confirm = phases.index("confirmed_pending_register")

        # 已确认候选 + 更高世代请求：先提交 g2，再安装 g3
        disk = self.new_device()
        code, out = self.upgrade(disk, self.fw[2], crash_after=n_confirm)
        self.assertEqual(code, EXIT_POWER_LOSS, out)
        code, out = self.upgrade(disk, self.fw[3])
        self.assertEqual(code, EXIT_OK, out)
        total_combined = out["actions_performed"]
        # g2 提交到 B 槽，g3 随后装入 A 槽
        self.assert_final_state(disk, 3, "A", "A")

        # 在组合运行的每个持久化边界断电并恢复
        for m in range(total_combined):
            disk = self.new_device()
            code, out = self.upgrade(disk, self.fw[2], crash_after=n_confirm)
            self.assertEqual(code, EXIT_POWER_LOSS, out)
            code, out = self.upgrade(disk, self.fw[3], crash_after=m)
            self.assertEqual(code, EXIT_POWER_LOSS, out)
            code, b = self.boot(disk)
            self.assertEqual(code, EXIT_OK, b)
            self.assertIn(b["generation"], (1, 2, 3))
            code, r = self.recover(disk, fw=self.fw[3])
            self.assertEqual(code, EXIT_OK, r)
            self.assertEqual(r["register"], 3)
            self.assert_final_state(disk, 3, "A", "A")

    # -- 重复投递与回退拒绝 -----------------------------------------------------

    def test_redelivery_and_regression_rejected(self):
        disk = self.new_device()
        code, out = self.upgrade(disk, self.fw[2])
        self.assertEqual(code, EXIT_OK, out)
        snap = snapshot_tree(disk)

        # 重复投递已完成升级：空操作，寄存器不变
        code, out = self.upgrade(disk, self.fw[2])
        self.assertEqual(code, EXIT_OK, out)
        self.assertEqual(out["register"], 2)
        self.assertEqual(out["actions_performed"], 0)
        self.assertEqual(snapshot_tree(disk), snap)

        # 旧世代不能重获资格
        code, out = self.upgrade(disk, self.fw[1])
        self.assertEqual(code, EXIT_ERROR, out)
        self.assertEqual(out["error"], "generation_below_register")
        self.assertEqual(snapshot_tree(disk), snap)
        code, b = self.boot(disk)
        self.assertEqual((b["booted"], b["generation"]), ("B", 2))

    def test_untrusted_manifest_rejected(self):
        disk = self.new_device()
        snap = snapshot_tree(disk)
        code, out = self.upgrade(disk, self.fw_evil)
        self.assertEqual(code, EXIT_ERROR, out)
        self.assertEqual(out["error"], "untrusted_manifest")
        self.assertEqual(snapshot_tree(disk), snap)
        code, b = self.boot(disk)
        self.assertEqual((b["booted"], b["generation"]), ("A", 1))

    # -- 介质读失败 -------------------------------------------------------------

    def test_media_read_failures(self):
        # 读失败发生在首次验证之前：盘面完全不变
        disk = self.new_device()
        snap = snapshot_tree(disk)
        code, out = self.upgrade(disk, self.fw[2], read_failures=2)
        self.assertEqual(code, EXIT_MEDIA, out)
        self.assertEqual(out["error"], "media_read_failure")
        self.assertEqual(snapshot_tree(disk), snap)

        # 预算恰好让失败落在候选槽验证步骤：镜像已写完但尚未确认
        blocks = 3
        budget = 2 * blocks + 1
        disk2 = self.new_device()
        code, out = self.upgrade(disk2, self.fw[2], read_failures=budget)
        self.assertEqual(code, EXIT_MEDIA, out)
        self.assertEqual(out["error"], "media_read_failure")
        code, b = self.boot(disk2)
        self.assertEqual((b["booted"], b["generation"]), ("A", 1))
        # 失败后可以重试并成功
        code, out = self.upgrade(disk2, self.fw[2])
        self.assertEqual(code, EXIT_OK, out)
        self.assert_final_state(disk2, 2, "B", "B")

    # -- 恢复需要固件 -----------------------------------------------------------

    def test_recover_reports_need_firmware(self):
        disk = self.new_device()
        code, out = self.upgrade(disk, self.fw[2], crash_after=1)
        self.assertEqual(code, EXIT_POWER_LOSS, out)
        st = self.status(disk)
        self.assertEqual(st["phase"], "candidate_incomplete")
        code, out = self.recover(disk)
        self.assertEqual(code, EXIT_ERROR, out)
        self.assertEqual(out["error"], "need_firmware")
        code, b = self.boot(disk)
        self.assertEqual((b["booted"], b["generation"]), ("A", 1))
        code, out = self.recover(disk, fw=self.fw[2])
        self.assertEqual(code, EXIT_OK, out)
        self.assert_final_state(disk, 2, "B", "B")

    # -- 进度宣称的证据 ---------------------------------------------------------

    def test_status_claims_carry_evidence(self):
        disk = self.new_device()
        code, out = self.upgrade(disk, self.fw[2], crash_after=2)
        self.assertEqual(code, EXIT_POWER_LOSS, out)
        st = self.status(disk)
        self.assertTrue(st["claims"])
        for claim in st["claims"]:
            self.assertIn("claim", claim)
            self.assertIn("value", claim)
            self.assertIsInstance(claim["evidence"], dict)
            self.assertTrue(claim["evidence"])
        phase_claim = [c for c in st["claims"] if c["claim"] == "phase"][0]
        self.assertIn("register", phase_claim["evidence"])
        self.assertIn("preferred", phase_claim["evidence"])


def other_slot(slot):
    return "B" if slot == "A" else "A"


if __name__ == "__main__":
    unittest.main()
