# -*- coding: utf-8 -*-
"""arcs.py —— 可见弧段生成（本项目最小可交付集第一步）

链路：读 satellites.json 配置 -> 取 TLE（本地缓存优先）-> SGP4 传播
      -> 逐分钟粗扫仰角 -> 对候选弧段精确复算 10° 边界与秒级最高点
      -> 写 arcs.json（前端只读这份文件）

用法：
    python arcs.py                      # 默认 7 天，起点取当前整点
    python arcs.py --refresh            # 强制重新拉取 TLE
    python arcs.py --start 2026-11-25T00:00:00Z   # 固定起点，用于复现同一份结果
    python arcs.py --days 3 --out arcs_test.json

为什么起点默认取整点：后台每小时刷新一次，同一个小时内重复运行应当得到完全
相同的结果，否则前端页面每次刷新都会跳数，也没法做回归验证。
"""
import argparse
import json
import os
import sys
import urllib.request
from datetime import datetime, timezone

from skyfield.api import Loader, wgs84
from skyfield.sgp4lib import EarthSatellite

sys.stdout.reconfigure(encoding="utf-8")
sys.stderr.reconfigure(encoding="utf-8")

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(HERE, "satellites.json")
CACHE_DIR = os.path.join(HERE, "tle_cache")
DATA_DIR = os.path.join(HERE, "data")

CELESTRAK = "https://celestrak.org/NORAD/elements/gp.php?CATNR={}&FORMAT=TLE"
USER_AGENT = "qihang-hackathon-track2/0.2"

TLE_MAX_AGE_H = 12.0    # 本地缓存超过这个小时数就重新拉
TLE_MAX_EPOCH_D = 7.0   # TLE 历元超过这个天数，预报误差不可接受，强制重拉
HIGH_ELEV = 30.0        # 测控需求阈值：每星每天至少一段峰值仰角 >= 30 度的弧段
STEP = 60.0             # 扫描步长，秒


