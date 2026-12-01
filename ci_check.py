import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"


def load(name):
    with open(DATA / name, encoding="utf-8") as f:
        return json.load(f)


def main():
    with open(ROOT / "satellites.json", encoding="utf-8") as f:
        config = json.load(f)
    expected = {str(s["norad"]) for s in config["satellites"]}
    arcs_doc = load("arcs.json")
    conflicts_doc = load("conflicts.json")
    schedule_doc = load("schedule.json")
    arcs = arcs_doc.get("arcs", [])
    failed = []
    if not arcs:
        failed.append("弧段为空")
    if {str(a["norad"]) for a in arcs} != expected:
        failed.append("卫星覆盖不完整")
    if set(arcs_doc.get("tle", {})) != expected:
        failed.append("TLE 覆盖不完整")
    if float(arcs_doc.get("window_days", -1)) != 7.0:
        failed.append("窗口天数不是 7")
    if conflicts_doc.get("arcs_generated_utc") != arcs_doc.get("generated_utc"):
        failed.append("冲突未引用本次弧段")
    if schedule_doc.get("arcs_generated_utc") != arcs_doc.get("generated_utc"):
        failed.append("排班未引用本次弧段")
    if schedule_doc.get("conflicts_generated_utc") != conflicts_doc.get("generated_utc"):
        failed.append("排班未引用本次冲突")
    if schedule_doc.get("score_rule") != "demand_rare":
        failed.append("主规则不是 demand_rare")
    if failed:
        print("CI 数据契约失败：" + "；".join(failed))
        sys.exit(1)
    m = schedule_doc["metrics"]
    print("CI 数据契约通过：%d 段弧，%d 对冲突，排班 %d，需求 %d/%d，上界 %d"
          % (len(arcs), len(conflicts_doc["conflicts"]), m["assigned_count"],
             m["demand_satisfied"], m["demand_total"], m["demand_upper_bound"]))


if __name__ == "__main__":
    main()