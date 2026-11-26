#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""epochhandoff -- 离线双槽世代（epoch/generation）升级演练工具。

模拟一台设备：
  * A/B 两个固件槽，每槽含若干数据块与一份签发清单（manifest）；
  * 一个只增不减的最低允许世代寄存器（register.json）；
  * 一个正常引导首选槽选择器（bootctrl.json）。

四类原子动作（单块写、清单写、寄存器推进、首选槽切换）以及自检确认记录
的写入都是原子的；任意两个原子动作之间可以断电（用 --crash-after N 注入）。
恢复时只依据盘面上可独立检查的元数据推导进度，不依赖任何隐藏日志。

详见 README.md。
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import sys
import tempfile

SLOTS = ("A", "B")

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_MEDIA = 74        # 介质读失败（仅验证步骤返回，盘面不变）
EXIT_POWER_LOSS = 75   # 模拟断电

TMP_PREFIX = ".tmp-"


# ---------------------------------------------------------------------------
# 异常与注入器
# ---------------------------------------------------------------------------

class PowerLoss(Exception):
    """模拟断电：在两个原子动作之间抛出。"""


class MediaReadFailure(Exception):
    """注入的瞬时介质读失败（仅验证步骤），不改变盘面。"""


class EngineError(Exception):
    """确定性的引擎拒绝（输入非法、世代回退等）。"""


def other(slot):
    return "B" if slot == "A" else "A"


def read_bytes(path):
    with open(path, "rb") as fh:
        return fh.read()


def read_json(path):
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def sha256_hex(data):
    return hashlib.sha256(data).hexdigest()


class CrashInjector:
    """在原子动作之间注入断电。

    tick() 在每个原子动作 *之前* 调用；当已完成的动作数达到 limit 时，
    下一次 tick 抛出 PowerLoss，因此恰好有 limit 个动作被持久化。
    """

    def __init__(self, limit=None):
        self.limit = limit
        self.count = 0

    def tick(self):
        if self.limit is not None and self.count >= self.limit:
            err = PowerLoss(
                "simulated power loss after %d atomic action(s)" % self.limit)
            err.actions = self.count
            raise err
        self.count += 1


class MediaFaults:
    """有限次数的介质读失败预算，只在验证步骤消耗。"""

    def __init__(self, budget=0):
        self.remaining = budget

    def read_block(self, path):
        if self.remaining > 0:
            self.remaining -= 1
            raise MediaReadFailure(path)
        return read_bytes(path)


# ---------------------------------------------------------------------------
# 原子文件操作（写临时文件 + fsync + os.replace）
# ---------------------------------------------------------------------------

def atomic_write_bytes(path, data, crash):
    crash.tick()
    directory = os.path.dirname(path)
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=TMP_PREFIX)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass


def atomic_write_json(path, obj, crash):
    payload = json.dumps(obj, indent=2, sort_keys=True).encode("utf-8") + b"\n"
    atomic_write_bytes(path, payload, crash)


def remove_file(path, crash):
    if not os.path.exists(path):
        return
    crash.tick()
    os.remove(path)


# ---------------------------------------------------------------------------
# 设备盘面
# ---------------------------------------------------------------------------

