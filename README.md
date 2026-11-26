# epochhandoff

离线升级演练工具：用 Python 3.12 标准库模拟一台设备的 **A/B 双槽固件布局**
与 **只增不减的最低允许世代寄存器**，提供可脚本化的 JSON CLI，用于演练
**升级、断电后恢复与重试**。一个目录即一份显式盘面镜像，可随时复制、
在任意持久化边界断电、再从镜像恢复。

## 设备模型

```
disk/                     # 盘面镜像（一个目录）
├── device.json           # {"device_class": ...}
├── register.json         # {"min_generation": N}   只增不减
├── bootctrl.json         # {"preferred": "A"|"B"}  正常引导首选槽
└── slots/
    ├── A/
    │   ├── manifest.json # 签发清单
    │   ├── selftest.json # 自检确认记录（可选）
    │   └── blocks/0000.bin ...
    └── B/ ...
```

**清单（manifest）**载明设备类别、世代、块数与按块编号排序的 SHA-256 摘要：

```json
{
  "manifest_id": "fw-g2",
  "device_class": "workstation-x",
  "generation": 2,
  "block_count": 3,
  "digests": ["<block0 sha256>", "<block1 sha256>", "<block2 sha256>"]
}
```

**签发检查**由题内可信清单 ID 集合确定：`--trusted` 指向
`{"trusted_manifest_ids": [...]}`，清单的 `manifest_id` 属于该集合即视为
签发有效；摘要按数据块的真实字节重新计算比对。

## 原子动作与断电模型

以下动作各自原子（临时文件 + fsync + `os.replace`，或单文件删除）：

1. 单个数据块写；2. 清单写；3. 寄存器推进；4. 首选槽切换；
5. 自检确认记录写与旧槽回收中的单文件删除（同属槽元数据原子动作）。

任意两个原子动作之间可以断电。用 `--crash-after N` 注入：恰好完成 N 个
原子动作后模拟断电（退出码 75）。恢复时不存在任何隐藏日志——`recover`
与 `status` 只依据盘面上可独立检查的元数据（清单、块摘要、自检确认记录、
寄存器、首选槽）推导进度。

## 规则与不变式

- **候选可选条件**：完整核验通过且世代不低于寄存器。
- **正常引导**：先查看首选槽，首选槽无效才尝试另一槽。
- **寄存器**：只增不减；只可在已有可引导的相应世代（已核验且已自检确认
  的候选槽）时推进。
- **试启动**：临时启动候选槽，不写首选槽；通过后留下一条与清单绑定
  （manifest_id + 世代）的明确自检确认记录 `selftest.json`。确认前仍可
  回退到旧槽；确认后随即推进最低世代，旧世代因低于寄存器而失去可引导
  资格。
- **提交顺序**：自检确认 → 推进寄存器 → 切换首选槽 → 回收旧槽。
- **回收条件**（两者同时满足）：回退状态——活动槽带有自检确认记录且
  世代不低于寄存器（提交已完成）；寄存器条件——寄存器已高于旧槽清单
  世代（或旧槽清单已不存在，只剩被中断回收的残余块）。
- **不变式**：任何可断电中间点都保有至少一个合法槽；重复投递已完成
  升级是空操作，旧世代不会重获资格。

## 升级 / 恢复状态机

`upgrade` 与 `recover` 共用同一引擎，每轮从盘面重新推导状态：

| phase（进度宣称） | 元数据证据 | 引擎动作 |
|---|---|---|
| `idle` | 备用槽无文件，或存有同世代有效镜像 | 结束 |
| `candidate_incomplete` | 备用槽清单缺失/块集合不符/摘要不符，且活动槽无自检确认 | 有固件则（重）写候选槽；否则报 `need_firmware` |
| `candidate_pending_selftest` | 备用槽清单+块核验通过、世代 ≥ 寄存器、无匹配的 selftest.json | 试启动并写自检确认记录；若新请求世代更高则先替换镜像 |
| `confirmed_pending_register` | 备用槽 selftest.json 与清单绑定，寄存器 < 候选世代 | 推进寄存器 → 切换首选槽 → 回收旧槽 |
| `committed_pending_reclaim` | 活动槽已确认且世代 ≥ 寄存器，旧槽清单世代 < 寄存器（或清单已删余块） | 完成旧槽回收 |
| `unbootable` | 两槽均不可引导（不变式被破坏才会出现） | 报错 |

