#!/usr/bin/env python3
"""计划停柜后的补办演示：全程只用新进程与本地 JSON 文件。

故事线：
  1. 白班柜两格；甲写了真实段后遇计划停柜，丁始终没来。
  2. 柜重开，乙合法取得甲原来的格号并交付——他的凭条不能消费补办名额。
  3. 入柜端凭真实段 + 原持有记录 + 已公布停柜还原"应补办"，签发窄凭据。
  4. 夜班补办站读不到旧柜明细，只持受托密钥与短记录；甲先到错误柜，
     被告知名单；资格被收回后补发；最终在指定点凭本人票 + 凭据兑现，
     当场恢复提交权、扣一份份额，并交出一页。
  5. 兑现回执合并回旧柜，跨柜状态对齐。

Run:  python3 demo_reissue.py
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
PYTHON = sys.executable

CHECKS = 0


def check(condition: bool, message: str) -> None:
    global CHECKS
    if not condition:
        raise AssertionError(message)
    CHECKS += 1
    print(f"  ✓ {message}")


def heading(title: str) -> None:
    print("\n" + "=" * 78)
    print(title)
    print("=" * 78)


def run_cli(state: Path, command: str, *args: Any, expect: int = 0) -> dict[str, Any]:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT)
    env.pop("ANON_STATION_NOW", None)
    proc = subprocess.run(
        [PYTHON, "-m", "anon_station", command, "--state", str(state), *[str(a) for a in args]],
        cwd=ROOT,
        env=env,
        text=True,
        capture_output=True,
    )
    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise AssertionError(
            f"{command} produced non-JSON output\nstdout={proc.stdout}\nstderr={proc.stderr}"
        ) from exc
    if proc.returncode != expect:
        raise AssertionError(
            f"{command} exit {proc.returncode}, expected {expect}\n"
            f"payload={json.dumps(payload, ensure_ascii=False, indent=2)}\nstderr={proc.stderr}"
        )
    return payload


def main() -> int:
    base = ROOT / "demo-run" / "reissue"
    if base.exists():
        shutil.rmtree(base)
    base.mkdir(parents=True)
    old = base / "old-cabinet"      # 白班入柜端
    desk = base / "night-desk"      # 夜班补办站（指定点）
    west = base / "west-desk"       # 另一个点（错误柜）
    files = base / "files"
    files.mkdir()

    heading("第 1 幕：白班。甲写了真实段，丁始终没来；计划停柜停止全部在办单")
    run_cli(old, "init", "--slots", 2, "--reissue-points", "night-desk")
    day_w = files / "day-witness.json"
    run_cli(old, "roundtrip", "--channel", "day-line", "--out", day_w)

    jia_ticket, ding_ticket, yi_ticket = (
        files / "jia-ticket.json",
        files / "ding-ticket.json",
        files / "yi-ticket.json",
    )
    jia = run_cli(old, "ask", "--witness", day_w, "--segments", 3, "--ticket-out", jia_ticket)
    ding = run_cli(old, "ask", "--witness", day_w, "--segments", 1, "--ticket-out", ding_ticket)
    check(jia["slot"] == 1 and ding["slot"] == 2, "甲占 1 号格、丁占 2 号格")
    run_cli(old, "write", "--ticket-file", jia_ticket, "--witness", day_w, "--index", 0, "--data", "甲-段0;")
    run_cli(old, "write", "--ticket-file", jia_ticket, "--witness", day_w, "--index", 1, "--data", "甲-段1;")

    stopped = run_cli(old, "suspend", "--reason", "秋季计划检修", "--note", "停机维护")
    sus = stopped["suspension_id"]
    by_rid = {item["rid"]: item for item in stopped["stopped"]}
    check(by_rid[jia["rid"]]["basis"] == "delivered_segments_then_stopped", "甲：开柜时间送到 2 段后被停止")
    check(by_rid[ding["rid"]]["basis"] == "never_arrived", "丁：始终没来（占位 0 段被停）")

    heading("第 2 幕：柜重开。乙合法取得甲原来的 1 号格并交付")
    yi = run_cli(old, "ask", "--witness", day_w, "--segments", 1, "--ticket-out", yi_ticket)
    check(yi["slot"] == jia["slot"], "乙拿到的格号与甲旧票上的格号看起来相同")
    run_cli(old, "write", "--ticket-file", yi_ticket, "--witness", day_w, "--index", 0, "--data", "乙-段0")
    run_cli(old, "deliver", "--ticket-file", yi_ticket, "--signoff", "白班签收")

    heading("第 3 幕：入柜端还原是否应补办（真实段 + 原持有 + 已公布停柜）")
    jia_assess = run_cli(old, "assess", "--ticket-file", jia_ticket,
                         "--credential-out", files / "jia-credential.json")
    check(jia_assess["owed"] is True and jia_assess["basis"] == "DELIVERED_SEGMENTS_THEN_STOPPED",
          "甲应补办：凭据只带段数与摘要，不带段内容（窄依据）")
    check(jia_assess["segments_received"] == 2 and jia_assess["points"] == ["night-desk"],
          "凭据记录真实收到的 2 段，并只获准去 night-desk")

    ding_assess = run_cli(old, "assess", "--ticket-file", ding_ticket)
    check(ding_assess["owed"] is False and ding_assess["basis"] == "NEVER_ARRIVED",
          "丁不应补办：始终没来")
    yi_assess = run_cli(old, "assess", "--ticket-file", yi_ticket)
    check(yi_assess["owed"] is False and yi_assess["basis"] == "NOT_STOPPED_BY_PUBLISHED_SUSPENSION",
          "乙不应补办：他是退柜后合法来的另一件，名额只供原来那一次送件")
    refused = run_cli(old, "assess", "--ticket-file", yi_ticket,
                      "--credential-out", files / "yi-credential.json", expect=5)
    check(refused["code"] == "REISSUE_NOT_OWED", "不能拿乙（后来在任者）的凭条消费补办名额")
    again = run_cli(old, "assess", "--ticket-file", jia_ticket,
                    "--credential-out", files / "jia-credential-2.json", expect=5)
    check(again["code"] == "CREDENTIAL_ALREADY_ISSUED", "同一单只签发一份凭据（月底只补一份）")

    heading("第 4 幕：夜班。补办站只持受托密钥与短记录，读不到旧柜明细")
    run_cli(desk, "reissue-init", "--point", "night-desk", "--quota", 1,
            "--issuer-key", old / "gateway.key")
    check(not (desk / "cabinet.json").read_text().__contains__(jia["rid"]),
          "夜班柜里没有旧柜的任何单子明细")

    west_grant = files / "west-grant.json"
    run_cli(old, "grant-support", "--point", "west-desk", "--suspension", sus, "--out", west_grant)
    mismatch = run_cli(desk, "import-grant", "--grant-file", west_grant, expect=4)
    check(mismatch["code"] == "GRANT_POINT_MISMATCH", "归属 west-desk 的支援授权在 night-desk 用不了")

    night_grant = files / "night-grant.json"
    run_cli(old, "grant-support", "--point", "night-desk", "--suspension", sus, "--out", night_grant)
    run_cli(desk, "import-grant", "--grant-file", night_grant)

    heading("第 5 幕：甲先到了错误柜，被告知能找谁")
    run_cli(west, "reissue-init", "--point", "west-desk", "--quota", 1,
            "--issuer-key", old / "gateway.key")
    run_cli(west, "import-grant", "--grant-file", west_grant)
    west_w = files / "west-witness.json"
    run_cli(west, "roundtrip", "--channel", "west-line", "--out", west_w)
    wrong = run_cli(west, "redeem", "--ticket-file", jia_ticket,
                    "--credential-file", files / "jia-credential.json",
                    "--witness", west_w, expect=4)
    check(wrong["code"] == "WRONG_REISSUE_POINT" and wrong["authorized_points"] == ["night-desk"],
          "错误柜直接告知：去 night-desk 兑现")

    heading("第 6 幕：借柜资格被收回；补发后当晚给甲办成（择凭据兑现一路）")
    grant_id = json.loads(night_grant.read_text())["grant_id"]
    revoke = files / "night-revoke.json"
    run_cli(old, "revoke-support", "--point", "night-desk", "--suspension", sus,
            "--grant-id", grant_id, "--out", revoke)
    run_cli(desk, "import-revocation", "--revocation-file", revoke)
    night_w = files / "night-witness.json"
    run_cli(desk, "roundtrip", "--channel", "night-line", "--out", night_w)
    revoked = run_cli(desk, "redeem", "--ticket-file", jia_ticket,
                      "--credential-file", files / "jia-credential.json",
                      "--witness", night_w, expect=4)
    check(revoked["code"] == "GRANT_REVOKED", "被收回的借柜资格不能兑现")

    night_grant2 = files / "night-grant-2.json"
    run_cli(old, "grant-support", "--point", "night-desk", "--suspension", sus, "--out", night_grant2)
    run_cli(desk, "import-grant", "--grant-file", night_grant2)
    receipt = files / "jia-receipt.json"
    redeemed = run_cli(desk, "redeem", "--ticket-file", jia_ticket,
                       "--credential-file", files / "jia-credential.json",
                       "--witness", night_w, "--receipt-out", receipt)
    check(redeemed["status"] == "restored" and redeemed["rid"] == jia["rid"],
          "甲持本人票 + 窄凭据在指定点兑现，当场恢复提交权")
    check(redeemed["quota_remaining"] == 0, "本班承诺份额扣掉一份（1 → 0）")

    run_cli(desk, "write", "--ticket-file", jia_ticket, "--witness", night_w, "--index", 0, "--data", "第1页;")
    run_cli(desk, "write", "--ticket-file", jia_ticket, "--witness", night_w, "--index", 1, "--data", "第2页;")
    run_cli(desk, "write", "--ticket-file", jia_ticket, "--witness", night_w, "--index", 2, "--data", "第3页")
    delivered = run_cli(desk, "deliver", "--ticket-file", jia_ticket, "--signoff", "夜班补办签收")
    check(delivered["artifact"]["assembled"] == "第1页;第2页;第3页", "办成后交出成件（原票直接续用）")
    view = run_cli(desk, "claimant-view", "--ticket-file", jia_ticket)
    check(view["state"] == "delivered" and view["restored_from"]["suspension_id"] == sus,
          "领取人视图：本人可查到自己的补办结果")

    heading("第 7 幕：旧票重送不会把机会送给第三方；跨柜状态合并")
    resent = run_cli(desk, "redeem", "--ticket-file", jia_ticket,
                     "--credential-file", files / "jia-credential.json",
                     "--witness", night_w, expect=5)
    check(resent["code"] == "ALREADY_RESTORED", "同一凭据重送：本点已恢复过，不再给位")
    third = run_cli(desk, "redeem", "--ticket-file", yi_ticket,
                    "--credential-file", files / "jia-credential.json",
                    "--witness", night_w, expect=4)
    check(third["code"] == "CREDENTIAL_TICKET_MISMATCH", "乙拿甲的凭据 + 自己的票：票据不符，花不掉")

    merged = run_cli(old, "record-redemption", "--receipt-file", receipt)
    check(merged["reissued"]["point"] == "night-desk", "兑现回执合并回旧柜：甲的单标记为已在 night-desk 补办")
    final = run_cli(old, "inspect", "--json")
    jia_order = next(o for o in final["orders"] if o["rid"] == jia["rid"])
    yi_order = next(o for o in final["orders"] if o["rid"] == yi["rid"])
    check(jia_order["state"] == "suspended" and jia_order["reissued"]["point"] == "night-desk",
          "旧柜视角：甲原单仍是停柜史实 + 已合并补办去向")
    check(yi_order["state"] == "delivered" and not yi_order.get("reissued"),
          "乙的合法交付不受任何影响")

    print("\n" + "#" * 78)
    print(f"REISSUE DEMO PASSED — {CHECKS} 项行为断言全部通过；状态保留在 {base}")
    print("#" * 78)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