class Device:
    def __init__(self, root):
        self.root = root
        self.device_json = os.path.join(root, "device.json")
        self.register_json = os.path.join(root, "register.json")
        self.bootctrl_json = os.path.join(root, "bootctrl.json")
        self.device_class = None
        self.register = None
        self.preferred = None

    def initialized(self):
        return all(os.path.exists(p) for p in (
            self.device_json, self.register_json, self.bootctrl_json))

    def load(self):
        if not self.initialized():
            raise EngineError("device_not_initialized")
        self.device_class = read_json(self.device_json)["device_class"]
        self.register = int(read_json(self.register_json)["min_generation"])
        self.preferred = read_json(self.bootctrl_json)["preferred"]
        if self.preferred not in SLOTS:
            raise EngineError("bootctrl_corrupt")

    def slot_dir(self, slot):
        return os.path.join(self.root, "slots", slot)

    def blocks_dir(self, slot):
        return os.path.join(self.slot_dir(slot), "blocks")

    def block_path(self, slot, index):
        return os.path.join(self.blocks_dir(slot), "%04d.bin" % index)

    def manifest_path(self, slot):
        return os.path.join(self.slot_dir(slot), "manifest.json")

    def selftest_path(self, slot):
        return os.path.join(self.slot_dir(slot), "selftest.json")

    def slot_files(self, slot):
        files = []
        if os.path.exists(self.manifest_path(slot)):
            files.append("manifest.json")
        if os.path.exists(self.selftest_path(slot)):
            files.append("selftest.json")
        bdir = self.blocks_dir(slot)
        if os.path.isdir(bdir):
            files.extend(sorted("blocks/" + n for n in os.listdir(bdir)
                                if not n.startswith(TMP_PREFIX)))
        return files


# ---------------------------------------------------------------------------
# 清单、验证、自检确认记录
# ---------------------------------------------------------------------------

def manifest_from_firmware(fw):
    digests = [sha256_hex(base64.b64decode(b)) for b in fw["blocks"]]
    return {
        "manifest_id": fw["manifest_id"],
        "device_class": fw["device_class"],
        "generation": int(fw["generation"]),
        "block_count": len(digests),
        "digests": digests,  # 按块编号排序
    }


def verify_slot(dev, slot, trusted, faults=None):
    """完整核验一个槽：签发（可信清单 ID）、设备类别、块集合与摘要。

    介质读失败只在读取数据块时注入并向上抛出，不改变盘面。
    """
    res = {"slot": slot, "manifest_present": False, "ok": False,
           "error": None, "manifest": None}
    mpath = dev.manifest_path(slot)
    if not os.path.exists(mpath):
        res["error"] = "no_manifest"
        return res
    res["manifest_present"] = True
    try:
        manifest = read_json(mpath)
    except (json.JSONDecodeError, OSError):
        res["error"] = "manifest_corrupt"
        return res
    if not isinstance(manifest, dict):
        res["error"] = "manifest_corrupt"
        return res
    res["manifest"] = manifest
    for key in ("manifest_id", "device_class", "generation",
                "block_count", "digests"):
        if key not in manifest:
            res["error"] = "manifest_incomplete"
            return res
    if manifest["manifest_id"] not in trusted:
        res["error"] = "untrusted_manifest"
        return res
    if manifest["device_class"] != dev.device_class:
        res["error"] = "device_class_mismatch"
        return res
    count = manifest["block_count"]
    digests = manifest["digests"]
    if (not isinstance(count, int) or count < 0
            or not isinstance(digests, list) or len(digests) != count):
        res["error"] = "manifest_incomplete"
        return res
    bdir = dev.blocks_dir(slot)
    present = []
    if os.path.isdir(bdir):
        present = sorted(n for n in os.listdir(bdir)
                         if not n.startswith(TMP_PREFIX))
    expected = ["%04d.bin" % i for i in range(count)]
    if present != expected:
        res["error"] = "block_set_mismatch"
        return res
    for i in range(count):
        bpath = dev.block_path(slot, i)
        data = faults.read_block(bpath) if faults is not None else read_bytes(bpath)
        if sha256_hex(data) != digests[i]:
            res["error"] = "digest_mismatch"
            res["block"] = i
            return res
    res["ok"] = True
    return res


def read_selftest(dev, slot):
    path = dev.selftest_path(slot)
    if not os.path.exists(path):
        return None
    try:
        rec = read_json(path)
    except (json.JSONDecodeError, OSError):
        return None
    return rec if isinstance(rec, dict) else None


