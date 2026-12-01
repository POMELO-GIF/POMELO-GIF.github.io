# -*- coding: utf-8 -*-
"""verify_conflicts.py —— 冲突结果的独立复核（计划 4.5 节第 3 项）

故意不复用 conflicts.py 的任何代码：不排序、不剪枝，对全部弧段做两两比较，
再检查五条不变量，用来证明 conflicts.py 里那个提前 break 的优化没漏对。

跑法：python conflicts.py 之后 python verify_conflicts.py，六行全绿才算过。
扩容场景换文件名：--arcs arcs-scenario.json --config satellites-scenario.json
                  --conflicts conflicts-scenario.json --demand demand-scenario.json
11-25 实跑结果：基线 21 对两法完全一致；扩容场景 564 对也完全一致；
type/detail_min 零处不符；跨站冲突 0；同星同站 overlap 0
（这条若不为 0 说明弧段生成自己就有重叠，是 arcs.py 的 bug）。
"""
import argparse
import json
import sys
from datetime import datetime

sys.stdout.reconfigure(encoding="utf-8")


def T(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


_ap = argparse.ArgumentParser(description="独立复核冲突/需求文件")
_ap.add_argument("--arcs", default="arcs.json")
_ap.add_argument("--config", default="satellites.json")
_ap.add_argument("--conflicts", default="conflicts.json")
_ap.add_argument("--demand", default="demand.json")
_args = _ap.parse_args()
for _k in ("arcs", "config", "conflicts", "demand"):
    print("  核验 %s -> %s" % (_k, getattr(_args, _k)))
print()

arcs = json.load(open(_args.arcs, encoding="utf-8"))["arcs"]
cfg = json.load(open(_args.config, encoding="utf-8"))
gap_need = float(cfg["switch_gap_min"])
byid = {a["id"]: a for a in arcs}
reported = json.load(open(_args.conflicts, encoding="utf-8"))["conflicts"]
failed = []

# 1) 暴力全对：不用 break，重新算一遍
brute = set()
for a in arcs:
    for b in arcs:
        if a["id"] >= b["id"] or a["station"] != b["station"]:
            continue
        # 与脚本同口径：先开始的那段作 first，间隔 = 后一段开始 - 前一段结束
        first, second = (a, b) if T(a["start_utc"]) <= T(b["start_utc"]) else (b, a)
        gap = (T(second["start_utc"]) - T(first["end_utc"])).total_seconds() / 60.0
        if gap < gap_need:
            # 键用「id 小的在前」归一化：脚本输出的 arc_a/arc_b 是按开始时间排的，
            # 时间早的那段 id 不一定小，所以比较时必须归一，否则是口径差不是算法差
            lo, hi = min(a["id"], b["id"]), max(a["id"], b["id"])
            brute.add((a["station"], lo, hi, round(gap, 1)))

got = set((c["station"], min(c["arc_a"], c["arc_b"]), max(c["arc_a"], c["arc_b"]),
           c["detail_min"]) for c in reported)
print("暴力法 %d 对，脚本 %d 对，集合完全一致: %s" % (len(brute), len(got), brute == got))
if brute != got:
    failed.append("暴力法与 conflicts.json 不一致")
    print("  仅暴力有:", sorted(brute - got)[:5])
    print("  仅脚本有:", sorted(got - brute)[:5])

# 2) 逐条复算 type 与 detail_min
bad = []
for c in reported:
    a, b = byid[c["arc_a"]], byid[c["arc_b"]]
    if a["station"] != b["station"]:
        bad.append(("跨站", c))
        continue
    first, second = (a, b) if T(a["start_utc"]) <= T(b["start_utc"]) else (b, a)
    gap = (T(second["start_utc"]) - T(first["end_utc"])).total_seconds() / 60.0
    want_type = "overlap" if gap < 0 else "gap"
    if want_type != c["type"] or round(gap, 1) != c["detail_min"]:
        bad.append(("数值不符 %.1f/%s vs %s/%.1f" % (gap, want_type, c["type"], c["detail_min"]), c))
print("逐条复算不符:", len(bad), bad[:3])
if bad:
    failed.append("type/detail_min 或跨站检查失败")

# 3) 方向性：arc_a 的开始时间是否真的不早于 arc_b？（前端画线要用）
order_bad = [c for c in reported
             if T(byid[c["arc_a"]]["start_utc"]) > T(byid[c["arc_b"]]["start_utc"])]
print("arc_a 开始晚于 arc_b 的条数:", len(order_bad))
if order_bad:
    failed.append("冲突弧段时间方向错误")

# 4) 物理不变量：同一颗星在同一站不可能有两段重叠
same_sat_overlap = [c for c in reported if c.get("same_satellite") and c["type"] == "overlap"]
print("同星同站 overlap（必须为 0）:", len(same_sat_overlap))
if same_sat_overlap:
    failed.append("同星同站出现重叠")

# 5) id 有效性
invalid_ids = [c for c in reported if c["arc_a"] not in byid or c["arc_b"] not in byid]
print("引用了不存在的 arc id:", invalid_ids)
if invalid_ids:
    failed.append("冲突引用了不存在的弧段")

# 6) demand.json 复核（顶层是 dict，任务列表在 tasks 里）
dem = json.load(open(_args.demand, encoding="utf-8"))["tasks"]
high = float(json.load(open(_args.arcs, encoding="utf-8"))["high_elev_deg"])
err = 0
for t in dem:
    for aid in t["candidate_arcs"]:
        a = byid[aid]
        if a["norad"] != t["norad"] or a["start_utc"][:10] != t["date_utc"] or a["peak_elev_deg"] < high:
            err += 1
print("demand 候选越界条数:", err, " 任务数:", len(dem))
print("每星天数覆盖:", sorted(set((t["satellite"], len([x for x in dem if x["satellite"] == t["satellite"]])) for t in dem)))
if err:
    failed.append("demand 候选弧段越界")

print()
if failed:
    print("复核失败：", "；".join(failed))
    raise SystemExit(1)
print("六项冲突/需求复核全部通过。")
