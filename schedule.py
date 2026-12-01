# -*- coding: utf-8 -*-
"""schedule.py —— 贪心排班与打分规则对照（最小可交付集第三步）

读 arcs.json + conflicts.json + demand.json，在同一批弧段上跑三种打分规则，
输出 schedule.json 给前端画甘特图。

为什么是"规则对照"而不是直接上求解器：本项目的技术深度证据不是"我调了
一个整数规划库"，而是**同一份数据换个打分规则，结果质量会差多少**，以及每条
落选都能追到具体原因。CP-SAT 精确对照按计划在 12-05 检查点之后列为展望。

三种规则：
  peak_elev              峰值仰角高的先选（工程直觉：机会好就先抓）
  dur_per_conflict       时长 ÷ (1+冲突数) 高的先选（先抓"又长又不太挡别人"的）
  demand_rare            候选弧稀缺度高的先选（保护没有替代机会的测控任务）

约束只有两条，都来自 conflicts.json：同一根天线上时间重叠、或间隔不足
switch_gap_min（2 分钟）的两段不能同时排班。

用法：
    python schedule.py
    python schedule.py --selftest      # 在 3~6 段的小实例上枚举最优，报告贪心差距
"""
import argparse
import json
import os
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone

sys.stdout.reconfigure(encoding="utf-8")
sys.stderr.reconfigure(encoding="utf-8")

HERE = os.path.dirname(os.path.abspath(__file__))
RULES = ("peak_elev", "dur_per_conflict", "demand_rare")
PRIMARY_RULE = "demand_rare"


def load_json(name):
    with open(os.path.join(HERE, name), "r", encoding="utf-8") as f:
        return json.load(f)