def is_confirmed(dev, slot, manifest):
    """自检确认记录必须与槽内清单绑定（同一 manifest_id 与世代）。"""
    rec = read_selftest(dev, slot)
    return (bool(rec)
            and rec.get("record") == "selftest"
            and rec.get("result") == "pass"
            and rec.get("manifest_id") == manifest["manifest_id"]
            and rec.get("generation") == manifest["generation"])


class Inspection:
    def __init__(self, dev, slots, active):
        self.dev = dev
        self.slots = slots
        self.active = active


def inspect_device(dev, trusted, faults=None):
    """从盘面元数据独立推导设备状态（恢复时唯一事实来源）。"""
    dev.load()
    slots = {}
    for s in SLOTS:
        v = verify_slot(dev, s, trusted, faults)
        info = {"verify": v, "files": dev.slot_files(s)}
        if v["ok"]:
            m = v["manifest"]
            info["manifest_id"] = m["manifest_id"]
            info["generation"] = int(m["generation"])
            info["confirmed"] = is_confirmed(dev, s, m)
            info["bootable"] = info["generation"] >= dev.register
        slots[s] = info
    active = None
    for s in (dev.preferred, other(dev.preferred)):
        if slots[s].get("bootable"):
            active = s
            break
    return Inspection(dev, slots, active)


def find_candidate(dev, insp):
    """候选槽：非活动槽中完整核验通过、世代不低于寄存器、且严格更新
    （或同世代但尚未自检确认）的槽。"""
    if insp.active is None:
        return None
    spare = other(insp.active)
    info = insp.slots[spare]
    if not info["verify"]["ok"]:
        return None
    gen_spare = info["generation"]
    gen_active = insp.slots[insp.active]["generation"]
    if gen_spare < dev.register:
        return None
    if gen_spare > gen_active:
        return spare
    if gen_spare == gen_active and not info["confirmed"]:
        return spare
    return None


# ---------------------------------------------------------------------------
# 原子动作序列：写镜像、试启动、提交、回收
# ---------------------------------------------------------------------------

def block_index(name):
    stem, dot, ext = name.partition(".")
    if dot and ext == "bin" and len(stem) == 4 and stem.isdigit():
        return int(stem)
    return None


def write_image(dev, slot, fw, crash):
    """把固件写入候选槽：先逐块原子写，最后原子写清单（清单即提交点）。

    重试时已正确的块被跳过；多余的旧块被清除。
    """
    manifest = manifest_from_firmware(fw)
    bdir = dev.blocks_dir(slot)
    os.makedirs(bdir, exist_ok=True)
    blocks = [base64.b64decode(b) for b in fw["blocks"]]
    for i, data in enumerate(blocks):
        path = dev.block_path(slot, i)
        if os.path.exists(path) and sha256_hex(read_bytes(path)) == manifest["digests"][i]:
            continue  # 重试：该块已就位
        atomic_write_bytes(path, data, crash)
    for name in sorted(os.listdir(bdir)):
        if name.startswith(TMP_PREFIX):
            remove_file(os.path.join(bdir, name), crash)
            continue
        idx = block_index(name)
        if idx is None or idx >= len(blocks):
            remove_file(os.path.join(bdir, name), crash)
    atomic_write_json(dev.manifest_path(slot), manifest, crash)


def trial_boot(dev, slot, trusted, faults, crash):
    """临时试启动：完整核验候选槽，通过后写一条明确的自检确认记录。

    不修改正常引导首选槽；确认前旧槽仍可回退。
    """
    v = verify_slot(dev, slot, trusted, faults)
    if not v["ok"]:
        raise EngineError("candidate_verify_failed:" + str(v["error"]))
    manifest = v["manifest"]
    if int(manifest["generation"]) < dev.register:
        raise EngineError("candidate_below_register")
    record = {
        "record": "selftest",
        "result": "pass",
        "slot": slot,
        "manifest_id": manifest["manifest_id"],
        "generation": int(manifest["generation"]),
    }
    atomic_write_json(dev.selftest_path(slot), record, crash)