新请求的处理规则：

- 与当前升级**相同**（同世代）：续作/重试，已就位的块跳过；
- **更高世代**：替换尚未自检确认的候选（重写候选槽）；若前一个候选
  **已确认**，先完成该候选的提交，再把更高世代装入另一槽；
- **更低世代**：拒绝（`generation_below_register` /
  `generation_regression` / `firmware_below_in_progress_candidate`）；
- **重复投递已完成升级**：空操作（`actions_performed: 0`）。

## CLI

所有命令向 stdout 输出单个 JSON 对象。

```bash
# 生成合成固件（并把 manifest-id 加入可信集合）
python epochhandoff.py make-firmware --out fw-g1.json --manifest-id fw-g1 \
    --device-class workstation-x --generation 1 --block-count 4 \
    --trust-file trusted.json

# 初始化设备（出厂镜像写入 A 槽，寄存器=出厂世代，首选 A）
python epochhandoff.py init --disk disk --device-class workstation-x \
    --firmware fw-g1.json --trusted trusted.json

# 状态 / 引导
python epochhandoff.py status --disk disk --trusted trusted.json
python epochhandoff.py boot   --disk disk --trusted trusted.json

# 升级（可在第 N 个原子动作后断电；可注入 N 次验证读失败）
python epochhandoff.py upgrade --disk disk --firmware fw-g2.json \
    --trusted trusted.json [--crash-after N] [--read-failures N]

# 断电后恢复（可选携带固件以续作未写完的候选）
python epochhandoff.py recover --disk disk --trusted trusted.json \
    [--firmware fw-g2.json] [--crash-after N] [--read-failures N]
```

### 退出码

| 码 | 含义 |
|---|---|
| 0 | 成功 |
| 1 | 确定性错误（`error` 字段说明，如 `need_firmware`、`untrusted_manifest`、`generation_below_register`） |
| 74 | 介质读失败（`media_read_failure`）：仅验证步骤返回，盘面不变，可重试 |
| 75 | 模拟断电（`power_loss`）：`actions_performed` 个原子动作已持久化 |

### 介质读失败

`--read-failures N` 为本次调用提供 N 次读失败预算，只在验证步骤读取
数据块时生效：验证返回失败、盘面不变；预算耗尽后重试即可成功。

## 演练示例

```bash
# 在每个持久化边界断电并恢复（shell 伪代码）
TOTAL=$(python epochhandoff.py upgrade --disk d0 --firmware fw-g2.json \
        --trusted t.json | jq .actions_performed)
for N in $(seq 0 $((TOTAL-1))); do
    python epochhandoff.py init --disk dN --device-class workstation-x \
        --firmware fw-g1.json --trusted t.json > /dev/null
    python epochhandoff.py upgrade --disk dN --firmware fw-g2.json \
        --trusted t.json --crash-after $N   # 退出码 75
    python epochhandoff.py boot --disk dN --trusted t.json   # 始终可引导
    python epochhandoff.py recover --disk dN --firmware fw-g2.json \
        --trusted t.json                    # 恢复至完成
done
```

## 测试

```bash
python -m unittest test_epochhandoff -v
```

套件通过子进程驱动 CLI，覆盖：正常升级；逐一从每个持久化边界的镜像
恢复（含**已自检但寄存器尚未推进**、**更高世代替换未确认候选时的中断**、
**已确认候选先提交再处理更高世代时的中断**）；回退窗口与回收条件；
重复投递与世代回退拒绝；不可信清单拒绝；介质读失败后的重试；
`need_firmware` 恢复路径；进度宣称的元数据证据。
