# -*- coding: utf-8 -*-
"""独立复核 schedule.json：不复用 schedule.py 的任何逻辑，只吃 arcs.json 里的原始时刻。

为什么第 5 项最重要：贪心的定义性质是「排不下了才停」，所以任何一段落选弧都必须
真的和已排班的某段冲突。如果存在一段落选弧跟所有已排弧都不冲突，说明贪心漏排了，
那是算法 bug 而不是难度。

跑法：python verify_schedule.py                                  # 基线
      python verify_schedule.py --arcs arcs-scenario.json
              --conflicts conflicts-scenario.json --demand demand-scenario.json
              --schedule schedule-scenario.json
九项判据：不重不漏 / 已排内部零冲突 / 贪心极大性 / 原因成立 / 六个指标重算一致 /
分站明细 / 缺口性质与 demand_gaps 一致 / 可证上界 / 主规则与 rules 明细一致。
11-25 实跑：基线（281 段）与扩容场景（1139 段）两套都九项全绿。
"""
import argparse
import json
import sys
from collections import defaultdict
from datetime import datetime

sys.stdout.reconfigure(encoding="utf-8")


def T(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def conflict_minutes(a, b):
    """两段同站弧的间隔（重叠为负）。与 conflicts.py 同口径，但这里独立重算。"""
    first, second = (a, b) if T(a["start_utc"]) <= T(b["start_utc"]) else (b, a)
    return (T(second["start_utc"]) - T(first["end_utc"])).total_seconds() / 60.0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--arcs", default="arcs.json")
    ap.add_argument("--conflicts", default="conflicts.json")
    ap.add_argument("--demand", default="demand.json")
    ap.add_argument("--schedule", default="schedule.json")
    args = ap.parse_args()

    arcs = json.load(open(args.arcs, encoding="utf-8"))["arcs"]
    tasks = json.load(open(args.demand, encoding="utf-8"))["tasks"]
    sch = json.load(open(args.schedule, encoding="utf-8"))
    gap_need = float(sch["switch_gap_min"])
    byid = {a["id"]: a for a in arcs}
    assigned = [byid[r["arc_id"]] for r in sch["assignments"]]
    assigned_ids = set(a["id"] for a in assigned)
    unassigned_ids = set(u["arc_id"] for u in sch["unassigned"])
    failed = []

    print("输入 %s / %s" % (args.arcs, args.schedule))
    print("弧段 %d，已排 %d，落选 %d\n" % (len(arcs), len(assigned), len(unassigned_ids)))

    # 1) 不重不漏
    dup = len(sch["assignments"]) != len(assigned_ids)
    cover = assigned_ids | unassigned_ids
    print("[1] 排班表内无重复 id: %s；已排+落选=全集: %s（缺 %s 多 %s）"
          % (not dup, cover == set(byid),
             sorted(set(byid) - cover)[:5],
             sorted((assigned_ids & unassigned_ids))[:5]))
    if dup or cover != set(byid):
        failed.append("排班不重不漏检查失败")

    # 2) 已排班内部两两不冲突（按站分组暴力比，不看 conflicts.json）
    by_station = defaultdict(list)
    for a in assigned:
        by_station[a["station"]].append(a)
    internal = []
    for st, group in by_station.items():
        for i in range(len(group)):
            for j in range(i + 1, len(group)):
                g = conflict_minutes(group[i], group[j])
                if g < gap_need:
                    internal.append((st, group[i]["id"], group[j]["id"], round(g, 1)))
    print("[2] 已排班内部冲突对（必须为 0）: %d %s" % (len(internal), internal[:3]))
    if internal:
        failed.append("已排弧段内部存在冲突")

    # 3) 贪心极大性：落选弧必须至少与一段已排弧冲突
    viol = []
    for u in sch["unassigned"]:
        a = byid[u["arc_id"]]
        hits = [b["id"] for b in by_station[a["station"]]
                if conflict_minutes(a, b) < gap_need]
        if not hits:
            viol.append(u["arc_id"])
    print("[3] 落选但本可插入（贪心漏排，必须为 0）: %d %s" % (len(viol), viol[:5]))
    if viol:
        failed.append("存在本可插入却落选的弧段")

    # 4) 原因字段：非空 + blocked_by 确实在已排班里且确实与该段冲突
    bad_reason = []
    for u in sch["unassigned"]:
        if not u.get("reason"):
            bad_reason.append((u["arc_id"], "空原因"))
            continue
        b = byid.get(u["blocked_by"])
        if b is None or b["id"] not in assigned_ids:
            bad_reason.append((u["arc_id"], "挡它的弧不在已排班中"))
            continue
        if b["station"] != u["station"]:
            bad_reason.append((u["arc_id"], "挡它的弧跨站"))
            continue
        if conflict_minutes(byid[u["arc_id"]], b) >= gap_need:
            bad_reason.append((u["arc_id"], "与它其实不冲突"))
    print("[4] 原因不成立的落选条数: %d %s" % (len(bad_reason), bad_reason[:3]))
    if bad_reason:
        failed.append("落选原因不成立")

    # 5) 指标独立重算
    total_min = round(sum(a["duration_min"] for a in assigned), 1)
    avail_min = round(sum(a["duration_min"] for a in arcs), 1)
    sat_ids = set()
    for t in tasks:
        if any(aid in assigned_ids for aid in t["candidate_arcs"]):
            sat_ids.add((t["norad"], t["date_utc"]))
    m = sch["metrics"]
    checks = [
        ("assigned_count", len(assigned), m["assigned_count"]),
        ("total_min", total_min, m["total_min"]),
        ("antenna_util", round(total_min / avail_min, 4), m["antenna_util"]),
        ("demand_satisfied", len(sat_ids), m["demand_satisfied"]),
        ("demand_total", len(tasks), m["demand_total"]),
        ("unassigned_count", len(arcs) - len(assigned), m["unassigned_count"]),
    ]
    for k, want, got in checks:
        print("[5] %-17s 重算=%s 文件=%s %s" % (k, want, got, "OK" if want == got else "!!不符"))
        if want != got:
            failed.append("指标 %s 不符" % k)

    # 6) 分站明细 + 落选数与 conflicts.json 的一致性
    recalc_st = {}
    for a in assigned:
        s = recalc_st.setdefault(a["station"], {"assigned": 0, "min": 0.0})
        s["assigned"] += 1
        s["min"] = round(s["min"] + a["duration_min"], 1)
    print("[6] 分站明细一致: %s" % (recalc_st == m["by_station"]))
    if recalc_st != m["by_station"]:
        failed.append("分站明细不符")

    # 7) 需求缺口的性质：是「没排上」还是「几何上就没候选弧」
    no_cand = [t for t in tasks if not t["candidate_arcs"]]
    gaps = {(g["norad"], g["date_utc"]) for g in sch.get("demand_gaps", [])}
    unsat = {(t["norad"], t["date_utc"]) for t in tasks
             if not any(aid in assigned_ids for aid in t["candidate_arcs"])}
    print("[7] 未满足任务 %d 条，其中根本没有 >=30deg 候选弧的 %d 条（几何不可满足），"
          "有候选但没排上的 %d 条；与文件 demand_gaps 一致: %s"
          % (len(unsat), len(no_cand), len(unsat) - len(no_cand), gaps == unsat))
    if gaps != unsat:
        failed.append("demand_gaps 与未满足任务不一致")

    # 8) 结构性不可满足：可证上界要能自己算回来
    cadj = defaultdict(set)
    for c in json.load(open(args.conflicts, encoding="utf-8"))["conflicts"]:
        cadj[c["arc_a"]].add(c["arc_b"])
        cadj[c["arc_b"]].add(c["arc_a"])
    no_cand_n = len(no_cand)
    uniq = {t["norad"] + " " + t["date_utc"]: t["candidate_arcs"][0]
            for t in tasks if len(t["candidate_arcs"]) == 1}
    ks = sorted(uniq)
    clash = [(a, b) for i, a in enumerate(ks) for b in ks[i + 1:]
             if uniq[b] in cadj.get(uniq[a], ())]
    expected_clashes = [{"task_a": a, "task_b": b,
                         "arc_a": uniq[a], "arc_b": uniq[b]} for a, b in clash]
    parent = {k: k for k in ks}

    def find(k):
        while parent[k] != k:
            parent[k] = parent[parent[k]]
            k = parent[k]
        return k

    for a, b in clash:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra
    active = {k for pair in clash for k in pair}
    min_losses = len({find(k) for k in active})
    bound = len(tasks) - no_cand_n - min_losses
    got_f = m.get("feasibility", {})
    expected_no_cand = [{"norad": t["norad"], "satellite": t["satellite"],
                         "date_utc": t["date_utc"]} for t in no_cand]
    feasibility_ok = (
        got_f.get("tasks_without_candidate_arc", []) == expected_no_cand
        and got_f.get("unique_candidate_clashes", []) == expected_clashes
        and got_f.get("unique_candidate_min_losses") == min_losses
        and got_f.get("demand_upper_bound") == bound
        and m.get("demand_upper_bound") == bound
    )
    print("[8] 无可满足候选弧任务 %d（文件 %d）；唯一候选弧互斥任务对 %d（文件 %d）；"
          "互斥连通组 %d（文件 %s）；上界 %d（文件 %s）；完整一致: %s"
          % (no_cand_n, len(got_f.get("tasks_without_candidate_arc", [])),
             len(clash), len(got_f.get("unique_candidate_clashes", [])),
             min_losses, got_f.get("unique_candidate_min_losses"),
             bound, m.get("demand_upper_bound"), feasibility_ok))
    if not feasibility_ok:
        failed.append("需求可证上界明细不符")

    # 9) rules 里的备用规则口径要和顶层一致（主规则）
    pr = sch["score_rule"]
    ids_in_rule = set(sch["rules"][pr]["assigned_arc_ids"])
    print("[9] 主规则 %s 在 rules 明细与 assignments 一致: %s"
          % (pr, ids_in_rule == assigned_ids))
    if ids_in_rule != assigned_ids:
        failed.append("主规则明细与 assignments 不一致")

    print()
    if failed:
        print("复核失败：", "；".join(failed))
        raise SystemExit(1)
    print("九项排班复核全部通过。")


if __name__ == "__main__":
    main()