def commit(dev, slot, insp, crash):
    """提交已自检确认的候选：推进寄存器 -> 切换首选槽 -> 回收旧槽。"""
    manifest = insp.slots[slot]["verify"]["manifest"]
    gen = int(manifest["generation"])
    # 寄存器只可在已有可引导的相应世代（已核验+已确认的候选槽）时推进。
    if gen > dev.register:
        atomic_write_json(dev.register_json, {"min_generation": gen}, crash)
        dev.register = gen
    if dev.preferred != slot:
        atomic_write_json(dev.bootctrl_json, {"preferred": slot}, crash)
        dev.preferred = slot
    old = other(slot)
    old_manifest = insp.slots[old]["verify"].get("manifest")
    if isinstance(old_manifest, dict):
        if int(old_manifest.get("generation", -1)) < dev.register:
            reclaim(dev, old, crash)
    elif insp.slots[old]["files"]:
        reclaim(dev, old, crash)


def reclaim(dev, slot, crash):
    """回收旧槽。调用方保证：回退状态（候选已确认、提交已发生）与寄存器
    条件（寄存器已高于该槽可提供的任何世代）同时满足。"""
    remove_file(dev.selftest_path(slot), crash)
    remove_file(dev.manifest_path(slot), crash)
    bdir = dev.blocks_dir(slot)
    if os.path.isdir(bdir):
        for name in sorted(os.listdir(bdir)):
            remove_file(os.path.join(bdir, name), crash)
        try:
            os.rmdir(bdir)
        except OSError:
            pass


def reclaimable(dev, insp, slot):
    """旧槽回收需同时满足：
    回退状态 —— 活动槽带有自检确认记录且世代不低于寄存器（提交已完成）；
    寄存器条件 —— 寄存器已高于该槽清单世代（或清单已不存在，只剩残骸）。
    """
    active_info = insp.slots[insp.active]
    if not active_info.get("confirmed"):
        return False
    if active_info["generation"] < dev.register:
        return False
    info = insp.slots[slot]
    if not info["files"]:
        return False
    manifest = info["verify"].get("manifest")
    if isinstance(manifest, dict):
        gen = manifest.get("generation")
        return isinstance(gen, int) and gen < dev.register
    return True  # 清单已删除：被中断的回收留下的残余块


# ---------------------------------------------------------------------------
# 升级 / 恢复引擎
# ---------------------------------------------------------------------------

def run_engine(dev, fw, trusted, faults, crash):
    """根据盘面元数据推进状态机，直到无事可做。

    fw 为 None 表示纯恢复（不引入新固件）；否则处理新请求：
    与当前升级相同 -> 续作；更高世代 -> 替换尚未自检确认的候选；
    若前一个候选已确认，先完成该候选的提交再处理更高世代。
    """
    for _ in range(64):
        insp = inspect_device(dev, trusted, faults)
        if insp.active is None:
            raise EngineError("no_bootable_slot")

        # 修复被断电打断的首选槽切换：首选槽已不可引导而活动槽可引导。
        if insp.active != dev.preferred and not insp.slots[dev.preferred].get("bootable"):
            atomic_write_json(dev.bootctrl_json, {"preferred": insp.active}, crash)
            dev.preferred = insp.active
            continue

        cand = find_candidate(dev, insp)
        if cand is not None:
            cinfo = insp.slots[cand]
            cgen = cinfo["generation"]
            if not cinfo["confirmed"]:
                if fw is not None and int(fw["generation"]) > cgen:
                    # 更高世代替换尚未自检确认的候选。
                    write_image(dev, cand, fw, crash)
                    continue
                if fw is not None and int(fw["generation"]) < cgen:
                    raise EngineError("firmware_below_in_progress_candidate")
                # 相同请求（或无新固件的恢复）：试启动并取得自检确认。
                trial_boot(dev, cand, trusted, faults, crash)
                continue
            # 已确认的候选先完成提交，再处理任何更高世代请求。
            commit(dev, cand, insp, crash)
            continue

        spare = other(insp.active)
        if reclaimable(dev, insp, spare):
            reclaim(dev, spare, crash)
            continue

        if fw is not None:
            fgen = int(fw["generation"])
            agen = insp.slots[insp.active]["generation"]
            if fgen < dev.register:
                raise EngineError("generation_below_register")
            if fgen < agen:
                raise EngineError("generation_regression")
            if fgen == agen:
                return  # 重复投递已完成升级：空操作，旧世代不会重获资格
            write_image(dev, spare, fw, crash)
            continue
        return
    raise EngineError("engine_loop_overflow")


