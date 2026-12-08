"""Planned-maintenance suspension and the cross-point reissue (补办) flow.

Intake side (the cabinet that stopped):
  * ``suspend_cabinet``   — publish a maintenance stop; active orders are
    halted and their cells released (the cabinet may then serve new orders).
  * ``assess_reissue``    — reconstruct, from the real received segments, the
    original hold record and the published suspension, whether a reissue is
    owed; distinguish "never arrived" from "delivered while open, then
    stopped".  When owed, issue one narrow signed recovery credential.
  * ``grant_support`` / ``revoke_support`` — per-point support authorizations
    (the borrowed-cabinet qualification) and their signed revocation.
  * ``record_redemption`` — merge a signed redemption receipt back into the
    old cabinet so its status reflects what happened at the reissue point.

Reissue station (a separate state directory; the night shift cannot read the
old cabinet's order details, only the entrusted key and the short records):
  * ``init_reissue_station`` / ``import_grant`` / ``import_revocation``
  * ``redeem``            — check once, restore the submission right into a
    real slot, and deduct one share of this shift's promised quota.
  * ``claimant_view``     — the claimant's own narrow view.
"""

from __future__ import annotations

import json
import os
import secrets
from pathlib import Path
from typing import Any, Dict, List

from .channels import load_verified_witness
from .clockutil import iso, now
from .errors import (
    ConflictError,
    FullError,
    NotFoundError,
    StateError,
    UnauthorizedError,
    ValidationError,
)
from .security import sha256_hex, sign_token, verify_token, write_private_json
from .service import (
    ACTIVE_ORDER_STATES,
    _append_event,
    _claim_free_slot,
    _missing_segments,
    _release_slot,
    _require_order,
    _slot_view,
    reap_expired,
)
from .store import Store, write_json_atomic

RECOVERY_TOKEN_TYPE = "recovery"
GRANT_TOKEN_TYPE = "support_grant"
REVOCATION_TOKEN_TYPE = "support_revocation"
REDEMPTION_TOKEN_TYPE = "redemption"


# ---------------------------------------------------------------------------
# Role guards
# ---------------------------------------------------------------------------

def _require_intake(config: Dict[str, Any]) -> None:
    if config.get("role", "intake") == "reissue":
        raise StateError(
            "this state directory is a reissue station; the command belongs to the intake cabinet",
            code_override="WRONG_STATE_ROLE",
        )


def _require_station(config: Dict[str, Any]) -> None:
    if config.get("role", "intake") != "reissue":
        raise StateError(
            "this state directory is an intake cabinet; the command belongs to a reissue station",
            code_override="WRONG_STATE_ROLE",
        )


