"""Behavior tests for the planned-suspension reissue (补办) flow.

Every check spawns fresh CLI processes against temp state directories, the
same way the night shift would operate: the reissue station never reads the
old cabinet's files, only the entrusted key and the signed short records.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]


class ReissueTest(unittest.TestCase):
    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory()
        self.root = Path(self._temp.name)
        self.old = self.root / "old-cabinet"
        self.desk = self.root / "night-desk"
        self.env = os.environ.copy()
        self.env["PYTHONPATH"] = str(ROOT)
        self.env.pop("ANON_STATION_NOW", None)
        self._files = 0

    def tearDown(self) -> None:
        self._temp.cleanup()

    # -- helpers -----------------------------------------------------------

    def path(self, name: str) -> Path:
        self._files += 1
        return self.root / f"{self._files:02d}-{name}"

    def cli(self, state: Path, command: str, *args: Any, now: int | None = None):
        env = self.env.copy()
        if now is not None:
            env["ANON_STATION_NOW"] = str(int(now))
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "anon_station",
                command,
                "--state",
                str(state),
                *[str(arg) for arg in args],
            ],
            cwd=ROOT,
            env=env,
            text=True,
            capture_output=True,
        )
        try:
            payload = json.loads(proc.stdout)
        except json.JSONDecodeError:
            payload = {"raw_stdout": proc.stdout, "stderr": proc.stderr}
        return proc.returncode, payload

    def init_old(self, slots: int = 2, points: str = "night-desk") -> None:
        code, payload = self.cli(
            self.old, "init", "--slots", slots, "--reissue-points", points
        )
        self.assertEqual(code, 0, payload)

    def init_desk(self, quota: int = 1, point: str = "night-desk") -> None:
        code, payload = self.cli(
            self.desk,
            "reissue-init",
            "--point",
            point,
            "--quota",
            quota,
            "--issuer-key",
            self.old / "gateway.key",
        )
        self.assertEqual(code, 0, payload)

    def witness(self, state: Path, channel: str) -> Path:
        out = self.path(f"witness-{channel}.json")
        code, payload = self.cli(state, "roundtrip", "--channel", channel, "--out", out)
        self.assertEqual(code, 0, payload)
        return out

    def ask(self, state: Path, witness: Path, segments: int, ticket: Path) -> dict:
        code, payload = self.cli(
            state, "ask", "--witness", witness, "--segments", segments,
            "--ticket-out", ticket,
        )
        self.assertEqual(code, 0, payload)
        return payload

    def write(self, state: Path, ticket: Path, witness: Path, index: int, data: str) -> None:
        code, payload = self.cli(
            state, "write", "--ticket-file", ticket, "--witness", witness,
            "--index", index, "--data", data,
        )
        self.assertEqual(code, 0, payload)

    def suspend(self) -> str:
        code, payload = self.cli(self.old, "suspend", "--reason", "秋季计划检修")
        self.assertEqual(code, 0, payload)
        return payload["suspension_id"]

    def grant(self, point: str, suspension: str, out: Path) -> None:
        code, payload = self.cli(
            self.old, "grant-support", "--point", point,
            "--suspension", suspension, "--out", out,
        )
        self.assertEqual(code, 0, payload)

    def credential_for(self, ticket: Path) -> Path:
        cred = self.path("credential.json")
        code, payload = self.cli(
            self.old, "assess", "--ticket-file", ticket, "--credential-out", cred
        )
        self.assertEqual(code, 0, payload)
        self.assertTrue(payload["owed"], payload)
        return cred

    def make_suspended_order(self, segments: list[str], points: str = "night-desk"):
        """One order that wrote `segments` while open, then got suspended."""
        self.init_old(points=points)
        witness = self.witness(self.old, "day-line")
        ticket = self.path("ticket.json")
        self.ask(self.old, witness, max(len(segments), 1), ticket)
        for index, data in enumerate(segments):
            self.write(self.old, ticket, witness, index, data)
        suspension = self.suspend()
        return ticket, witness, suspension

    # -- the core story ------------------------------------------------------

    def test_eligible_person_redeems_with_own_ticket_and_delivers_a_page(self) -> None:
        ticket, _, suspension = self.make_suspended_order(["A0;", "A1;", "A2"])
        cred = self.credential_for(ticket)

        self.init_desk(quota=1)
        grant_file = self.path("grant.json")
        self.grant("night-desk", suspension, grant_file)
        code, imported = self.cli(self.desk, "import-grant", "--grant-file", grant_file)
        self.assertEqual(code, 0, imported)

        desk_witness = self.witness(self.desk, "night-line")
        receipt = self.path("receipt.json")
        code, redeemed = self.cli(
            self.desk, "redeem", "--ticket-file", ticket,
            "--credential-file", cred, "--witness", desk_witness,
            "--receipt-out", receipt,
        )
        self.assertEqual(code, 0, redeemed)
        self.assertEqual(redeemed["status"], "restored")
        self.assertEqual(redeemed["segments_total"], 3)
        self.assertEqual(redeemed["quota_remaining"], 0)

        # 办成后应能交页：原票直接恢复提交权。
        self.write(self.desk, ticket, desk_witness, 0, "P1;")
        self.write(self.desk, ticket, desk_witness, 1, "P2;")
        self.write(self.desk, ticket, desk_witness, 2, "P3")
        code, delivered = self.cli(
            self.desk, "deliver", "--ticket-file", ticket, "--signoff", "夜班补办"
        )
        self.assertEqual(code, 0, delivered)
        self.assertEqual(delivered["artifact"]["assembled"], "P1;P2;P3")

        code, view = self.cli(self.desk, "claimant-view", "--ticket-file", ticket)
        self.assertEqual(code, 0, view)
        self.assertEqual(view["state"], "delivered")
        self.assertEqual(view["restored_from"]["suspension_id"], suspension)

    def test_credential_reflects_the_segments_actually_delivered(self) -> None:
        # 改变老柜这次确实际交过的段：凭据必须跟着真实段变化。
        ticket_one, _, _ = self.make_suspended_order(["only-one"])
        cred_path = self.path("cred.json")
        code, report = self.cli(
            self.old, "assess", "--ticket-file", ticket_one, "--credential-out", cred_path
        )
        self.assertEqual(code, 0, report)
        self.assertEqual(report["segments_received"], 1)
        self.assertEqual(report["received_indexes"], [0])
        first_digest = report["received_sha256"]
        self.assertIsNotNone(first_digest)

        other = self.root / "second"
        self.old = other  # a second, independent cabinet with different facts
        ticket_two, _, _ = self.make_suspended_order(["part-0;", "part-1"])
        code, report2 = self.cli(
            self.old, "assess", "--ticket-file", ticket_two,
            "--credential-out", self.path("cred2.json"),
        )
        self.assertEqual(code, 0, report2)
        self.assertEqual(report2["segments_received"], 2)
        self.assertEqual(report2["received_indexes"], [0, 1])
        self.assertNotEqual(report2["received_sha256"], first_digest)

    def test_assess_distinguishes_never_arrived_from_stopped_with_segments(self) -> None:
        self.init_old()
        witness = self.witness(self.old, "day-line")
        writer, no_show = self.path("writer.json"), self.path("noshow.json")
        self.ask(self.old, witness, 2, writer)
        self.ask(self.old, witness, 1, no_show)
        self.write(self.old, writer, witness, 0, "real-segment;")
        self.suspend()

        code, owed = self.cli(self.old, "assess", "--ticket-file", writer)
        self.assertEqual(code, 0, owed)
        self.assertTrue(owed["owed"])
        self.assertEqual(owed["basis"], "DELIVERED_SEGMENTS_THEN_STOPPED")

        code, never = self.cli(self.old, "assess", "--ticket-file", no_show)
        self.assertEqual(code, 0, never)
        self.assertFalse(never["owed"])
        self.assertEqual(never["basis"], "NEVER_ARRIVED")

        code, refused = self.cli(
            self.old, "assess", "--ticket-file", no_show,
            "--credential-out", self.path("nope.json"),
        )
        self.assertEqual(code, 5)
        self.assertEqual(refused["code"], "REISSUE_NOT_OWED")

    def test_later_legitimate_occupant_of_same_slot_gets_nothing(self) -> None:
        # 甲和乙持看起来相同的格号；乙是退柜后来的另一件，不能拿他的凭条消费。
        self.init_old(slots=1)
        witness = self.witness(self.old, "day-line")
        jia, yi = self.path("jia.json"), self.path("yi.json")
        first = self.ask(self.old, witness, 2, jia)
        self.write(self.old, jia, witness, 0, "J0;")
        self.suspend()

        second = self.ask(self.old, witness, 1, yi)
        self.assertEqual(first["slot"], second["slot"])  # 同一个格号
        self.write(self.old, yi, witness, 0, "Y0")
        code, delivered = self.cli(self.old, "deliver", "--ticket-file", yi, "--signoff", "白班")
        self.assertEqual(code, 0, delivered)

        code, assess_yi = self.cli(self.old, "assess", "--ticket-file", yi)
        self.assertEqual(code, 0, assess_yi)
        self.assertFalse(assess_yi["owed"])
        self.assertEqual(assess_yi["basis"], "NOT_STOPPED_BY_PUBLISHED_SUSPENSION")

        code, refused = self.cli(
            self.old, "assess", "--ticket-file", yi,
            "--credential-out", self.path("yi-cred.json"),
        )
        self.assertEqual(code, 5)
        self.assertEqual(refused["code"], "REISSUE_NOT_OWED")

        # 乙的票也花不掉甲的凭据。
        jia_cred = self.credential_for(jia)
        self.init_desk()
        suspension = self.current_suspension()
        grant_file = self.path("grant.json")
        self.grant("night-desk", suspension, grant_file)
        self.cli(self.desk, "import-grant", "--grant-file", grant_file)
        desk_witness = self.witness(self.desk, "night-line")
        code, mismatch = self.cli(
            self.desk, "redeem", "--ticket-file", yi,
            "--credential-file", jia_cred, "--witness", desk_witness,
        )
        self.assertEqual(code, 4)
        self.assertEqual(mismatch["code"], "CREDENTIAL_TICKET_MISMATCH")

    def current_suspension(self) -> str:
        code, payload = self.cli(self.old, "inspect", "--json")
        self.assertEqual(code, 0, payload)
        return payload["suspensions"][-1]["suspension_id"]

    def test_other_points_grant_cannot_be_used_here(self) -> None:
        # 固定老事实，改用另一归属点的支援授权办理：导入即被拒，兑现无授权。
        ticket, _, suspension = self.make_suspended_order(["X0"])
        cred = self.credential_for(ticket)
        self.init_desk(point="night-desk")

        west_grant = self.path("west-grant.json")
        self.grant("west-desk", suspension, west_grant)
        code, mismatch = self.cli(self.desk, "import-grant", "--grant-file", west_grant)
        self.assertEqual(code, 4)
        self.assertEqual(mismatch["code"], "GRANT_POINT_MISMATCH")
        self.assertEqual(mismatch["grant_point"], "west-desk")
        self.assertEqual(mismatch["this_point"], "night-desk")

        desk_witness = self.witness(self.desk, "night-line")
        code, no_grant = self.cli(
            self.desk, "redeem", "--ticket-file", ticket,
            "--credential-file", cred, "--witness", desk_witness,
        )
        self.assertEqual(code, 4)
        self.assertEqual(no_grant["code"], "NO_SUPPORT_GRANT")

    def test_wrong_point_error_names_the_authorized_points(self) -> None:
        ticket, _, suspension = self.make_suspended_order(["X0"])
        cred = self.credential_for(ticket)

        west = self.root / "west-desk"
        code, _ = self.cli(
            west, "reissue-init", "--point", "west-desk", "--quota", 1,
            "--issuer-key", self.old / "gateway.key",
        )
        self.assertEqual(code, 0)
        west_grant = self.path("west-grant.json")
        self.grant("west-desk", suspension, west_grant)
        self.cli(west, "import-grant", "--grant-file", west_grant)
        west_witness = self.witness(west, "west-line")

        code, wrong = self.cli(
            west, "redeem", "--ticket-file", ticket,
            "--credential-file", cred, "--witness", west_witness,
        )
        self.assertEqual(code, 4)
        self.assertEqual(wrong["code"], "WRONG_REISSUE_POINT")
        self.assertEqual(wrong["this_point"], "west-desk")
        self.assertEqual(wrong["authorized_points"], ["night-desk"])
        self.assertIn("night-desk", wrong["ask"])

    def test_revoked_grant_fails_then_replacement_grant_works(self) -> None:
        ticket, _, suspension = self.make_suspended_order(["X0"])
        cred = self.credential_for(ticket)
        self.init_desk()

        grant_file = self.path("grant.json")
        self.grant("night-desk", suspension, grant_file)
        grant_id = json.loads(grant_file.read_text())["grant_id"]
        self.cli(self.desk, "import-grant", "--grant-file", grant_file)

        revoke_file = self.path("revoke.json")
        code, _ = self.cli(
            self.old, "revoke-support", "--point", "night-desk",
            "--suspension", suspension, "--grant-id", grant_id,
            "--out", revoke_file,
        )
        self.assertEqual(code, 0)
        self.cli(self.desk, "import-revocation", "--revocation-file", revoke_file)

        desk_witness = self.witness(self.desk, "night-line")
        code, revoked = self.cli(
            self.desk, "redeem", "--ticket-file", ticket,
            "--credential-file", cred, "--witness", desk_witness,
        )
        self.assertEqual(code, 4)
        self.assertEqual(revoked["code"], "GRANT_REVOKED")
        self.assertEqual(revoked["grant_id"], grant_id)

        # 旧柜补发新授权后，同一凭据可以兑现。
        replacement = self.path("grant2.json")
        self.grant("night-desk", suspension, replacement)
        self.cli(self.desk, "import-grant", "--grant-file", replacement)
        code, redeemed = self.cli(
            self.desk, "redeem", "--ticket-file", ticket,
            "--credential-file", cred, "--witness", desk_witness,
        )
        self.assertEqual(code, 0, redeemed)
        self.assertEqual(redeemed["status"], "restored")

    def test_single_issuance_single_use_and_quota(self) -> None:
        # 月底只补一份：凭据只签发一次、只兑现一次、本班份额只有一份。
        ticket, _, suspension = self.make_suspended_order(["X0"])
        cred = self.credential_for(ticket)

        code, again = self.cli(
            self.old, "assess", "--ticket-file", ticket,
            "--credential-out", self.path("second-cred.json"),
        )
        self.assertEqual(code, 5)
        self.assertEqual(again["code"], "CREDENTIAL_ALREADY_ISSUED")

        # 另一个同样遭遇停柜的人，与本班唯一的份额竞争。
        witness = self.witness(self.old, "day-line-2")
        other_ticket = self.path("other.json")
        self.ask(self.old, witness, 1, other_ticket)
        self.write(self.old, other_ticket, witness, 0, "O0")
        suspension2 = self.suspend()
        other_cred = self.credential_for(other_ticket)

        self.init_desk(quota=1)
        for sus in (suspension, suspension2):
            grant_file = self.path(f"grant-{sus}.json")
            self.grant("night-desk", sus, grant_file)
            self.cli(self.desk, "import-grant", "--grant-file", grant_file)
        desk_witness = self.witness(self.desk, "night-line")

        code, first = self.cli(
            self.desk, "redeem", "--ticket-file", ticket,
            "--credential-file", cred, "--witness", desk_witness,
        )
        self.assertEqual(code, 0, first)
        self.assertEqual(first["quota_remaining"], 0)

        code, exhausted = self.cli(
            self.desk, "redeem", "--ticket-file", other_ticket,
            "--credential-file", other_cred, "--witness", desk_witness,
        )
        self.assertEqual(code, 5)
        self.assertEqual(exhausted["code"], "REISSUE_QUOTA_EXHAUSTED")

        code, resent = self.cli(
            self.desk, "redeem", "--ticket-file", ticket,
            "--credential-file", cred, "--witness", desk_witness,
        )
        self.assertEqual(code, 5)
        self.assertEqual(resent["code"], "ALREADY_RESTORED")

    def test_redemption_receipt_merges_cross_cabinet_status(self) -> None:
        ticket, _, suspension = self.make_suspended_order(["X0;", "X1"])
        cred = self.credential_for(ticket)
        self.init_desk()
        grant_file = self.path("grant.json")
        self.grant("night-desk", suspension, grant_file)
        self.cli(self.desk, "import-grant", "--grant-file", grant_file)
        desk_witness = self.witness(self.desk, "night-line")
        receipt = self.path("receipt.json")
        code, redeemed = self.cli(
            self.desk, "redeem", "--ticket-file", ticket,
            "--credential-file", cred, "--witness", desk_witness,
            "--receipt-out", receipt,
        )
        self.assertEqual(code, 0, redeemed)

        code, before = self.cli(self.old, "inspect", "--json")
        order = next(o for o in before["orders"] if o["state"] == "suspended")
        self.assertIsNone(order.get("reissued"))

        code, merged = self.cli(self.old, "record-redemption", "--receipt-file", receipt)
        self.assertEqual(code, 0, merged)
        self.assertFalse(merged["already_merged"])
        self.assertEqual(merged["reissued"]["point"], "night-desk")
        self.assertEqual(merged["reissued"]["suspension_id"], suspension)

        code, after = self.cli(self.old, "inspect", "--json")
        order = next(o for o in after["orders"] if o["rid"] == merged["rid"])
        self.assertEqual(order["reissued"]["point"], "night-desk")

        # 重复合并是幂等的。
        code, again = self.cli(self.old, "record-redemption", "--receipt-file", receipt)
        self.assertEqual(code, 0, again)
        self.assertTrue(again["already_merged"])

    def test_station_commands_reject_the_wrong_state_role(self) -> None:
        ticket, _, suspension = self.make_suspended_order(["X0"])
        cred = self.credential_for(ticket)
        self.init_desk()

        code, wrong = self.cli(self.desk, "suspend", "--reason", "x")
        self.assertEqual(code, 8)
        self.assertEqual(wrong["code"], "WRONG_STATE_ROLE")

        desk_witness = self.witness(self.desk, "night-line")
        code, wrong = self.cli(
            self.old, "redeem", "--ticket-file", ticket,
            "--credential-file", cred, "--witness", desk_witness,
        )
        self.assertEqual(code, 8)
        self.assertEqual(wrong["code"], "WRONG_STATE_ROLE")

    def test_claimant_view_is_private_to_the_ticket_holder(self) -> None:
        ticket, _, suspension = self.make_suspended_order(["X0"])
        cred = self.credential_for(ticket)
        self.init_desk()
        grant_file = self.path("grant.json")
        self.grant("night-desk", suspension, grant_file)
        self.cli(self.desk, "import-grant", "--grant-file", grant_file)
        desk_witness = self.witness(self.desk, "night-line")
        self.cli(
            self.desk, "redeem", "--ticket-file", ticket,
            "--credential-file", cred, "--witness", desk_witness,
        )

        code, view = self.cli(self.desk, "claimant-view", "--ticket-file", ticket)
        self.assertEqual(code, 0, view)
        self.assertEqual(view["point"], "night-desk")
        self.assertEqual(view["missing_indexes"], [0])

        stranger = self.path("stranger.json")
        self.ask(self.old, self.witness(self.old, "s"), 1, stranger)
        code, missing = self.cli(self.desk, "claimant-view", "--ticket-file", stranger)
        self.assertEqual(code, 6)
        self.assertEqual(missing["code"], "NOT_FOUND")


if __name__ == "__main__":
    unittest.main()