# ---------------------------------------------------------------------------
# 状态报告（进度宣称 + 可独立检查的元数据证据）
# ---------------------------------------------------------------------------

def compute_phase(dev, insp):
    if insp.active is None:
        return "unbootable", {}
    cand = find_candidate(dev, insp)
    if cand is not None:
        cinfo = insp.slots[cand]
        detail = {"candidate_slot": cand,
                  "candidate_generation": cinfo["generation"]}
        if not cinfo["confirmed"]:
            return "candidate_pending_selftest", detail
        return "confirmed_pending_register", detail
    spare = other(insp.active)
    sinfo = insp.slots[spare]
    if sinfo["files"]:
        if reclaimable(dev, insp, spare):
            return "committed_pending_reclaim", {"reclaim_slot": spare}
        if sinfo["verify"]["ok"]:
            return "idle", {"spare_slot": spare,
                            "spare_generation": sinfo["generation"]}
        return "candidate_incomplete", {"slot": spare,
                                        "verify_error": sinfo["verify"]["error"]}
    return "idle", {}


def build_claims(dev, insp, phase):
    claims = []
    if insp.active is not None:
        ainfo = insp.slots[insp.active]
        claims.append({
            "claim": "bootable_slot",
            "value": insp.active,
            "evidence": {
                "preferred": dev.preferred,
                "register": dev.register,
                "verified": ainfo["verify"]["ok"],
                "generation": ainfo["generation"],
            },
        })
    evidence = {"register": dev.register, "preferred": dev.preferred}
    for s in SLOTS:
        info = insp.slots[s]
        if info["verify"]["manifest_present"]:
            evidence["slot_%s_manifest" % s] = info["verify"]["manifest"]
        rec = read_selftest(dev, s)
        if rec is not None:
            evidence["slot_%s_selftest" % s] = rec
    claims.append({"claim": "phase", "value": phase, "evidence": evidence})
    return claims


def build_status(dev, trusted):
    insp = inspect_device(dev, trusted)
    phase, detail = compute_phase(dev, insp)
    slots = {}
    for s in SLOTS:
        info = insp.slots[s]
        v = info["verify"]
        entry = {
            "files": info["files"],
            "manifest_present": v["manifest_present"],
            "verified": v["ok"],
            "verify_error": v["error"],
        }
        if isinstance(v.get("manifest"), dict):
            entry["manifest"] = v["manifest"]
        if v["ok"]:
            entry["generation"] = info["generation"]
            entry["manifest_id"] = info["manifest_id"]
            entry["confirmed"] = info["confirmed"]
            entry["bootable"] = info["bootable"]
            entry["selftest_record"] = read_selftest(dev, s)
        slots[s] = entry
    return {
        "ok": True,
        "device_class": dev.device_class,
        "register": dev.register,
        "preferred": dev.preferred,
        "active": insp.active,
        "phase": phase,
        "phase_detail": detail,
        "slots": slots,
        "claims": build_claims(dev, insp, phase),
    }


# ---------------------------------------------------------------------------
# 输入加载
# ---------------------------------------------------------------------------

def load_trusted(path):
    data = read_json(path)
    if isinstance(data, dict):
        data = data.get("trusted_manifest_ids", [])
    if not isinstance(data, list):
        raise EngineError("trusted_file_invalid")
    return set(data)