def load_config(path=None):
    with open(path or CONFIG_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


def fetch_tle(norad):
    """从 CelesTrak 拉一颗星的 TLE。

    坑：单星接口返回三行，第一行是星名。把星名当 line1 传进 SGP4 会得到
    1999-12-31 的伪历元和 NaN 位置，而且不报错，所以按行首字符判断取哪两行。
    """
    req = urllib.request.Request(
        CELESTRAK.format(norad), headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=90) as resp:
        text = resp.read().decode("utf-8", "replace")
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    for i in range(len(lines) - 1):
        if lines[i].startswith("1 ") and lines[i + 1].startswith("2 "):
            return lines[i], lines[i + 1]
    raise ValueError("NORAD %s 返回内容里找不到 TLE 两行: %r" % (norad, lines[:3]))


def cache_path(norad, cache_dir=None):
    return os.path.join(cache_dir or CACHE_DIR, "%s.json" % norad)


def cache_read(norad, cache_dir=None):
    path = cache_path(norad, cache_dir)
    if not os.path.exists(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError):
        return None


def cache_write(norad, line1, line2, epoch_iso, cache_dir=None):
    os.makedirs(cache_dir or CACHE_DIR, exist_ok=True)
    rec = {
        "norad": norad,
        "line1": line1,
        "line2": line2,
        "tle_epoch_utc": epoch_iso,
        "fetched_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "source": "CelesTrak gp.php CATNR=%s" % norad,
    }
    with open(cache_path(norad, cache_dir), "w", encoding="utf-8") as f:
        json.dump(rec, f, ensure_ascii=False, indent=1)
    return rec


def parse_iso(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def hours_since(iso):
    return (datetime.now(timezone.utc) - parse_iso(iso)).total_seconds() / 3600.0


def get_tle(norad, ts, refresh=False, cache_dir=None):
    """返回 (line1, line2, 信息字典)。缓存够新就用缓存，否则重新拉。"""
    rec = None if refresh else cache_read(norad, cache_dir)
    now_tt = ts.now().tt
    if rec is not None:
        age_h = hours_since(rec["fetched_utc"])
        # skyfield 里 Time - Time 直接返回「天数」浮点，不是 Time 对象
        epoch_age_d = now_tt - ts.from_datetime(parse_iso(rec["tle_epoch_utc"])).tt
        if age_h <= TLE_MAX_AGE_H and epoch_age_d <= TLE_MAX_EPOCH_D:
            return rec["line1"], rec["line2"], {
                "from_cache": True, "fetched_utc": rec["fetched_utc"],
                "tle_epoch_utc": rec["tle_epoch_utc"],
                "cache_age_h": round(age_h, 2),
                "epoch_age_d": round(epoch_age_d, 2),
            }
        print("   缓存过期（缓存 %.1f h / 历元 %.1f d），重新拉取" % (age_h, epoch_age_d))

    line1, line2 = fetch_tle(norad)
    sat = EarthSatellite(line1, line2, norad, ts)
    epoch_iso = sat.epoch.utc_strftime("%Y-%m-%dT%H:%M:%SZ")
    rec = cache_write(norad, line1, line2, epoch_iso, cache_dir)
    return line1, line2, {
        "from_cache": False, "fetched_utc": rec["fetched_utc"],
        "tle_epoch_utc": epoch_iso, "cache_age_h": 0.0,
        "epoch_age_d": round(now_tt - sat.epoch.tt, 2),
    }


def scan(satellites, stations, start, days, min_elev):
    """逐分钟粗扫，再对每条候选弧段精确复算起止边界与最高仰角。

    粗扫负责快速发现过境；二分法定位 10 度进出时刻，弧段内每秒采样取最高点，
    避免近天顶过境在相邻分钟样本之间出现陡峭峰值而被漏掉。
    """
    steps = int(days * 86400 / STEP)
    times = [start + i * STEP / 86400.0 for i in range(steps)]

    # 地面站位置与卫星无关，先算一次给所有卫星复用
    station_samples = []
    for st in stations:
        obs = wgs84.latlon(st["lat"], st["lon"], elevation_m=st["alt_m"])
        station_samples.append((st["name"], obs, [obs.at(t) for t in times]))

    arcs = []
    summary = []
    for sat_name, norad, sat in satellites:
        geocs = [sat.at(t) for t in times]
        for st_name, obs, obs_samples in station_samples:
            n_pass = 0
            peak_all = 0.0
            high_samples = 0
            inside = False
            cur_start = 0
            station_arc_start = len(arcs)
            for k in range(steps):
                el = (geocs[k] - obs_samples[k]).altaz()[0].degrees
                if el >= min_elev:
                    if not inside:
                        inside = True
                        n_pass += 1
                        cur_start = k
                    if el >= HIGH_ELEV:
                        high_samples += 1
                elif inside:
                    inside = False
                    arc = make_arc(len(arcs), norad, sat_name, st_name,
                                   sat, obs, times, cur_start, k, min_elev)
                    arcs.append(arc)
                    peak_all = max(peak_all, arc["peak_elev_deg"])
            if inside:
                # 窗口末尾还没落下的弧段，按扫描终点截断
                arc = make_arc(len(arcs), norad, sat_name, st_name,
                               sat, obs, times, cur_start, steps, min_elev)
                arcs.append(arc)
                peak_all = max(peak_all, arc["peak_elev_deg"])
            summary.append({
                "satellite": sat_name, "station": st_name, "passes": n_pass,
                "total_min": round(sum(a["duration_min"] for a in arcs[station_arc_start:]), 1),
                "peak_elev_deg": round(peak_all, 1),
                "high_elev_min": round(high_samples * STEP / 60.0, 1),
            })
    return arcs, summary


def elevation_at(sat, obs, t):
    return float((sat.at(t) - obs.at(t)).altaz()[0].degrees)


def refine_window(sat, obs, times, k0, k1, min_elev):
    start_t = times[k0]
    if k0 > 0:
        lo, hi = times[k0 - 1], times[k0]
        for _ in range(18):
            mid = lo + (hi - lo) * 0.5
            if elevation_at(sat, obs, mid) >= min_elev:
                hi = mid
            else:
                lo = mid
        start_t = hi

    if k1 < len(times):
        lo, hi = times[k1 - 1], times[k1]
        for _ in range(18):
            mid = lo + (hi - lo) * 0.5
            if elevation_at(sat, obs, mid) >= min_elev:
                lo = mid
            else:
                hi = mid
        end_t = lo
    else:
        end_t = times[-1] + STEP / 86400.0

    peak_times = start_t.ts.tt_jd([
        start_t.tt + i / 86400.0
        for i in range(int((end_t.tt - start_t.tt) * 86400) + 1)
    ])
    peak_els = (sat.at(peak_times) - obs.at(peak_times)).altaz()[0].degrees
    peak_idx = max(range(len(peak_els)), key=lambda i: float(peak_els[i]))
    return start_t, end_t, peak_times[peak_idx], float(peak_els[peak_idx])


def make_arc(idx, norad, sat_name, st_name, sat, obs, times, k0, k1, min_elev):
    start_t, end_t, peak_t, peak = refine_window(sat, obs, times, k0, k1, min_elev)
    return {
        "id": idx,
        "norad": norad,
        "satellite": sat_name,
        "station": st_name,
        "start_utc": start_t.utc_strftime("%Y-%m-%dT%H:%M:%SZ"),
        "end_utc": end_t.utc_strftime("%Y-%m-%dT%H:%M:%SZ"),
        "duration_min": round((end_t.tt - start_t.tt) * 1440.0, 1),
        "peak_elev_deg": round(peak, 1),
        "peak_time_utc": peak_t.utc_strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


def main():
    ap = argparse.ArgumentParser(description="生成地面站可见弧段")
    ap.add_argument("--days", type=float, default=7.0)
    ap.add_argument("--start", default=None,
                    help="扫描起点 ISO UTC，默认当前整点")
    ap.add_argument("--refresh", action="store_true", help="强制重新拉取 TLE")
    ap.add_argument("--cache-dir", default=None,
                    help="TLE 缓存目录，默认 tle_cache；试跑时可指定独立目录")
    ap.add_argument("--config", default=None,
                    help="配置文件，默认 satellites.json；扩容场景用 satellites-scenario.json")
    ap.add_argument("--out", default=os.path.join(HERE, "arcs.json"))
    args = ap.parse_args()

    cfg = load_config(args.config)
    min_elev = float(cfg.get("min_elev_deg", 10.0))

    load = Loader(DATA_DIR)
    ts = load.timescale()

    if args.start:
        start_dt = parse_iso(args.start)
        if start_dt.tzinfo is None:
            start_dt = start_dt.replace(tzinfo=timezone.utc)
    else:
        now_dt = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
        start_dt = now_dt
    start = ts.from_datetime(start_dt)

    print("扫描起点 %s，%g 天，步长 %.0f 秒，最小仰角 %.1f 度"
          % (start_dt.strftime("%Y-%m-%d %H:%M UTC"), args.days, STEP, min_elev))
    print()

    satellites = []
    tle_info = {}
    for s in cfg["satellites"]:
        norad = s["norad"]
        try:
            line1, line2, info = get_tle(norad, ts, refresh=args.refresh,
                                         cache_dir=args.cache_dir)
        except Exception as exc:
            print("!! %s (%s) TLE 获取失败: %s" % (s["name_cn"], norad, exc))
            continue
        sat = EarthSatellite(line1, line2, s["name_cn"], ts)
        satellites.append((s["name_cn"], norad, sat))
        tle_info[norad] = info
        print("%-16s %-6s TLE %s  历元 %s（距今 %.2f 天）" % (
            s["name_cn"], norad,
            "缓存" if info["from_cache"] else "新拉",
            info["tle_epoch_utc"], info["epoch_age_d"]))

    if not satellites:
        raise SystemExit("一颗星的 TLE 都没拿到，先排查网络（见核实文档第七节 DNS）。")

    print()
    arcs, summary = scan(satellites, cfg["stations"], start, args.days, min_elev)

    row = "%-16s %-12s %6s %10s %9s %10s"
    print(row % ("卫星", "地面站", "窗口数", "总时长min", "最高仰角", ">=30deg min"))
    print("-" * 70)
    last = None
    for r in summary:
        if last and last != r["satellite"]:
            print()
        last = r["satellite"]
        print(row % (r["satellite"], r["station"], r["passes"], r["total_min"],
                     r["peak_elev_deg"], r["high_elev_min"]))

    out = {
        "generated_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "config": os.path.basename(args.config or CONFIG_PATH),
        "scenario": cfg.get("scenario", "两校三星基线"),
        "window_start_utc": start_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "window_days": args.days,
        "step_sec": STEP,
        "min_elev_deg": min_elev,
        "high_elev_deg": HIGH_ELEV,
        "tle": tle_info,
        "arcs": arcs,
    }
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
    print()
    print("已写出 %d 段弧段 -> %s" % (len(arcs), args.out))


if __name__ == "__main__":
    main()