def _load_token_file(path: str | Path, field: str) -> str:
    file_path = Path(path)
    try:
        payload = json.loads(file_path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ValidationError(f"credential file not found: {path}") from exc
    except json.JSONDecodeError as exc:
        raise ValidationError(f"credential file is not JSON: {exc}") from exc
    token = payload.get(field)
    if not token:
        raise ValidationError(f"credential file has no {field!r} field", path=str(path))
    return token


# ---------------------------------------------------------------------------
# Intake side: planned maintenance suspension
# ---------------------------------------------------------------------------

def suspend_cabinet(store: Store, reason: str, note: str | None = None) -> Dict[str, Any]:
    """Publish a planned maintenance stop and halt every active order.

    Orders stopped here are marked ``suspended`` (not ``expired`` /
    ``abandoned``): the stop is attributable to the published suspension, and
    their cells are released so the cabinet can serve later orders normally.
    """

    if not reason or not reason.strip():
        raise ValidationError("a suspension reason is required via --reason")
    config = store.config()
    _require_intake(config)
    ts = now()
    suspension_id = "SUS-" + secrets.token_hex(4).upper()
    stopped: List[Dict[str, Any]] = []

    def mutate(cabinet: Dict[str, Any]) -> None:
        cabinet.setdefault("suspensions", []).append(
            {
                "suspension_id": suspension_id,
                "reason": reason.strip(),
                "note": (note or "").strip() or None,
                "published": True,
                "published_at": ts,
                "published_iso": iso(ts),
            }
        )
        for order in cabinet["orders"].values():
            if order["state"] not in ACTIVE_ORDER_STATES:
                continue
            received = len(order.get("segments", {}))
            previous = order["state"]
            order["state"] = "suspended"
            order["suspended_at"] = ts
            order["suspended_iso"] = iso(ts)
            order["suspension_id"] = suspension_id
            order["segments_received_at_stop"] = received
            _append_event(
                order,
                "suspended",
                f"planned maintenance stop {suspension_id}: {reason.strip()}",
                ts,
            )
            _release_slot(cabinet, order, ts)
            stopped.append(
                {
                    "rid": order["rid"],
                    "from_state": previous,
                    "slot": order.get("slot"),
                    "segments_received": received,
                    "basis": (
                        "delivered_segments_then_stopped" if received else "never_arrived"
                    ),
                }
            )

    store.update(mutate)
    return {
        "ok": True,
        "status": "suspended",
        "suspension_id": suspension_id,
        "reason": reason.strip(),
        "published": True,
        "stopped": stopped,
        "stopped_count": len(stopped),
        "now": ts,
        "now_iso": iso(ts),
    }


# ---------------------------------------------------------------------------
# Intake side: assess whether a reissue is owed, issue the narrow credential
# ---------------------------------------------------------------------------

def _received_digest(order: Dict[str, Any], indexes: List[int]) -> str | None:
    if not indexes:
        return None
    segments = order.get("segments", {})
    return sha256_hex("".join(segments[str(index)]["data"] for index in indexes))


def assess_reissue(
    store: Store,
    ticket: str,
    credential_out: str | Path | None = None,
) -> Dict[str, Any]:
    """Reconstruct reissue eligibility for the holder of the original ticket.

    The determination rests on three facts only: the real segments received,
    the original hold record, and the published maintenance suspension.  The
    issued credential is deliberately narrow: it carries counts and a digest,
    never the segment contents, so a night shift that cannot read the old
    cabinet can still verify it.
    """

    config = store.config()
    _require_intake(config)
    key = store.key()
    payload = verify_token(ticket, key, expected_type="ticket")
    rid = payload["rid"]
    cabinet = store.read_cabinet()
    order = _require_order(cabinet, rid)
    if order.get("ticket_hash") != sha256_hex(ticket):
        raise UnauthorizedError("ticket does not match this order", rid=rid)

    received_indexes = sorted(int(index) for index in order.get("segments", {}))
    received = len(received_indexes)
    digest = _received_digest(order, received_indexes)
    suspension_id = order.get("suspension_id")
    suspensions = {
        item["suspension_id"]: item for item in cabinet.get("suspensions", [])
    }
    published = bool(
        suspension_id
        and suspension_id in suspensions
        and suspensions[suspension_id].get("published")
    )

    if order["state"] == "suspended" and published and received > 0:
        owed, basis = True, "DELIVERED_SEGMENTS_THEN_STOPPED"
    elif order["state"] == "suspended" and published:
        owed, basis = False, "NEVER_ARRIVED"
    else:
        owed, basis = False, "NOT_STOPPED_BY_PUBLISHED_SUSPENSION"

    report: Dict[str, Any] = {
        "ok": True,
        "rid": rid,
        "owed": owed,
        "basis": basis,
        "order_state": order["state"],
        "original_slot": order.get("slot"),
        "created_at": order.get("created_at"),
        "segments_total": int(order["segments_total"]),
        "segments_received": received,
        "received_indexes": received_indexes,
        "received_sha256": digest,
        "suspension_id": suspension_id,
        "suspension_published": published,
        "suspended_at": order.get("suspended_at"),
        "credential_jti": order.get("reissue_credential_jti"),
        "reissued": order.get("reissued"),
    }
    if not credential_out:
        return report

    if not owed:
        raise ConflictError(
            "no reissue is owed for this order; refusing to issue a recovery credential",
            code_override="REISSUE_NOT_OWED",
            **{k: report[k] for k in ("rid", "basis", "order_state", "segments_received")},
        )
    if order.get("reissued"):
        raise ConflictError(
            "this order was already reissued; no second credential",
            code_override="ALREADY_REISSUED",
            rid=rid,
        )
    points = list(config.get("reissue_points") or [])
    if not points:
        raise ValidationError(
            "this cabinet names no authorized reissue points; re-init with --reissue-points"
        )

    ts = now()
    jti = "RCV-" + secrets.token_hex(6).upper()
    credential = sign_token(
        {
            "typ": RECOVERY_TOKEN_TYPE,
            "rid": rid,
            "ticket_hash": sha256_hex(ticket),
            "segments_total": int(order["segments_total"]),
            "received_segments": received,
            "received_sha256": digest,
            "suspension_id": suspension_id,
            "points": points,
            "iat": ts,
            "exp": ts + int(config.get("recovery_ttl_seconds", 604800)),
            "jti": jti,
        },
        key,
    )

    def mutate(cabinet: Dict[str, Any]) -> None:
        current = _require_order(cabinet, rid)
        if current.get("reissued"):
            raise ConflictError(
                "this order was already reissued; no second credential",
                code_override="ALREADY_REISSUED",
                rid=rid,
            )
        if current.get("reissue_credential_jti"):
            raise ConflictError(
                "a recovery credential was already issued for this order",
                code_override="CREDENTIAL_ALREADY_ISSUED",
                rid=rid,
                jti=current["reissue_credential_jti"],
            )
        current["reissue_credential_jti"] = jti
        current["reissue_credential_issued_at"] = ts
        current["reissue_credential_issued_iso"] = iso(ts)
        _append_event(
            current,
            current["state"],
            f"recovery credential {jti} issued for points {points}",
            ts,
        )

    store.update(mutate)
    path = write_private_json(
        credential_out,
        {
            "schema": "anon-station-recovery/1",
            "credential": credential,
            "rid": rid,
            "suspension_id": suspension_id,
            "points": points,
            "note": "narrow recovery basis; redeem together with the original private "
            "ticket at one of the authorized points",
        },
    )
    return {
        **report,
        "credential": credential,
        "credential_path": str(path),
        "jti": jti,
        "points": points,
        "expires_at": ts + int(config.get("recovery_ttl_seconds", 604800)),
    }


# ---------------------------------------------------------------------------
# Intake side: support-point authorization (the borrowed-cabinet qualification)
# ---------------------------------------------------------------------------

def grant_support(
    store: Store,
    point: str,
    suspension_id: str,
    out: str | Path | None = None,
) -> Dict[str, Any]:
    config = store.config()
    _require_intake(config)
    if not point or not point.strip():
        raise ValidationError("a point id is required via --point")
    key = store.key()
    cabinet = store.read_cabinet()
    known = {item["suspension_id"] for item in cabinet.get("suspensions", [])}
    if suspension_id not in known:
        raise NotFoundError(
            "no such published suspension", suspension_id=suspension_id
        )
    ts = now()
    grant_id = "GR-" + secrets.token_hex(4).upper()
    grant = sign_token(
        {
            "typ": GRANT_TOKEN_TYPE,
            "point": point.strip(),
            "suspension_id": suspension_id,
            "grant_id": grant_id,
            "iat": ts,
        },
        key,
    )
    result: Dict[str, Any] = {
        "ok": True,
        "point": point.strip(),
        "suspension_id": suspension_id,
        "grant_id": grant_id,
        "grant": grant,
    }
    if out:
        path = write_private_json(
            out,
            {
                "schema": "anon-station-support-grant/1",
                "grant": grant,
                "point": point.strip(),
                "suspension_id": suspension_id,
                "grant_id": grant_id,
            },
        )
        result["grant_path"] = str(path)
    return result


def revoke_support(
    store: Store,
    point: str,
    suspension_id: str,
    grant_id: str | None = None,
    out: str | Path | None = None,
) -> Dict[str, Any]:
    config = store.config()
    _require_intake(config)
    key = store.key()
    ts = now()
    revocation = sign_token(
        {
            "typ": REVOCATION_TOKEN_TYPE,
            "point": point.strip(),
            "suspension_id": suspension_id,
            "grant_id": grant_id or None,
            "iat": ts,
        },
        key,
    )
    result: Dict[str, Any] = {
        "ok": True,
        "point": point.strip(),
        "suspension_id": suspension_id,
        "grant_id": grant_id or None,
        "revocation": revocation,
    }
    if out:
        path = write_private_json(
            out,
            {
                "schema": "anon-station-support-revocation/1",
                "revocation": revocation,
                "point": point.strip(),
                "suspension_id": suspension_id,
                "grant_id": grant_id or None,
            },
        )
        result["revocation_path"] = str(path)
    return result


def record_redemption(store: Store, receipt_file: str | Path) -> Dict[str, Any]:
    """Merge a reissue point's signed redemption receipt into this cabinet."""

    config = store.config()
    _require_intake(config)
    key = store.key()
    token = _load_token_file(receipt_file, "receipt")
    payload = verify_token(token, key, expected_type=REDEMPTION_TOKEN_TYPE)
    rid = payload["rid"]
    merged: Dict[str, Any] = {}

    def mutate(cabinet: Dict[str, Any]) -> None:
        order = _require_order(cabinet, rid)
        issued_jti = order.get("reissue_credential_jti")
        if issued_jti and issued_jti != payload.get("jti"):
            raise ConflictError(
                "redemption receipt does not match the issued credential",
                code_override="REDEMPTION_MISMATCH",
                rid=rid,
                expected_jti=issued_jti,
                receipt_jti=payload.get("jti"),
            )
        if order.get("reissued"):
            merged["already_merged"] = True
            merged["reissued"] = order["reissued"]
            return
        order["reissued"] = {
            "point": payload["point"],
            "at": int(payload["iat"]),
            "time": iso(int(payload["iat"])),
            "jti": payload.get("jti"),
            "suspension_id": payload.get("suspension_id"),
        }
        _append_event(
            order,
            order["state"],
            f"reissued at point {payload['point']} (cross-cabinet status merge)",
            now(),
        )
        merged["already_merged"] = False
        merged["reissued"] = order["reissued"]

    store.update(mutate)
    return {"ok": True, "rid": rid, **merged}


# ---------------------------------------------------------------------------
# Reissue station: setup and authorization imports
# ---------------------------------------------------------------------------

def init_reissue_station(
    root: str | Path,
    point: str,
    quota: int,
    issuer_key_path: str | Path,
    slots: int = 1,
    reservation_ttl_seconds: int = 3600,
    partial_ttl_seconds: int = 86400,
    witness_ttl_seconds: int = 600,
    force: bool = False,
) -> Dict[str, Any]:
    """Create a reissue-station state directory entrusted with the issuer key.

    The station receives the issuer's HMAC key (so it can verify the signed
    short records and honor the original ticket) but none of the old cabinet's
    order details.
    """

    if not point or not point.strip():
        raise ValidationError("a point id is required via --point")
    if int(quota) < 0:
        raise ValidationError("quota must be >= 0", quota=quota)
    if int(slots) < 1:
        raise ValidationError("a reissue station must have at least one slot", slots=slots)
    issuer_key_file = Path(issuer_key_path)
    try:
        issuer_key = issuer_key_file.read_bytes().strip()
    except FileNotFoundError as exc:
        raise ValidationError(f"issuer key not found: {issuer_key_path}") from exc
    if not issuer_key:
        raise ValidationError(f"issuer key is empty: {issuer_key_path}")

    store = Store(root)
    store.root.mkdir(parents=True, exist_ok=True)
    if store.config_path.exists() or store.cabinet_path.exists():
        if not force:
            raise StateError(
                "state directory is already initialized; use --force to reset",
                root=str(store.root),
            )
        store.cabinet_path.unlink(missing_ok=True)
        store.config_path.unlink(missing_ok=True)
        store.key_path.unlink(missing_ok=True)

    # Entrusted key: installed once, 0600, never the old cabinet's order data.
    fd = os.open(store.key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(issuer_key)
    os.chmod(store.key_path, 0o600)

    config = {
        "version": 1,
        "role": "reissue",
        "policy": "reservation",
        "point": point.strip(),
        "reissue_quota": int(quota),
        "slots": int(slots),
        "reservation_ttl_seconds": int(reservation_ttl_seconds),
        "partial_ttl_seconds": int(partial_ttl_seconds),
        "witness_ttl_seconds": int(witness_ttl_seconds),
    }
    write_json_atomic(store.config_path, config)
    cabinet = {
        "version": 1,
        "slots": [
            {"index": index, "order_id": None, "state": "empty", "last_order_id": None}
            for index in range(1, int(slots) + 1)
        ],
        "orders": {},
        "grants": [],
        "revocations": [],
        "spent_credentials": [],
        "redemptions": [],
        "quota_used": 0,
    }
    write_json_atomic(store.cabinet_path, cabinet)
    store.deliveries_dir.mkdir(parents=True, exist_ok=True)
    return {
        "ok": True,
        "command": "reissue-init",
        "state": str(store.root),
        "role": "reissue",
        "point": point.strip(),
        "reissue_quota": int(quota),
        "slots": int(slots),
    }


def import_grant(store: Store, grant_file: str | Path) -> Dict[str, Any]:
    config = store.config()
    _require_station(config)
    key = store.key()
    token = _load_token_file(grant_file, "grant")
    payload = verify_token(token, key, expected_type=GRANT_TOKEN_TYPE)
    point = config["point"]
    if payload.get("point") != point:
        raise UnauthorizedError(
            "this support grant belongs to a different point",
            code_override="GRANT_POINT_MISMATCH",
            grant_point=payload.get("point"),
            this_point=point,
        )
    outcome: Dict[str, Any] = {}

    def mutate(cabinet: Dict[str, Any]) -> None:
        grants = cabinet.setdefault("grants", [])
        if any(item["grant_id"] == payload["grant_id"] for item in grants):
            outcome["already_imported"] = True
            return
        grants.append(
            {
                "grant_id": payload["grant_id"],
                "point": payload["point"],
                "suspension_id": payload["suspension_id"],
                "imported_at": now(),
            }
        )
        outcome["already_imported"] = False

    store.update(mutate)
    return {
        "ok": True,
        "point": point,
        "grant_id": payload["grant_id"],
        "suspension_id": payload["suspension_id"],
        **outcome,
    }


def import_revocation(store: Store, revocation_file: str | Path) -> Dict[str, Any]:
    config = store.config()
    _require_station(config)
    key = store.key()
    token = _load_token_file(revocation_file, "revocation")
    payload = verify_token(token, key, expected_type=REVOCATION_TOKEN_TYPE)

    def mutate(cabinet: Dict[str, Any]) -> None:
        cabinet.setdefault("revocations", []).append(
            {
                "point": payload.get("point"),
                "suspension_id": payload.get("suspension_id"),
                "grant_id": payload.get("grant_id"),
                "imported_at": now(),
            }
        )

    store.update(mutate)
    return {
        "ok": True,
        "point": payload.get("point"),
        "suspension_id": payload.get("suspension_id"),
        "grant_id": payload.get("grant_id"),
    }


def _matching_grants(
    cabinet: Dict[str, Any], point: str, suspension_id: str
) -> List[Dict[str, Any]]:
    return [
        grant
        for grant in cabinet.get("grants", [])
        if grant["point"] == point and grant["suspension_id"] == suspension_id
    ]


def _grant_revoked(
    cabinet: Dict[str, Any], point: str, suspension_id: str, grant_id: str
) -> bool:
    for revocation in cabinet.get("revocations", []):
        if revocation.get("point") != point:
            continue
        if revocation.get("suspension_id") != suspension_id:
            continue
        if revocation.get("grant_id") in (None, grant_id):
            return True
    return False


# ---------------------------------------------------------------------------
# Reissue station: redeem the narrow credential, restore the submission right
# ---------------------------------------------------------------------------

def redeem(
    store: Store,
    ticket: str,
    credential_file: str | Path,
    witness_path: str | Path,
    receipt_out: str | Path | None = None,
) -> Dict[str, Any]:
    """Check once, restore the submission right, and deduct one quota share.

    The original private ticket plus the narrow signed credential must agree;
    neither alone is enough, so a re-sent old ticket cannot hand the chance to
    a third party.
    """

    config = store.config()
    _require_station(config)
    key = store.key()
    point = config["point"]

    token = _load_token_file(credential_file, "credential")
    cred = verify_token(token, key, expected_type=RECOVERY_TOKEN_TYPE)

    authorized_points = list(cred.get("points") or [])
    if point not in authorized_points:
        raise UnauthorizedError(
            "this recovery credential is not redeemable at this point",
            code_override="WRONG_REISSUE_POINT",
            this_point=point,
            authorized_points=authorized_points,
            ask="present the ticket and credential at: " + ", ".join(authorized_points),
        )

    ticket_payload = verify_token(ticket, key, expected_type="ticket")
    if ticket_payload["rid"] != cred["rid"]:
        raise UnauthorizedError(
            "the ticket and the credential name different orders",
            code_override="CREDENTIAL_TICKET_MISMATCH",
        )
    if sha256_hex(ticket) != cred.get("ticket_hash"):
        raise UnauthorizedError(
            "the presented ticket is not the one this credential was issued to",
            code_override="CREDENTIAL_TICKET_MISMATCH",
        )

    witness = load_verified_witness(store, witness_path)
    ts = now()
    store.update(lambda cabinet: reap_expired(cabinet, ts))
    saved: Dict[str, Any] = {}

    def mutate(cabinet: Dict[str, Any]) -> None:
        rid = cred["rid"]
        if rid in cabinet["orders"]:
            raise ConflictError(
                "this order was already restored at this point",
                code_override="ALREADY_RESTORED",
                rid=rid,
            )
        if any(item["jti"] == cred["jti"] for item in cabinet.get("spent_credentials", [])):
            raise ConflictError(
                "this recovery credential was already spent",
                code_override="CREDENTIAL_SPENT",
                jti=cred["jti"],
            )
        grants = _matching_grants(cabinet, point, cred["suspension_id"])
        if not grants:
            raise UnauthorizedError(
                "this point holds no support grant for the suspension",
                code_override="NO_SUPPORT_GRANT",
                point=point,
                suspension_id=cred["suspension_id"],
            )
        live = [
            grant
            for grant in grants
            if not _grant_revoked(
                cabinet, point, cred["suspension_id"], grant["grant_id"]
            )
        ]
        if not live:
            raise UnauthorizedError(
                "the support grant for this suspension was revoked",
                code_override="GRANT_REVOKED",
                grant_id=grants[-1]["grant_id"],
                suspension_id=cred["suspension_id"],
            )
        grant = live[-1]
        quota = int(config.get("reissue_quota", 0))
        used = int(cabinet.get("quota_used", 0))
        if used >= quota:
            raise ConflictError(
                "this shift's promised reissue quota is exhausted",
                code_override="REISSUE_QUOTA_EXHAUSTED",
                quota=quota,
                used=used,
            )
        slot = _claim_free_slot(cabinet, ts)
        if slot is None:
            views = [_slot_view(item, cabinet) for item in cabinet["slots"]]
            raise FullError(
                "no free slot at this reissue point right now",
                occupied_slots=views,
            )

        order = {
            "rid": rid,
            "policy": "reservation",
            "state": "reserved",
            "slot": slot["index"],
            "segments_total": int(cred["segments_total"]),
            "segments": {},
            "idempotency_keys": {},
            "ticket_hash": sha256_hex(ticket),
            "upload_key_hash": None,
            "bound_channel": witness["channel"],
            "channel_history": [
                {
                    "at": ts,
                    "time": iso(ts),
                    "event": "restored-at-reissue-point",
                    "channel": witness["channel"],
                }
            ],
            "egress_observations": [],
            "created_at": ts,
            "created_iso": iso(ts),
            "reservation_expires_at": ts + int(config["reservation_ttl_seconds"]),
            "reservation_expires_iso": iso(ts + int(config["reservation_ttl_seconds"])),
            "partial_expires_at": None,
            "package_sha256": None,
            "signoff": None,
            "delivered_at": None,
            "artifact_path": None,
            "reissue": True,
            "restored_from": {
                "suspension_id": cred["suspension_id"],
                "credential_jti": cred["jti"],
                "received_segments": cred["received_segments"],
                "received_sha256": cred["received_sha256"],
                "grant_id": grant["grant_id"],
                "point": point,
            },
            "events": [],
        }
        _append_event(
            order,
            "reserved",
            f"reissue restored from suspension {cred['suspension_id']} "
            f"(credential {cred['jti']}, grant {grant['grant_id']})",
            ts,
        )
        cabinet["orders"][rid] = order
        slot["order_id"] = rid
        slot["state"] = "reserved"
        cabinet["quota_used"] = used + 1
        cabinet.setdefault("spent_credentials", []).append(
            {"jti": cred["jti"], "rid": rid, "spent_at": ts, "spent_iso": iso(ts)}
        )
        receipt = sign_token(
            {
                "typ": REDEMPTION_TOKEN_TYPE,
                "rid": rid,
                "point": point,
                "jti": cred["jti"],
                "suspension_id": cred["suspension_id"],
                "iat": ts,
            },
            key,
        )
        cabinet.setdefault("redemptions", []).append(
            {"rid": rid, "jti": cred["jti"], "point": point, "at": ts, "time": iso(ts)}
        )
        saved.update(
            {
                "rid": rid,
                "slot": slot["index"],
                "quota_remaining": quota - (used + 1),
                "receipt": receipt,
            }
        )

    store.update(mutate)
    result: Dict[str, Any] = {
        "ok": True,
        "status": "restored",
        "point": point,
        "rid": saved["rid"],
        "slot": saved["slot"],
        "segments_total": int(cred["segments_total"]),
        "bound_channel": witness["channel"],
        "quota_remaining": saved["quota_remaining"],
        "receipt": saved["receipt"],
        "note": "the original private ticket now authorizes writes for the restored order",
    }
    if receipt_out:
        path = write_private_json(
            receipt_out,
            {
                "schema": "anon-station-redemption/1",
                "receipt": saved["receipt"],
                "rid": saved["rid"],
                "point": point,
                "note": "hand this back to the intake cabinet to merge cross-cabinet status",
            },
        )
        result["receipt_path"] = str(path)
    return result


def claimant_view(store: Store, ticket: str) -> Dict[str, Any]:
    """The claimant's own narrow view at this point (nothing about others)."""

    config = store.config()
    _require_station(config)
    key = store.key()
    payload = verify_token(ticket, key, expected_type="ticket")
    cabinet = store.read_cabinet()
    order = cabinet["orders"].get(payload["rid"])
    if order is None or order.get("ticket_hash") != sha256_hex(ticket):
        raise NotFoundError("no restored order for this ticket at this point")
    return {
        "ok": True,
        "point": config["point"],
        "rid": order["rid"],
        "state": order["state"],
        "slot": order.get("slot"),
        "segments_received": len(order.get("segments", {})),
        "segments_total": int(order["segments_total"]),
        "missing_indexes": _missing_segments(order),
        "restored_from": order.get("restored_from"),
        "reservation_expires_at": order.get("reservation_expires_at"),
        "delivered_at": order.get("delivered_at"),
    }
