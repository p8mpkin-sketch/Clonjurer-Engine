"""视觉修复 A/B: 同一批克隆工作区的副本上分别跑"旧流程"和"新流程", 对比修复前后分数(不改真实工作区)。

用法(两个进程可并行, 各自一份副本):
  python engine_bench/vision_repair/ab_repair.py --data <实例仓库> --ids 603,604 --mode new --out new.jsonl
  python engine_bench/vision_repair/ab_repair.py --data <实例仓库> --ids 603,604 --mode old --out old.jsonl
--mode old 复刻改动前三个入口的做法: 新建引擎直接复评(默认策略包/1920 视口), 拿存档分比较, 把最终分写回头条分。
--mode new 走 ai_vision_repair.repair_task(三个入口现在共用的实现)。
两种模式修完都用"恢复评分环境的新引擎"独立复评一次(verify), 并对修复前副本同样复评(verify_base),
用来判断保留下来的补丁是否真的让页面变好(而不是噪声)。模型配置取实例数据库里设置中心保存的那一套。
"""
import argparse
import json
import shutil
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
import config  # noqa: E402

TMP = Path(tempfile.mkdtemp(prefix="repair_ab_"))
config.WORKSPACE_ROOT = TMP / "workspaces"
config.WORKSPACE_ROOT.mkdir(parents=True)

from core import ai_vision_repair, cloner_engine, security  # noqa: E402
from core.browser_pool import SyncBrowserPool  # noqa: E402


class _DB:
    def __init__(self, row):
        self.row, self.writes = dict(row), []

    def get_task(self, tid):
        return dict(self.row)

    def update_task(self, tid, **k):
        self.writes.append(k)
        self.row.update(k)

    def __getattr__(self, n):
        return lambda *a, **k: None


class _Bus:
    def __init__(self):
        self.lines = []

    def publish(self, tid, stage, msg, level=None):
        self.lines.append(f"[{stage}] {msg}")


def _copy(src: Path, dst: Path):
    if dst.exists():
        shutil.rmtree(dst)
    shutil.copytree(src, dst, symlinks=True, ignore=shutil.ignore_patterns("flask_app", "*.zip"))


def _verify(row, ws, cfg, pool):
    """恢复评分环境后独立复评一次当前产物(不打补丁)。"""
    eng = cloner_engine.ClonerEngine(row["id"], _DB(row), _Bus(), pool)
    eng.ws = Path(ws)
    eng.cfg = dict(cfg)
    eng.bind_target(row["target_url"])
    vp = config.VIEWPORTS.get(eng.restore_score_state(), config.VIEWPORTS["desktop"])
    with pool.context(viewport={"width": vp["width"], "height": vp["height"]},
                      user_agent=cfg.get("user_agent") or config.DEFAULT_USER_AGENT) as ctx:
        d, _f, _r = eng._make_render_and_score(ctx)()
    return (d or {}).get("score")


