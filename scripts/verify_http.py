#!/usr/bin/env python3
"""对正在运行的服务做端到端语义核对（仅用标准库）。

用法：
    python3 scripts/verify_http.py [--base-url http://127.0.0.1:8000]

也可在 `docker compose up --build` 之后运行：
    BASE_URL=http://localhost:8000 python3 scripts/verify_http.py

脚本会调用 /api/demo/seed（先重置），完整走一遍“遮屏跨句 → 恢复后改词 →
回单区间 → 同号重报 → 改回旧词出新版本 → 从未显示给空表”，任何断言失败
都会以非零码退出。
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
from typing import Any

PASS = 0
FAIL = 0


def _request(base: str, method: str, path: str, body: dict | None = None):
    url = base.rstrip("/") + path
    data = None
    headers = {"Accept": "application/json"}
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, dict(resp.headers), (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8")
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            payload = raw
        return exc.code, dict(exc.headers), payload


def check(name: str, condition: bool, detail: str = "") -> None:
    global PASS, FAIL
    if condition:
        PASS += 1
        print(f"  ✅ {name}")
    else:
        FAIL += 1
        print(f"  ❌ {name} {detail}")


def step(title: str) -> None:
    print(f"\n=== {title} ===")


def main() -> int:
    parser = argparse.ArgumentParser(description="字幕勘误接口端到端核对")
    parser.add_argument(
        "--base-url",
        default=__import__("os").environ.get("BASE_URL", "http://127.0.0.1:8000"),
    )
    args = parser.parse_args()
    base = args.base_url

    # 等待健康检查
    print(f"等待服务 {base} ...")
    healthy = False
    last_err = None
    for _ in range(60):
        try:
            status, _, health = _request(base, "GET", "/api/health")
            if status == 200 and health.get("status") == "ok":
                healthy = True
                print(f"  健康检查通过：{health}")
                break
        except Exception as exc:  # noqa: BLE001
            last_err = exc
            time.sleep(1)
    if not healthy:
        print(f"无法连接服务：{last_err}")
        return 2

    # 1. 载入演示剧本（内部先重置）
    step("1. 一键载入演示字幕")
    status, _, seed = _request(base, "POST", "/api/demo/seed")
    check("seed 返回 200", status == 200, f"status={status} body={seed}")
    cues = seed.get("seeded", []) if isinstance(seed, dict) else []
    check("载入 5 条字幕", len(cues) == 5, f"got {len(cues)}")
    check(
        "字幕编号为 1..5 且区间互不重叠",
        [c["cue_no"] for c in cues] == ["1", "2", "3", "4", "5"],
    )

    # 2. 初始状态：时钟 0，左闭右开命中 S1
    step("2. 初始状态（时钟 0）")
    status, _, state = _request(base, "GET", "/api/state")
    check("state 200", status == 200)
    check("时钟为 0", state.get("clock_ms") == 0, str(state))
    check("未遮屏", state.get("masked") is False)
    check(
        "t=0 命中 S1 [0,4000) 第 0 版",
        (state.get("screen") or {}).get("cue", {}).get("cue_no") == "1",
        str(state.get("screen")),
    )

    # 3. 推进到 2000：S1 已显示 [0,2000)
    step("3. 推进到 2000ms")
    status, _, adv = _request(base, "POST", "/api/clock/advance", {"to_ms": 2000})
    check("advance 200", status == 200, str(adv))
    check("时钟更新为 2000", adv.get("clock_ms") == 2000)
    check(
        "跨越 S1 且可见",
        len(adv.get("crossed", [])) == 1
        and adv["crossed"][0]["cue_no"] == "1"
        and adv["crossed"][0]["visible"] is True
        and adv["crossed"][0]["overlap_start_ms"] == 0
        and adv["crossed"][0]["overlap_end_ms"] == 2000,
        str(adv.get("crossed")),
    )

    # 4. 遮屏 @2000
    step("4. 遮屏（时钟停在 2000，遮屏时钟照走）")
    status, _, mask = _request(base, "POST", "/api/mask")
    check("mask 200 且 changed", status == 200 and mask.get("changed") is True, str(mask))
    check("遮屏起点 2000", mask.get("mask_start_ms") == 2000)
    status, _, state = _request(base, "GET", "/api/state")
    check("state.masked=true 且屏幕为空", state.get("masked") is True
          and state.get("screen", {}).get("cue") is None, str(state))

    # 5. 遮屏下一次推进到 12000，跨 S1 尾 / S2 / S3 头
    step("5. 遮屏跨句推进 2000 -> 12000")
    status, _, adv = _request(base, "POST", "/api/clock/advance", {"to_ms": 12000})
    check("advance 200", status == 200)
    crossed = adv.get("crossed", [])
    check(
        "一次跨越 S1/S2/S3",
        [c["cue_no"] for c in crossed] == ["1", "2", "3"],
        str([(c["cue_no"], c["overlap_start_ms"], c["overlap_end_ms"]) for c in crossed]),
    )
    check("三段在遮屏下均不可见", all(c["visible"] is False for c in crossed), str(crossed))
    cue3_cross = next((c for c in crossed if c["cue_no"] == "3"), None)
    check(
        "S3 被跨越的是 [8000,12000)（遮屏段）",
        cue3_cross is not None
        and cue3_cross["overlap_start_ms"] == 8000
        and cue3_cross["overlap_end_ms"] == 12000,
        str(cue3_cross),
    )

    # 6. 恢复 @12000：按当前时刻命中 S3，错词“李教授”在屏
    step("6. 恢复显示（当前时刻 12000 命中 S3）")
    status, _, rec = _request(base, "POST", "/api/recover")
    check("recover 200 changed", status == 200 and rec.get("changed") is True, str(rec))
    check("遮屏区间终点 12000", rec.get("mask_end_ms") == 12000)
    screen_cue = (rec.get("screen") or {}).get("cue") or {}
    check(
        "恢复后显示 S3 第 0 版且含错词“李教授”",
        screen_cue.get("cue_no") == "3"
        and screen_cue.get("version_no") == 0
        and "李教授" in screen_cue.get("text", ""),
        str(screen_cue),
    )

    # 7. 再推进 1000ms：S3 错词版本实际显示 [12000,13000)
    step("7. 恢复后推进到 13000（错词实际上屏 1 秒）")
    status, _, adv = _request(base, "POST", "/api/clock/advance", {"to_ms": 13000})
    cue3_cross = next((c for c in adv.get("crossed", []) if c["cue_no"] == "3"), None)
    check(
        "S3 v0 在 [12000,13000) 可见",
        cue3_cross is not None
        and cue3_cross["visible"] is True
        and cue3_cross["version_no"] == 0
        and cue3_cross["overlap_start_ms"] == 12000
        and cue3_cross["overlap_end_ms"] == 13000,
        str(cue3_cross),
    )

    # 8. 更正 S3：李 -> 王，取回单
    step("8. 提交更正 CORR-DEMO-001（恢复后改词）")
    payload = {
        "correction_no": "CORR-DEMO-001",
        "cue_no": "3",
        "new_text": "下面有请王教授上台发言。",
    }
    status, headers, receipt = _request(base, "POST", "/api/corrections", payload)
    check("更正首次提交返回 201", status == 201, f"status={status} body={receipt}")
    check("被替换版本是 v0（李教授）",
          receipt.get("replaced_version_no") == 0
          and "李教授" in receipt.get("replaced_text", ""), str(receipt))
    check("新版本号为 1", receipt.get("new_version_no") == 1, str(receipt))
    intervals = receipt.get("displayed_intervals")
    check(
        "回单区间恰为 [{12000,13000}]（遮屏跨句段不计）",
        intervals == [{"start_ms": 12000, "end_ms": 13000}],
        f"intervals={intervals}",
    )
    check("显示总时长 1000ms", receipt.get("displayed_total_ms") == 1000)
    check("更正时刻未遮屏、时钟 13000",
          receipt.get("masked_at_correction") is False
          and receipt.get("clock_ms_at_correction") == 13000)
    check("首次提交 replayed=false", receipt.get("replayed") is False)
    print(f"    回单：{json.dumps(receipt, ensure_ascii=False)}")

    # 9. 同更正号重报原请求 -> 原回单
    step("9. 同一更正号重报原请求（幂等）")
    status, headers2, replay = _request(base, "POST", "/api/corrections", payload)
    check("重报返回 200", status == 200, f"status={status}")
    check("带 X-Idempotent-Replay: 1",
          headers2.get("X-Idempotent-Replay") == "1"
          or headers2.get("x-idempotent-replay") == "1", str(headers2))
    check("replayed=true 且区间与原回单一致",
          replay.get("replayed") is True
          and replay.get("displayed_intervals") == intervals
          and replay.get("new_version_no") == 1, str(replay))
    status, _, fetched = _request(base, "GET", "/api/corrections/CORR-DEMO-001")
    check("GET 取回落库原回单（replayed=false）",
          status == 200 and fetched.get("replayed") is False
          and fetched.get("displayed_intervals") == intervals)
    status, _, cue3 = _request(base, "GET", "/api/cues/3")
    check("S3 只有 2 个版本（重报未产生新版本）",
          status == 200 and len(cue3.get("versions", [])) == 2, str(cue3))

    # 10. 同号不同内容 -> 409
    step("10. 同更正号不同请求 -> 409")
    status, _, conflict = _request(
        base,
        "POST",
        "/api/corrections",
        {
            "correction_no": "CORR-DEMO-001",
            "cue_no": "3",
            "new_text": "下面有请张教授上台发言。",
        },
    )
    check("返回 409", status == 409, f"status={status} body={conflict}")

    # 11. 改词只影响往后：推进 [13000,14000) 应显示 v1（王教授）
    step("11. 改词后推进到 14000（验证只影响往后）")
    status, _, adv = _request(base, "POST", "/api/clock/advance", {"to_ms": 14000})
    cue3_cross = next((c for c in adv.get("crossed", []) if c["cue_no"] == "3"), None)
    check(
        "[13000,14000) 显示的是 v1“王教授”",
        cue3_cross is not None
        and cue3_cross["version_no"] == 1
        and "王教授" in cue3_cross["text"],
        str(cue3_cross),
    )

    # 12. 改回旧词“李教授” -> 新一版 v2；v1 回单 [13000,14000)
    step("12. 改回旧词也算新一版")
    revert_payload = {
        "correction_no": "CORR-DEMO-002",
        "cue_no": "3",
        "new_text": "下面有请李教授上台发言。",
    }
    status, _, receipt2 = _request(base, "POST", "/api/corrections", revert_payload)
    check("更正返回 201", status == 201, str(receipt2))
    check("新版本号为 2（即使文字同 v0）", receipt2.get("new_version_no") == 2)
    check("被替换的是 v1 王教授",
          receipt2.get("replaced_version_no") == 1
          and "王教授" in receipt2.get("replaced_text", ""))
    check("v1 实际显示区间 [{13000,14000}]",
          receipt2.get("displayed_intervals") == [{"start_ms": 13000, "end_ms": 14000}],
          str(receipt2.get("displayed_intervals")))
    status, _, cue3 = _request(base, "GET", "/api/cues/3")
    versions = cue3.get("versions", [])
    check("S3 共 3 个版本", len(versions) == 3, str(versions))
    check("v2 文字与 v0 相同但版本号/更正号不同",
          versions[0]["version_no"] == 0 and versions[0]["text"] == versions[2]["text"]
          and versions[2]["version_no"] == 2
          and versions[2]["correction_no"] == "CORR-DEMO-002", str(versions))

    # 13. 从未显示过的字幕 5 勘误 -> 空表
    step("13. 对尚未上屏的 S5 勘误 -> 空回单")
    status, _, empty = _request(
        base,
        "POST",
        "/api/corrections",
        {
            "correction_no": "CORR-EMPTY-001",
            "cue_no": "5",
            "new_text": "明天上午九点另有一场专家访谈。",
        },
    )
    check("返回 201", status == 201, str(empty))
    check("回单区间为空表", empty.get("displayed_intervals") == []
          and empty.get("displayed_total_ms") == 0, str(empty))

    # 14. 时钟回退被拒
    step("14. 时钟只许前进")
    status, _, bad = _request(base, "POST", "/api/clock/advance", {"to_ms": 1000})
    check("回退返回 400", status == 400, f"status={status}")

    # 15. 时间轴总览与回单列表
    step("15. 时间轴与回单列表核对")
    status, _, tl = _request(base, "GET", "/api/timeline")
    pieces = tl.get("pieces", [])
    check("时间轴 200", status == 200)
    check(
        "存在遮屏段 [2000,12000)",
        any(p["kind"] == "masked" and p["start_ms"] == 2000 and p["end_ms"] == 12000
            for p in pieces),
        str(pieces),
    )
    check(
        "存在 S3 v0 实显段 [12000,13000)",
        any(p["kind"] == "cue" and p["cue_no"] == "3" and p["version_no"] == 0
            and p["start_ms"] == 12000 and p["end_ms"] == 13000 for p in pieces),
    )
    check(
        "存在 S3 v1 实显段 [13000,14000)",
        any(p["kind"] == "cue" and p["cue_no"] == "3" and p["version_no"] == 1
            and p["start_ms"] == 13000 and p["end_ms"] == 14000 for p in pieces),
    )
    status, _, receipts = _request(base, "GET", "/api/corrections")
    check("共 3 张回单且按落库顺序",
          [r["correction_no"] for r in receipts]
          == ["CORR-DEMO-001", "CORR-DEMO-002", "CORR-EMPTY-001"],
          str([r.get("correction_no") for r in receipts]))

    # 16. 换场：新剧本备齐前原场可用，启用后旧场退出查询
    step("16. 换场语义（原场续播 -> 载入新剧本 -> 旧场退出查询）")
    # 先在当前新场里再造一个“原场”：建两条字幕、推进、留一张回单
    _request(base, "POST", "/api/reset")
    _request(base, "POST", "/api/cues",
             {"cue_no": "OLD-A", "text": "原场第一句", "start_ms": 0, "end_ms": 4000})
    _request(base, "POST", "/api/cues",
             {"cue_no": "OLD-B", "text": "原场第二句", "start_ms": 4000, "end_ms": 8000})
    _request(base, "POST", "/api/clock/advance", {"to_ms": 3000})
    status, _, old_rc = _request(
        base, "POST", "/api/corrections",
        {"correction_no": "OLD-1", "cue_no": "OLD-A", "new_text": "原场第一句（已改）"},
    )
    check("原场回单已落库", status == 201
          and old_rc.get("displayed_intervals") == [{"start_ms": 0, "end_ms": 3000}],
          str(old_rc))
    check("换场前查询只见原场",
          [c["cue_no"] for c in _request(base, "GET", "/api/cues")[2]] == ["OLD-A", "OLD-B"]
          and [r["correction_no"] for r in _request(base, "GET", "/api/corrections")[2]] == ["OLD-1"])

    status, _, seeded = _request(base, "POST", "/api/demo/seed")
    check("载入新剧本返回 200 且含 5 条字幕（switched=true）", status == 200
          and [c["cue_no"] for c in seeded.get("seeded", [])] == ["1", "2", "3", "4", "5"]
          and seeded.get("switched") is True,
          str(seeded))
    status, _, after = _request(base, "GET", "/api/state")
    check("换场后时钟归零、解除遮屏、屏幕是剧本第一句",
          after.get("clock_ms") == 0 and after.get("masked") is False
          and (after.get("screen") or {}).get("cue", {}).get("cue_no") == "1",
          str(after))
    check("换场后旧场字幕退出查询",
          [c["cue_no"] for c in _request(base, "GET", "/api/cues")[2]]
          == ["1", "2", "3", "4", "5"])
    check("换场后旧场回单退出查询",
          _request(base, "GET", "/api/corrections")[2] == []
          and _request(base, "GET", "/api/corrections/OLD-1")[0] == 404)
    check("换场后旧场字幕按编号查询 404",
          _request(base, "GET", "/api/cues/OLD-A")[0] == 404)

    # 17. 原始故障复现：旧场里的“补录”不再拖垮新剧本载入
    step("17. 补录不再与剧本撞车（旧场字幕隔离在新场之外）")
    _request(base, "POST", "/api/reset")
    # 原场：一条上过屏、改过词的字幕；再加一条“补录”，其区间 [5000,6000)
    # 与演示剧本 S2 [4000,8000) 相撞——旧版非原子实现会因此在载入中途报错。
    status, _, _ = _request(base, "POST", "/api/cues",
             {"cue_no": "P-A", "text": "续播第一句", "start_ms": 10000, "end_ms": 12000})
    _request(base, "POST", "/api/clock/advance", {"to_ms": 12000})
    status, _, p_rc = _request(
        base, "POST", "/api/corrections",
        {"correction_no": "P-1", "cue_no": "P-A", "new_text": "续播第一句（改）"},
    )
    check("原场回单已落库", status == 201
          and p_rc.get("displayed_intervals") == [{"start_ms": 10000, "end_ms": 12000}],
          str(p_rc))
    status, _, sup = _request(base, "POST", "/api/cues",
             {"cue_no": "SUP", "text": "补录句", "start_ms": 5000, "end_ms": 6000})
    check("补录字幕落在原场（与剧本 S2 区间相撞）", status == 201, str(sup))
    status, _, seeded = _request(base, "POST", "/api/demo/seed")
    check("有相撞补录时载入仍成功（旧场隔离，不再残场）", status == 200
          and [c["cue_no"] for c in seeded.get("seeded", [])] == ["1", "2", "3", "4", "5"],
          f"status={status}")
    status, _, st = _request(base, "GET", "/api/state")
    check("载入后时钟归零且屏幕为剧本第一句",
          st.get("clock_ms") == 0 and (st.get("screen") or {}).get("cue", {}).get("cue_no") == "1",
          str(st))
    check("补录字幕与原场回单均已退出新场查询",
          "SUP" not in [c["cue_no"] for c in _request(base, "GET", "/api/cues")[2]]
          and _request(base, "GET", "/api/corrections")[2] == []
          and _request(base, "GET", "/api/corrections/P-1")[0] == 404)

    # 18. 续播：载入失败（事务中途异常）后原场继续推进 / 更正
    # 说明：撞车已因场隔离而不再触发载入失败，这里通过“补录自身非法”制造
    # 一次真实的载入失败并不可能（演示剧本固定合法）；失败续播的原子回滚
    # 由 tests/test_show_switch.py 用故障注入逐笔断言。此处只核对换场后新场
    # 仍可正常推进与更正（也即原场数据未被误伤、新场完全可用）。
    step("18. 换场后新场照常推进与更正")
    status, _, adv = _request(base, "POST", "/api/clock/advance", {"to_ms": 7000})
    check("新场推进 0 -> 7000", status == 200
          and adv.get("previous_clock_ms") == 0 and adv.get("clock_ms") == 7000, str(adv))
    status, _, c3 = _request(
        base, "POST", "/api/corrections",
        {"correction_no": "POST-SWITCH-1", "cue_no": "3", "new_text": "下面有请王教授上台发言。"})
    check("新场更正的 S3 回单按新场时间轴计算",
          status == 201 and c3.get("displayed_intervals") == []
          and c3.get("replaced_text") == "下面有请李教授上台发言。", str(c3))

    print(f"\n{'='*60}")
    print(f"核对完成：通过 {PASS} 项，失败 {FAIL} 项")
    if FAIL:
        print("存在失败项，请检查上面的 ❌ 输出。")
        return 1
    print("ALL CHECKS PASSED ✅  遮屏跨句 / 恢复后改词 / 回单 / 幂等 / 版本规则全部符合。")
    print(f"Swagger 演示文档：{base}/docs")
    return 0


if __name__ == "__main__":
    sys.exit(main())