def load_firmware(path):
    fw = read_json(path)
    if not isinstance(fw, dict):
        raise EngineError("firmware_invalid")
    for key in ("manifest_id", "device_class", "generation", "blocks"):
        if key not in fw:
            raise EngineError("firmware_missing_field:" + key)
    fw["generation"] = int(fw["generation"])
    fw["blocks"] = list(fw["blocks"])
    for b in fw["blocks"]:
        base64.b64decode(b)  # 校验 base64
    return fw


# ---------------------------------------------------------------------------
# CLI 命令
# ---------------------------------------------------------------------------

def cmd_make_firmware(args):
    seed = args.seed if args.seed is not None else args.manifest_id
    blocks = []
    for i in range(args.block_count):
        out = b""
        ctr = 0
        while len(out) < args.block_size:
            out += hashlib.sha256(
                ("%s:%d:%d" % (seed, i, ctr)).encode("utf-8")).digest()
            ctr += 1
        blocks.append(base64.b64encode(out[:args.block_size]).decode("ascii"))
    fw = {
        "format": "epochhandoff-fw/1",
        "manifest_id": args.manifest_id,
        "device_class": args.device_class,
        "generation": int(args.generation),
        "blocks": blocks,
    }
    with open(args.out, "w", encoding="utf-8") as fh:
        json.dump(fw, fh, indent=2, sort_keys=True)
        fh.write("\n")
    if args.trust_file:
        if os.path.exists(args.trust_file):
            ids = sorted(load_trusted(args.trust_file))
        else:
            ids = []
        if args.manifest_id not in ids:
            ids.append(args.manifest_id)
        with open(args.trust_file, "w", encoding="utf-8") as fh:
            json.dump({"trusted_manifest_ids": ids}, fh, indent=2)
            fh.write("\n")
    return {"ok": True, "manifest_id": args.manifest_id,
            "generation": int(args.generation), "block_count": args.block_count}


def cmd_init(args):
    dev = Device(args.disk)
    if dev.initialized():
        raise EngineError("already_initialized")
    fw = load_firmware(args.firmware)
    trusted = load_trusted(args.trusted)
    if fw["manifest_id"] not in trusted:
        raise EngineError("untrusted_manifest")
    if fw["device_class"] != args.device_class:
        raise EngineError("device_class_mismatch")
    crash = CrashInjector()
    os.makedirs(dev.blocks_dir("A"), exist_ok=True)
    os.makedirs(dev.blocks_dir("B"), exist_ok=True)
    write_image(dev, "A", fw, crash)  # 出厂镜像写入 A 槽
    atomic_write_json(dev.device_json, {"device_class": args.device_class}, crash)
    atomic_write_json(dev.register_json,
                      {"min_generation": int(fw["generation"])}, crash)
    atomic_write_json(dev.bootctrl_json, {"preferred": "A"}, crash)
    return {"ok": True, "device_class": args.device_class,
            "generation": int(fw["generation"]), "preferred": "A",
            "actions_performed": crash.count}


def cmd_status(args):
    dev = Device(args.disk)
    trusted = load_trusted(args.trusted)
    return build_status(dev, trusted)


def cmd_boot(args):
    dev = Device(args.disk)
    trusted = load_trusted(args.trusted)
    insp = inspect_device(dev, trusted)
    if insp.active is None:
        raise EngineError("no_bootable_slot")
    return {"ok": True, "booted": insp.active,
            "generation": insp.slots[insp.active]["generation"],
            "fallback": insp.active != dev.preferred}