def dump_json(name, obj):
    with open(os.path.join(HERE, name), "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)


def build_adjacency(conflicts):
    """弧段 id -> 与之冲突的弧段 id 集合；同时留一份带类型的明细供写原因。"""
    adj = defaultdict(set)
    pair = {}
    for c in conflicts:
        a, b = c["arc_a"], c["arc_b"]
        adj[a].add(b)
        adj[b].add(a)
        pair[(min(a, b), max(a, b))] = (c["type"], c["detail_min"])
    return adj, pair


def bj(iso):
    """UTC 字符串转北京的时分，只用于给人看的原因文本。"""
    t = datetime.fromisoformat(iso.replace("Z", "+00:00")) + timedelta(hours=8)
    return t.strftime("%m-%d %H:%M")


def make_reason(arc, blocker, pair_info, switch_gap):
    ctype, detail = pair_info
    who = "#%d（%s 北京 %s 起，%g 分钟，峰值 %.1f°）" % (
        blocker["id"], blocker["station"], bj(blocker["start_utc"]),
        blocker["duration_min"], blocker["peak_elev_deg"])
    if ctype == "overlap":
        return "与已分配的弧段 %s在同一根天线上时间重叠 %.1f 分钟" % (who, abs(detail))
    return "与已分配的弧段 %s间隔仅 %.1f 分钟，不足天线切换所需的 %.0f 分钟" % (
        who, detail, switch_gap)


def arc_rarity(tasks):
    """弧段所属任务的稀缺度 = 1 / 该任务的候选弧段数。

    加这条规则的理由来自实测：扩容场景里「北航亚太一号 11-24」全天只有 1 条
    >=30° 候选弧，前两条规则都把它挤掉了。候选越少的任务越没有回旋余地，
    应该先占位，而不是按仰角排队。
    """
    rarity = {}
    for t in tasks:
        n = len(t["candidate_arcs"])
        if n:
            for aid in t["candidate_arcs"]:
                rarity[aid] = 1.0 / n
    return rarity


def greedy(arcs, adj, pair, rule, switch_gap, rarity=None):
    """按规则排序后依次试排：与已排的任一段冲突就落选，并记下挡住它的那一段。"""
    byid = {a["id"]: a for a in arcs}
    rarity = rarity or {}

    def score(a):
        if rule == "peak_elev":
            return (a["peak_elev_deg"], a["duration_min"])
        if rule == "dur_per_conflict":
            return (a["duration_min"] / (1 + len(adj.get(a["id"], ()))),
                    a["peak_elev_deg"])
        if rule == "demand_rare":
            return (rarity.get(a["id"], 0.0), a["peak_elev_deg"], a["duration_min"])
        raise ValueError("未知打分规则: %s" % rule)

    order = sorted(arcs, key=lambda a: tuple(-v for v in score(a)) + (a["id"],))
    assigned_ids = set()
    assignments = []
    unassigned = []
    for a in order:
        blockers = sorted((b for b in adj.get(a["id"], ()) if b in assigned_ids),
                          key=lambda bid: (byid[bid]["start_utc"], bid))
        if blockers:
            b = byid[blockers[0]]
            info = pair[(min(a["id"], b["id"]), max(a["id"], b["id"]))]
            unassigned.append({
                "arc_id": a["id"], "station": a["station"], "satellite": a["satellite"],
                "start_utc": a["start_utc"], "end_utc": a["end_utc"],
                "duration_min": a["duration_min"], "peak_elev_deg": a["peak_elev_deg"],
                "blocked_by": b["id"], "conflict_type": info[0],
                "reason": make_reason(a, b, info, switch_gap),
            })
        else:
            assigned_ids.add(a["id"])
            assignments.append(a)
    return assignments, unassigned, assigned_ids


def demand_structure(tasks, adj):
    """把「满足率没到 100%」拆成两类：算法能改进的，和物理上就排不了的。

    可证上界只计入下面这两类结构性不可满足，所以它是真上界（可能偏松）。
    实测扩容场景里就有这一幕：北航亚太一号 11-24 和 PUJIANG 2 11-24 全天各只有
    1 条 >=30° 候选弧，而这两条弧在澳科大同一根天线上重叠 4 分钟——单天线必丢一个，
    换任何排班规则都救不回来，该讲的是「要不要给这个站加第二根天线」。
    """
    no_cand = [t for t in tasks if not t["candidate_arcs"]]
    uniq = {t["norad"] + " " + t["date_utc"]: t["candidate_arcs"][0]
            for t in tasks if len(t["candidate_arcs"]) == 1}
    clashes = []
    task_adj = defaultdict(set)
    keys = sorted(uniq)
    for i, ka in enumerate(keys):
        for kb in keys[i + 1:]:
            if uniq[kb] in adj.get(uniq[ka], ()):
                clashes.append({"task_a": ka, "task_b": kb,
                                "arc_a": uniq[ka], "arc_b": uniq[kb]})
                task_adj[ka].add(kb)
                task_adj[kb].add(ka)

    # 每个含冲突的连通组至少丢一个任务；不能直接减去冲突边数，否则星形冲突会把上界算低。
    seen = set()
    min_losses = 0
    for key in keys:
        if key in seen or not task_adj[key]:
            continue
        min_losses += 1
        stack = [key]
        seen.add(key)
        while stack:
            cur = stack.pop()
            for nxt in task_adj[cur]:
                if nxt not in seen:
                    seen.add(nxt)
                    stack.append(nxt)

    upper_bound = len(tasks) - len(no_cand) - min_losses
    return {
        "tasks_without_candidate_arc": [
            {"norad": t["norad"], "satellite": t["satellite"], "date_utc": t["date_utc"]}
            for t in no_cand],
        "unique_candidate_clashes": clashes,
        "unique_candidate_min_losses": min_losses,
        "demand_upper_bound": upper_bound,
    }


def evaluate(assignments, arcs, tasks, adj):
    """指标：满足率（任务口径）、天线利用率（时长口径）、分站明细、结构性不可满足明细。"""
    assigned_ids = set(a["id"] for a in assignments)
    total_min = round(sum(a["duration_min"] for a in assignments), 1)
    avail_min = round(sum(a["duration_min"] for a in arcs), 1)

    satisfied, gaps = 0, []
    for t in tasks:
        hit = [aid for aid in t["candidate_arcs"] if aid in assigned_ids]
        if hit:
            satisfied += 1
        else:
            gaps.append({
                "norad": t["norad"], "satellite": t["satellite"], "date_utc": t["date_utc"],
                "candidate_count": len(t["candidate_arcs"]),
                "candidate_arc_ids": t["candidate_arcs"],
            })

    by_station = {}
    for a in assignments:
        st = by_station.setdefault(a["station"], {"assigned": 0, "min": 0.0})
        st["assigned"] += 1
        st["min"] = round(st["min"] + a["duration_min"], 1)

    tasks_total = len(tasks)
    struct = demand_structure(tasks, adj)
    return {
        "score_rule": None,
        "assigned_count": len(assignments),
        "unassigned_count": len(arcs) - len(assignments),
        "total_min": total_min,
        "available_min": avail_min,
        "antenna_util": round(total_min / avail_min, 4) if avail_min else 0.0,
        "demand_satisfied": satisfied,
        "demand_total": tasks_total,
        "demand_rate": round(satisfied / tasks_total, 4) if tasks_total else 0.0,
        "demand_upper_bound": struct["demand_upper_bound"],
        "feasibility": struct,
        "by_station": by_station,    }, gaps


def selftest():
    """小实例：3~6 段弧，枚举全部可行子集求最优，报告贪心差距（计划 4.5 节第 2 项）。

    实例 1 就是选题材料里那个反例：两段短弧夹一段长弧。按峰值仰角贪心会挑走
    两段高仰角短弧，总时长反而输给一段低仰角长弧。
    """
    cases = []

    # 实例 1：#0 仰角高但短，#1 仰角低但长，#2 仰角高但短；#0-#1、#1-#2 都冲突
    cases.append(("3 段：高仰角短弧夹长弧",
        [
            {"id": 0, "norad": "A", "satellite": "A", "station": "S", "start_utc": "2026-11-25T01:00:00Z",
             "end_utc": "2026-11-25T01:05:00Z", "duration_min": 5.0, "peak_elev_deg": 80.0},
            {"id": 1, "norad": "B", "satellite": "B", "station": "S", "start_utc": "2026-11-25T01:03:00Z",
             "end_utc": "2026-11-25T01:15:00Z", "duration_min": 12.0, "peak_elev_deg": 40.0},
            {"id": 2, "norad": "C", "satellite": "C", "station": "S", "start_utc": "2026-11-25T01:13:00Z",
             "end_utc": "2026-11-25T01:18:00Z", "duration_min": 5.0, "peak_elev_deg": 75.0},
        ],
        [(0, 1), (1, 2)]))

    # 实例 2：四条弧，最优是取中间两条长的
    cases.append(("4 段：中间长弧组合",
        [
            {"id": i, "norad": "S%d" % i, "satellite": "S%d" % i, "station": "X",
             "start_utc": "2026-11-25T%02d:00:00Z" % (1 + i),
             "end_utc": "2026-11-25T%02d:00:00Z" % (1 + i + d),
             "duration_min": float(d), "peak_elev_deg": p}
            for i, (d, p) in enumerate([(4, 88.0), (9, 30.0), (9, 32.0), (4, 85.0)])
        ],
        [(0, 1), (1, 2), (2, 3)]))

    # 实例 3：六段全互不相干，贪心应当等于最优（正向对照，证明不是贪心自己算错）
    arcs6 = [
        {"id": i, "norad": "N%d" % i, "satellite": "N%d" % i, "station": "Y",
         "start_utc": "2026-11-25T%02d:00:00Z" % (2 * i),
         "end_utc": "2026-11-25T%02d:30:00Z" % (2 * i),
         "duration_min": 5.0 + i, "peak_elev_deg": 20.0 + 10 * i}
        for i in range(6)
    ]
    cases.append(("6 段：互不冲突（贪心应追平最优）", arcs6, []))

    print("小实例对照：枚举最优 vs 两种贪心规则（目标=同站总测控分钟）")
    print("第三条规则 demand_rare 不在这里比：它优化的是需求覆盖数，这三个小实例只考核总时长。")
    print("%-28s %8s %10s %10s %10s" % ("实例", "最优min", "peak_elev", "差距", "dur/conflict"))
    print("-" * 74)
    rows = []
    for title, arcs, pairs in cases:
        adj = defaultdict(set)
        pair = {}
        for a, b in pairs:
            adj[a].add(b)
            adj[b].add(a)
            pair[(min(a, b), max(a, b))] = ("overlap", -1.0)

        best = 0.0
        n = len(arcs)
        for mask in range(1 << n):
            chosen = [i for i in range(n) if mask >> i & 1]
            ids = [arcs[i]["id"] for i in chosen]
            if any(j in adj.get(i, ()) for x, i in enumerate(ids) for j in ids[x + 1:]):
                continue
            best = max(best, sum(arcs[i]["duration_min"] for i in chosen))

        res = {}
        for rule in ("peak_elev", "dur_per_conflict"):
            assignments, _, _ = greedy(arcs, adj, pair, rule, 2.0)
            res[rule] = round(sum(a["duration_min"] for a in assignments), 1)
        gap1 = (best - res["peak_elev"]) / best * 100 if best else 0.0
        gap2 = (best - res["dur_per_conflict"]) / best * 100 if best else 0.0
        print("%-28s %8.1f %10.1f %9.1f%% %10.1f" % (title, best, res["peak_elev"], gap1,
                                                     res["dur_per_conflict"]))
        rows.append({"instance": title, "optimal_min": best,
                     "peak_elev_min": res["peak_elev"], "peak_elev_gap_pct": round(gap1, 1),
                     "dur_per_conflict_min": res["dur_per_conflict"],
                     "dur_per_conflict_gap_pct": round(gap2, 1)})
    return rows


def main():
    ap = argparse.ArgumentParser(description="贪心排班")
    ap.add_argument("--selftest", action="store_true", help="跑小实例最优对照，不动真数据")
    ap.add_argument("--arcs", default="arcs.json")
    ap.add_argument("--conflicts", default="conflicts.json")
    ap.add_argument("--demand", default="demand.json")
    ap.add_argument("--out", default="schedule.json")
    args = ap.parse_args()

    if args.selftest:
        selftest()
        return

    arcs_doc = load_json(args.arcs)
    conflicts_doc = load_json(args.conflicts)
    demand_doc = load_json(args.demand)

    arcs = arcs_doc["arcs"]
    tasks = demand_doc["tasks"]
    switch_gap = float(conflicts_doc["switch_gap_min"])
    adj, pair = build_adjacency(conflicts_doc["conflicts"])

    rarity = arc_rarity(tasks)
    results = {}
    for rule in RULES:
        assignments, unassigned, assigned_ids = greedy(
            arcs, adj, pair, rule, switch_gap, rarity)
        metrics, gaps = evaluate(assignments, arcs, tasks, adj)
        metrics["score_rule"] = rule
        results[rule] = {"assignments": assignments, "unassigned": unassigned,
                         "metrics": metrics, "demand_gaps": gaps}

    primary = results[PRIMARY_RULE]
    alt_rules = [r for r in RULES if r != PRIMARY_RULE]

    pm = primary["metrics"]
    doc = {
        "generated_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "arcs_generated_utc": arcs_doc.get("generated_utc"),
        "conflicts_generated_utc": conflicts_doc.get("generated_utc"),
        "switch_gap_min": switch_gap,
        "score_rule": PRIMARY_RULE,
        "assignments": [
            {"arc_id": a["id"], "station": a["station"], "satellite": a["satellite"],
             "norad": a["norad"], "start_utc": a["start_utc"], "end_utc": a["end_utc"],
             "duration_min": a["duration_min"], "peak_elev_deg": a["peak_elev_deg"]}
            for a in primary["assignments"]],
        "unassigned": primary["unassigned"],
        "metrics": pm,
        "demand_gaps": primary["demand_gaps"],
        "rules": {
            r: {"metrics": results[r]["metrics"],
                "assigned_arc_ids": sorted(a["id"] for a in results[r]["assignments"]),
                "demand_gaps": results[r]["demand_gaps"]}
            for r in RULES},
        "comparison": {
            "rules": list(RULES),
            "primary_rule": PRIMARY_RULE,
            "metrics_by_rule": {r: results[r]["metrics"] for r in RULES},
            "different_arc_ids_vs_primary": {
                r: sorted(set(a["id"] for a in primary["assignments"]) ^
                          set(a["id"] for a in results[r]["assignments"]))
                for r in alt_rules},
        },
    }
    dump_json(args.out, doc)

    print("输入 %s / %s / %s" % (args.arcs, args.conflicts, args.demand))
    print("场景：%s" % arcs_doc.get("scenario", "（弧段文件无 scenario 字段）"))
    print("规模：%d 颗星 × %d 个地面站"
          % (len(set(a["norad"] for a in arcs)),
             len(set(a["station"] for a in arcs))))
    print("弧段 %d 段，冲突对 %d，任务 %d 条（星×UTC 日），切换间隔 %.0f 分钟"
          % (len(arcs), len(conflicts_doc["conflicts"]), len(tasks), switch_gap))
    print()
    hdr = "%-20s %6s %10s %9s %11s"
    print(hdr % ("打分规则", "排班数", "总时长min", "利用率", "需求满足率"))
    for rule in RULES:
        m = results[rule]["metrics"]
        print(hdr % ("*" + rule if rule == PRIMARY_RULE else rule,
                     m["assigned_count"], m["total_min"],
                     "%.1f%%" % (m["antenna_util"] * 100),
                     "%d/%d = %.1f%%" % (m["demand_satisfied"], m["demand_total"],
                                         m["demand_rate"] * 100)))
    print("带 * 的是写进 assignments 的主规则")
    f = pm["feasibility"]
    print("可证上界 %d/%d：无 >=30° 候选弧的任务 %d 条（几何不可满足），"
          "唯一候选弧在同一根天线上互斥的连通组 %d 个（每组至少丢一个任务）"
          % (pm["demand_upper_bound"], len(tasks),
             len(f["tasks_without_candidate_arc"]), f["unique_candidate_min_losses"]))
    for c in f["unique_candidate_clashes"]:
        print("   %s 的弧#%d 与 %s 的弧#%d 冲突" % (c["task_a"], c["arc_a"],
                                                    c["task_b"], c["arc_b"]))
    print()
    for r in alt_rules:
        diff = doc["comparison"]["different_arc_ids_vs_primary"][r]
        print("与主规则选中的弧段不同的有 %d 段（%s）：%s"
              % (len(diff), r, diff[:12]))
    for st, v in sorted(pm["by_station"].items()):
        print("   %-12s 排班 %d 段 / %.1f 分钟" % (st, v["assigned"], v["min"]))
    print("落选 %d 段，全部带原因（无空原因: %s）"
          % (len(primary["unassigned"]),
             all(u["reason"] for u in primary["unassigned"])))
    print("写出 -> %s" % args.out)


if __name__ == "__main__":
    main()