def _old_flow(row, ws, ai_cfg, pool, bus):
    detail = json.loads((ws / "similarity_detail.json").read_text(encoding="utf-8")) \
        if (ws / "similarity_detail.json").is_file() else {}
    eng = cloner_engine.ClonerEngine(row["id"], _DB(row), bus, pool)
    eng.bind_target(row["target_url"])
    with pool.context(viewport={"width": 1920, "height": 1080}) as ctx:
        rep = ai_vision_repair.run_vision_repair(
            ws, ai_cfg, detail, lambda s, m: bus.publish(row["id"], s, m), eng._make_render_and_score(ctx),
            page_file=eng._main_page_file(), region_cells=eng._region_cells())
    final = rep.get("final_score")
    rep["headline_before"] = row["similarity_score"]
    rep["headline_after"] = final if final is not None else row["similarity_score"]   # 旧入口: 直接写回头条分
    return rep


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", required=True, help="实例仓库根目录(含 cloner.db 与 workspaces/)")
    ap.add_argument("--ids", required=True)
    ap.add_argument("--mode", choices=("old", "new"), required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--no-verify", action="store_true")
    a = ap.parse_args()
    import sqlite3
    data = Path(a.data)
    db = sqlite3.connect(data / "cloner.db")
    db.row_factory = sqlite3.Row
    st = {r["key"]: r["value"] for r in db.execute("select key, value from system_settings")}
    ai_cfg = {"base_url": (st.get("ai_base_url") or config.AI_API_BASE_URL).rstrip("/"),
              "api_key": security.decrypt_value(st.get("ai_api_key_enc", "")) or config.AI_API_KEY,
              "model": st.get("ai_model") or config.AI_MODEL}
    if not ai_cfg["api_key"]:
        sys.exit("实例没有配置视觉修复模型")
    for k, cast in (("ai_max_rounds", int), ("ai_target_score", float)):
        if st.get(k):
            setattr(config, {"ai_max_rounds": "AI_REPAIR_MAX_ROUNDS", "ai_target_score": "AI_REPAIR_TARGET_SCORE"}[k],
                    cast(st[k]))
    pool = SyncBrowserPool.instance(2)
    out = open(a.out, "a", encoding="utf-8")
    for tid in [int(x) for x in a.ids.split(",") if x]:
        row = dict(db.execute("select * from clone_tasks where id=?", (tid,)).fetchone())
        batch = db.execute("select config_json from batch_jobs where id=?", (row["batch_id"],)).fetchone()
        cfg = json.loads((batch["config_json"] if batch else None) or "{}")
        src = data / "workspaces" / str(tid)
        ws = config.WORKSPACE_ROOT / str(tid)
        base_ws = config.WORKSPACE_ROOT / f"{tid}_base"
        _copy(src, ws)
        row["workspace_path"] = str(ws)
        bus = _Bus()
        t0 = time.time()
        rec = {"task_id": tid, "url": row["target_url"], "mode": a.mode, "stored": row["similarity_score"]}
        try:
            if a.mode == "old":
                rep = _old_flow(row, ws, ai_cfg, pool, bus)
            else:
                fdb = _DB(row)
                rep = ai_vision_repair.repair_task(row, ws, cfg, ai_cfg, fdb, bus, pool,
                                                   lambda s, m: bus.publish(tid, s, m))
            rec.update({k: rep.get(k) for k in ("trigger_score", "baseline_measured", "final_score",
                                                 "headline_before", "headline_after", "changed", "improved")})
            rec["rounds"] = [{k: r.get(k) for k in ("round", "score_before", "score_after", "rolled_back",
                                                    "applied", "error")} for r in rep.get("rounds", [])]
            rec["diagnosis"] = [str(r.get("diagnosis") or "")[:200] for r in rep.get("rounds", [])]
            kept = any(r.get("score_after") is not None and not r.get("rolled_back") for r in rep.get("rounds", []))
            rec["kept"] = kept
            if kept and not a.no_verify:
                rec["verify"] = _verify(row, ws, cfg, pool)
                _copy(src, base_ws)
                rec["verify_base"] = _verify(row, base_ws, cfg, pool)
        except Exception as exc:  # noqa: BLE001
            rec["error"] = f"{type(exc).__name__}: {exc}"[:300]
        rec["elapsed_s"] = round(time.time() - t0, 1)
        rec["log_tail"] = [ln[:200] for ln in bus.lines if "AI-VISION" in ln][-12:]
        out.write(json.dumps(rec, ensure_ascii=False) + "\n")
        out.flush()
        print(json.dumps({k: rec.get(k) for k in ("task_id", "stored", "trigger_score", "final_score",
                                                  "headline_after", "kept", "verify", "verify_base", "error",
                                                  "elapsed_s")}, ensure_ascii=False), flush=True)
        shutil.rmtree(ws, ignore_errors=True)
        shutil.rmtree(base_ws, ignore_errors=True)
    shutil.rmtree(TMP, ignore_errors=True)


if __name__ == "__main__":
    main()