def run_upgrade_command(args, firmware_required):
    dev = Device(args.disk)
    dev.load()
    trusted = load_trusted(args.trusted)
    fw = None
    if args.firmware:
        fw = load_firmware(args.firmware)
        if fw["manifest_id"] not in trusted:
            raise EngineError("untrusted_manifest")
        if fw["device_class"] != dev.device_class:
            raise EngineError("device_class_mismatch")
    elif firmware_required:
        raise EngineError("firmware_required")
    crash = CrashInjector(args.crash_after)
    faults = MediaFaults(args.read_failures)
    run_engine(dev, fw, trusted, faults, crash)
    status = build_status(dev, trusted)
    result = {"ok": True, "actions_performed": crash.count,
              "register": status["register"], "preferred": status["preferred"],
              "active": status["active"], "phase": status["phase"]}
    if fw is None and status["phase"] == "candidate_incomplete":
        result["ok"] = False
        result["error"] = "need_firmware"
    return result


def cmd_upgrade(args):
    return run_upgrade_command(args, firmware_required=True)


def cmd_recover(args):
    return run_upgrade_command(args, firmware_required=False)


# ---------------------------------------------------------------------------
# 参数解析与入口
# ---------------------------------------------------------------------------

def build_parser():
    parser = argparse.ArgumentParser(
        prog="epochhandoff",
        description="离线双槽世代升级演练（JSON CLI）")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("make-firmware", help="生成合成固件包")
    p.add_argument("--out", required=True)
    p.add_argument("--manifest-id", required=True)
    p.add_argument("--device-class", required=True)
    p.add_argument("--generation", type=int, required=True)
    p.add_argument("--block-count", type=int, default=4)
    p.add_argument("--block-size", type=int, default=256)
    p.add_argument("--seed", default=None)
    p.add_argument("--trust-file", default=None,
                   help="把 manifest-id 追加进可信清单 ID 集合文件")
    p.set_defaults(func=cmd_make_firmware)

    p = sub.add_parser("init", help="初始化设备盘面并写入出厂镜像")
    p.add_argument("--disk", required=True)
    p.add_argument("--device-class", required=True)
    p.add_argument("--firmware", required=True)
    p.add_argument("--trusted", required=True)
    p.set_defaults(func=cmd_init)

    p = sub.add_parser("status", help="报告设备状态与进度宣称（含证据）")
    p.add_argument("--disk", required=True)
    p.add_argument("--trusted", required=True)
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("boot", help="模拟正常引导（先首选槽，失败再另一槽）")
    p.add_argument("--disk", required=True)
    p.add_argument("--trusted", required=True)
    p.set_defaults(func=cmd_boot)

    for name, func, help_text in (
            ("upgrade", cmd_upgrade, "执行/续作升级（可注入断电与读失败）"),
            ("recover", cmd_recover, "断电后恢复：只依据盘面元数据续作")):
        p = sub.add_parser(name, help=help_text)
        p.add_argument("--disk", required=True)
        p.add_argument("--trusted", required=True)
        p.add_argument("--firmware", default=None)
        p.add_argument("--crash-after", type=int, default=None,
                       help="在完成 N 个原子动作后模拟断电")
        p.add_argument("--read-failures", type=int, default=0,
                       help="本次调用中验证步骤前 N 次块读取失败")
        p.set_defaults(func=func)
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        result = args.func(args)
    except PowerLoss as exc:
        result = {"ok": False, "error": "power_loss",
                  "actions_performed": getattr(exc, "actions", None)}
        code = EXIT_POWER_LOSS
    except MediaReadFailure as exc:
        result = {"ok": False, "error": "media_read_failure",
                  "detail": str(exc)}
        code = EXIT_MEDIA
    except EngineError as exc:
        result = {"ok": False, "error": str(exc)}
        code = EXIT_ERROR
    except FileNotFoundError as exc:
        result = {"ok": False, "error": "missing_file", "detail": str(exc)}
        code = EXIT_ERROR
    else:
        code = EXIT_OK if result.get("ok") else EXIT_ERROR
    json.dump(result, sys.stdout, indent=2, sort_keys=True)
    sys.stdout.write("\n")
    return code


if __name__ == "__main__":
    sys.exit(main())
