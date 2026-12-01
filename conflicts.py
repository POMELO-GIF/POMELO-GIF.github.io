# -*- coding: utf-8 -*-
"""conflicts.py —— 冲突建模（最小可交付集第二步）

读 arcs.json + satellites.json，产出两样东西：

1. `conflicts.json`（给前端的契约文件）：同一根天线上互相抢时间的弧段对。
   判据两条：
     - overlap：两段时间上重叠；
     - gap：不重叠但间隔小于天线切换所需时间 switch_gap_min（默认 2 分钟）。
   每对记 station / arc_a / arc_b / type / detail_min。
   detail_min 的符号有讲究：overlap 为负（重叠了多少分钟），gap 为正（实际间隔多少分钟），
   前端悬浮提示直接用它，不用再自己算。

2. `demand.json`（排班器内部用，不给前端）：把"每颗卫星每天至少要有一次
   峰值仰角 >= 30° 的测控机会"这条需求，翻译成每天每星有哪些候选弧段。

只算同一地面站内部的冲突。不同站之间不冲突，因为它们是两根独立的天线。

用法：python conflicts.py [--arcs arcs.json] [--out conflicts.json]
"""
import argparse
import json
import os
import sys
from datetime import datetime, timezone

sys.stdout.reconfigure(encoding="utf-8")
sys.stderr.reconfigure(encoding="utf-8")

HERE = os.path.dirname(os.path.abspath(__file__))


def parse_iso(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def load_json(path):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def build_conflicts(arcs, switch_gap):
    """同站内两两比较。弧段在 arcs.json 里是按卫星分组的，同站不一定时间有序，
    所以先按站分桶并按开始时间排序，再对每桶做两两比较。"""
    by_station = {}
    for arc in arcs:
        by_station.setdefault(arc["station"], []).append(arc)

    conflicts = []
    for station, group in by_station.items():
        group.sort(key=lambda a: a["start_utc"])
        n = len(group)
        for i in range(n):
            a = group[i]
            a_end = parse_iso(a["end_utc"])
            for j in range(i + 1, n):
                b = group[j]
                b_start = parse_iso(b["start_utc"])
                # 已按开始时间排序：b 开始得比 a 结束还晚且间隔够了，后面的更晚，可提前收
                gap_min = (b_start - a_end).total_seconds() / 60.0
                if gap_min >= switch_gap:
                    break
                overlap = gap_min < 0
                conflicts.append({
                    "station": station,
                    "arc_a": a["id"],
                    "arc_b": b["id"],
                    "type": "overlap" if overlap else "gap",
                    "detail_min": round(gap_min, 1),
                    "same_satellite": a["norad"] == b["norad"],
                })
    return conflicts


def build_demand(arcs, high_elev):
    """每颗卫星每一天：候选弧段（峰值仰角 >= high_elev）有哪些。

    按 start_utc 所在的 UTC 日期分天。注意这里用 UTC 日期，与前端展示的
    北京时间可能跨天，排班器口径统一用 UTC，报告里说明。
    """
    tasks = {}
    for arc in arcs:
        day = arc["start_utc"][:10]
        key = (arc["norad"], arc["satellite"], day)
        slot = tasks.setdefault(key, {"candidate_arcs": [], "all_arcs": []})
        slot["all_arcs"].append(arc["id"])
        if arc["peak_elev_deg"] >= high_elev:
            slot["candidate_arcs"].append(arc["id"])

    out = []
    for (norad, name, day), slot in sorted(tasks.items()):
        out.append({
            "norad": norad,
            "satellite": name,
            "date_utc": day,
            "required": True,
            "candidate_arcs": slot["candidate_arcs"],
            "arcs_today": len(slot["all_arcs"]),
        })
    return out


def main():
    ap = argparse.ArgumentParser(description="弧段冲突建模")
    ap.add_argument("--arcs", default=os.path.join(HERE, "arcs.json"))
    ap.add_argument("--config", default=os.path.join(HERE, "satellites.json"))
    ap.add_argument("--out", default=os.path.join(HERE, "conflicts.json"))
    ap.add_argument("--demand-out", default=os.path.join(HERE, "demand.json"))
    args = ap.parse_args()

    arcs_doc = load_json(args.arcs)
    cfg = load_json(args.config)
    arcs = arcs_doc["arcs"]
    switch_gap = float(cfg.get("switch_gap_min", 2.0))
    high_elev = float(arcs_doc.get("high_elev_deg", 30.0))

    if not arcs:
        raise SystemExit("arcs.json 里没有弧段，先跑 arcs.py。")

    conflicts = build_conflicts(arcs, switch_gap)
    demand = build_demand(arcs, high_elev)

    per_station = {}
    per_type = {"overlap": 0, "gap": 0}
    for c in conflicts:
        per_station[c["station"]] = per_station.get(c["station"], 0) + 1
        per_type[c["type"]] += 1

    doc = {
        "generated_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "arcs_generated_utc": arcs_doc.get("generated_utc"),
        "switch_gap_min": switch_gap,
        "counts": {
            "total": len(conflicts),
            "by_type": per_type,
            "by_station": per_station,
            "arcs_total": len(arcs),
        },
        "conflicts": conflicts,
    }
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(doc, f, ensure_ascii=False, indent=1)

    ddoc = {
        "generated_utc": doc["generated_utc"],
        "high_elev_deg": high_elev,
        "note": "内部文件，排班器用；前端只读 conflicts.json",
        "tasks": demand,
    }
    with open(args.demand_out, "w", encoding="utf-8") as f:
        json.dump(ddoc, f, ensure_ascii=False, indent=1)

    print("弧段总数 %d，切换间隔 %.1f min，需求阈值仰角 %.0f deg"
          % (len(arcs), switch_gap, high_elev))
    print("冲突对总数 %d：overlap %d，gap %d"
          % (len(conflicts), per_type["overlap"], per_type["gap"]))
    for st in sorted(per_station):
        print("   %-12s %d 对" % (st, per_station[st]))
    no_cand = sum(1 for t in demand if not t["candidate_arcs"])
    print("需求任务 %d 条（星×天），其中当天无 >=%.0f deg 候选弧段的 %d 条"
          % (len(demand), high_elev, no_cand))
    print("写出 -> %s / %s" % (args.out, args.demand_out))


if __name__ == "__main__":
    main()
