
import threading
import time
import uuid
from typing import Any, Dict, List

import requests
from fastapi import FastAPI, HTTPException

from darkmesh_sdl.constants import NODE_API_PREFIX
from darkmesh_sdl.node.context import NodeContext

from darkmesh_skill_warm_intro.models import (
    WarmIntroConsentRequest,
    WarmIntroConsentResponse,
    WarmIntroRequest,
    WarmIntroResponse,
)
from darkmesh_skill_warm_intro.policy import PolicyError, match_target, validate_constraints, validate_template
from darkmesh_skill_warm_intro.psi import PRIME, apply_secret, blind_items, decode_values, encode_values, generate_secret


def _coerce_strength(value: Any, default: float = 0.5) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


class WarmIntroPlugin:
    name = "warm_intro_v1"

    def register(self, app: FastAPI, ctx: NodeContext) -> None:
        pending_lock = threading.Lock()
        pending_requests: Dict[str, Dict[str, Any]] = {}

        sessions_lock = threading.Lock()
        warm_intro_sessions: Dict[str, Dict[str, Any]] = {}

        reveal_tokens_lock = threading.Lock()
        issued_reveal_tokens: Dict[str, Dict[str, Any]] = {}

        ctx.register_peer_path(f"{NODE_API_PREFIX}/skills/warm-intro/psi/respond")
        ctx.register_peer_path(f"{NODE_API_PREFIX}/skills/warm-intro/reveal")
        ctx.register_peer_prefix(f"{NODE_API_PREFIX}/skills/warm-intro/inbox/")

        def cleanup_sessions_locked() -> None:
            now = time.time()
            stale_ids = []
            ttl = max(60.0, ctx.config.warm_intro_session_ttl)
            for request_id, record in warm_intro_sessions.items():
                created_at = float(record.get("created_at", 0.0))
                if now - created_at > ttl:
                    stale_ids.append(request_id)
            for request_id in stale_ids:
                warm_intro_sessions.pop(request_id, None)

        def cleanup_reveal_tokens_locked() -> None:
            now = time.time()
            ttl = max(60.0, ctx.config.reveal_token_ttl_seconds)
            stale_tokens = []
            for token, record in issued_reveal_tokens.items():
                created_at = float(record.get("created_at", 0.0))
                if now - created_at > ttl:
                    stale_tokens.append(token)
            for token in stale_tokens:
                issued_reveal_tokens.pop(token, None)

        @app.post(f"{NODE_API_PREFIX}/skills/warm-intro/request", response_model=WarmIntroResponse)
        def warm_intro_request(request: WarmIntroRequest) -> WarmIntroResponse:
            try:
                validate_template(request.template)
                constraints = validate_constraints(request.constraints.model_dump())
            except PolicyError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

            contacts = ctx.vault.load("contacts")
            interactions = ctx.vault.load("interactions")

            if not contacts:
                raise HTTPException(status_code=400, detail="contacts integration has no records")

            interaction_map: Dict[str, float] = {}
            for record in interactions:
                email = (record.get("email") or "").strip().lower()
                if not email:
                    continue
                interaction_map[email] = _coerce_strength(record.get("strength", 0.5))

            identifiers: List[str] = []
            strengths: List[float] = []
            for contact in contacts:
                email = contact.get("email")
                if not email:
                    continue
                normalized = str(email).strip().lower()
                identifiers.append(normalized)
                strengths.append(_coerce_strength(interaction_map.get(normalized, contact.get("strength", 0.5))))

            if not identifiers:
                raise HTTPException(status_code=400, detail="No contacts available")

            if not ctx.config.relay_url:
                raise HTTPException(status_code=500, detail="relay_url not configured")

            secret_a = generate_secret(PRIME)
            blinded_x = blind_items(identifiers, secret_a, PRIME)

            request_id = uuid.uuid4().hex[:8]
            response_token = uuid.uuid4().hex

            with pending_lock:
                pending_requests[request_id] = {
                    "token": response_token,
                    "responses": [],
                    "created_at": time.time(),
                }

            try:
                ctx.publish_to_relay(
                    {
                        "request_id": request_id,
                        "requester_id": ctx.config.node_id,
                        "requester_url": ctx.config.listen_url,
                        "template": request.template,
                        "target": request.target.model_dump(),
                        "constraints": constraints,
                        "psi": {
                            "protocol": "dh-psi-v1",
                            "p": format(PRIME, "x"),
                            "x_values": encode_values(blinded_x),
                        },
                        "response_token": response_token,
                        "ttl_seconds": ctx.config.post_ttl_seconds,
                    }
                )
            except HTTPException:
                with pending_lock:
                    pending_requests.pop(request_id, None)
                raise

            deadline = time.time() + max(0.1, ctx.config.response_wait_seconds)
            while time.time() < deadline:
                time.sleep(0.1)

            with pending_lock:
                request_slot = pending_requests.pop(request_id, {"responses": []})
                responses = list(request_slot.get("responses", []))

            candidate_details: List[Dict[str, Any]] = []
            seen_pseudonyms = set()

            for response in responses:
                if not response.get("eligible"):
                    continue

                psi_payload = response.get("psi") or {}
                x_values_b = decode_values(psi_payload.get("x_values_b", []))
                y_values_b = decode_values(psi_payload.get("y_values_b", []))
                if not x_values_b or not y_values_b:
                    continue

                x_values_b_map: Dict[int, int] = {value: idx for idx, value in enumerate(x_values_b)}

                intersection_index = None
                for yb in y_values_b:
                    yba = pow(yb, secret_a, PRIME)
                    if yba in x_values_b_map:
                        intersection_index = x_values_b_map.get(yba)
                        break

                if intersection_index is None or intersection_index >= len(strengths):
                    continue

                local_strength = strengths[intersection_index]
                target_strength = _coerce_strength(response.get("target_strength", 0.5))
                score = 0.6 * local_strength + 0.4 * target_strength
                if score < constraints["min_strength"]:
                    continue

                responder = response.get("responder") or {}
                pseudonym_id = str(responder.get("pseudonym_id", "unknown"))
                responder_node_id = str(responder.get("node_id", ""))
                responder_url = str(response.get("responder_url") or responder.get("url") or "").rstrip("/")
                reveal_token = str(response.get("reveal_token", "")).strip()

                if pseudonym_id in seen_pseudonyms:
                    continue
                if not responder_url or not reveal_token:
                    continue

                seen_pseudonyms.add(pseudonym_id)
                candidate_details.append(
                    {
                        "pseudonym_id": pseudonym_id,
                        "score": round(score, 3),
                        "requires_consent": True,
                        "responder_node_id": responder_node_id,
                        "responder_url": responder_url,
                        "reveal_token": reveal_token,
                    }
                )

            candidate_details.sort(key=lambda item: item["score"], reverse=True)
            candidate_details = candidate_details[: constraints["max_candidates"]]

            candidates: List[Dict[str, Any]] = []
            session_candidates: Dict[str, Dict[str, Any]] = {}
            for item in candidate_details:
                consent_id = uuid.uuid4().hex[:10]
                session_candidates[consent_id] = {
                    "pseudonym_id": item["pseudonym_id"],
                    "responder_node_id": item["responder_node_id"],
                    "responder_url": item["responder_url"],
                    "score": item["score"],
                    "reveal_token": item["reveal_token"],
                }
                candidates.append(
                    {
                        "pseudonym_id": item["pseudonym_id"],
                        "score": item["score"],
                        "requires_consent": True,
                        "consent_id": consent_id,
                    }
                )

            if session_candidates:
                with sessions_lock:
                    cleanup_sessions_locked()
                    warm_intro_sessions[request_id] = {
                        "created_at": time.time(),
                        "template": request.template,
                        "target": request.target.model_dump(),
                        "candidates": session_candidates,
                    }

            privacy_cost = round(0.1 * max(1, len(responses)), 3)
            return WarmIntroResponse(request_id=request_id, candidates=candidates, privacy_cost=privacy_cost)

        @app.post(f"{NODE_API_PREFIX}/skills/warm-intro/consent", response_model=WarmIntroConsentResponse)
        def warm_intro_consent(request: WarmIntroConsentRequest) -> WarmIntroConsentResponse:
            with sessions_lock:
                cleanup_sessions_locked()
                session = warm_intro_sessions.get(request.request_id)
                if session is None:
                    raise HTTPException(status_code=404, detail="request_id not found or expired")

                candidate = (session.get("candidates") or {}).get(request.consent_id)
                if candidate is None:
                    raise HTTPException(status_code=404, detail="consent_id not found")

                cached_result = candidate.get("reveal_result")
                target = session.get("target") or {}
                template = str(session.get("template", "warm_intro_v1"))

            pseudonym_id = str(candidate.get("pseudonym_id", "unknown"))

            if cached_result is not None:
                return WarmIntroConsentResponse(
                    request_id=request.request_id,
                    consent_id=request.consent_id,
                    approved=bool(cached_result.get("approved", False)),
                    pseudonym_id=pseudonym_id,
                    intro=cached_result.get("intro"),
                )

            responder_url = str(candidate.get("responder_url", "")).rstrip("/")
            if not responder_url:
                raise HTTPException(status_code=502, detail="candidate responder url unavailable")

            reveal_payload = {
                "request_id": request.request_id,
                "requester_id": ctx.config.node_id,
                "template": template,
                "target": target,
                "candidate": {
                    "pseudonym_id": pseudonym_id,
                    "responder_node_id": candidate.get("responder_node_id"),
                },
                "reveal_token": candidate.get("reveal_token"),
            }

            try:
                reveal_resp = requests.post(
                    f"{responder_url}{NODE_API_PREFIX}/skills/warm-intro/reveal",
                    json=reveal_payload,
                    headers=ctx.peer_auth_headers(),
                    timeout=8,
                )
                reveal_resp.raise_for_status()
                reveal_payload_resp = reveal_resp.json()
            except requests.RequestException as exc:
                raise HTTPException(status_code=502, detail=f"Reveal error: {exc}") from exc

            approved = bool(reveal_payload_resp.get("approved", False))
            result = {
                "approved": approved,
                "intro": reveal_payload_resp.get("intro") if approved else None,
            }

            with sessions_lock:
                live = warm_intro_sessions.get(request.request_id)
                if live:
                    live_candidate = (live.get("candidates") or {}).get(request.consent_id)
                    if live_candidate is not None:
                        live_candidate["reveal_result"] = result

            return WarmIntroConsentResponse(
                request_id=request.request_id,
                consent_id=request.consent_id,
                approved=approved,
                pseudonym_id=pseudonym_id,
                intro=result.get("intro"),
            )

        @app.post(f"{NODE_API_PREFIX}/skills/warm-intro/inbox/{{request_id}}")
        def warm_intro_inbox(request_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
            response_token = str(payload.get("response_token", ""))
            response = payload.get("response") or payload

            with pending_lock:
                slot = pending_requests.get(request_id)
                if slot is None:
                    raise HTTPException(status_code=404, detail="request not found")
                if slot.get("token") != response_token:
                    raise HTTPException(status_code=403, detail="invalid response_token")
                slot["responses"].append(response)
                count = len(slot["responses"])

            return {"ok": True, "received": count}

        @app.post(f"{NODE_API_PREFIX}/skills/warm-intro/psi/respond")
        def warm_intro_psi_respond(payload: Dict[str, Any]) -> Dict[str, Any]:
            request_id = str(payload.get("request_id", "")).strip()
            requester_id = str(payload.get("requester_id", "")).strip()
            target = payload.get("target") or {}
            psi = payload.get("psi") or {}

            if not request_id or not requester_id:
                return {"request_id": request_id or None, "eligible": False}

            contacts = ctx.vault.load("contacts")
            interactions = ctx.vault.load("interactions")

            interaction_map: Dict[str, float] = {}
            for record in interactions:
                email = (record.get("email") or "").strip().lower()
                if not email:
                    continue
                interaction_map[email] = _coerce_strength(record.get("strength", 0.5))

            matches = [c for c in contacts if match_target(c, target)]
            if not matches:
                return {"request_id": payload.get("request_id"), "eligible": False}

            target_strength = 0.5
            for contact in matches:
                email = (contact.get("email") or "").strip().lower()
                strength = interaction_map.get(email, _coerce_strength(contact.get("strength", 0.5)))
                target_strength = max(target_strength, _coerce_strength(strength))

            x_values = decode_values(psi.get("x_values", []))
            if not x_values:
                return {"request_id": payload.get("request_id"), "eligible": False}

            secret_b = generate_secret(PRIME)
            x_values_b = apply_secret(x_values, secret_b, PRIME)
            y_values_b = blind_items(ctx.config.self_identifiers, secret_b, PRIME)

            reveal_token = uuid.uuid4().hex
            with reveal_tokens_lock:
                cleanup_reveal_tokens_locked()
                issued_reveal_tokens[reveal_token] = {
                    "created_at": time.time(),
                    "request_id": request_id,
                    "requester_id": requester_id,
                }

            return {
                "request_id": payload.get("request_id"),
                "eligible": True,
                "responder": {
                    "node_id": ctx.config.node_id,
                    "pseudonym_id": ctx.config.pseudonym_id,
                    "url": ctx.config.listen_url,
                },
                "responder_url": ctx.config.listen_url,
                "target_strength": round(target_strength, 3),
                "reveal_token": reveal_token,
                "psi": {
                    "protocol": "dh-psi-v1",
                    "p": format(PRIME, "x"),
                    "x_values_b": encode_values(x_values_b),
                    "y_values_b": encode_values(y_values_b),
                },
            }

        @app.post(f"{NODE_API_PREFIX}/skills/warm-intro/reveal")
        def warm_intro_reveal(payload: Dict[str, Any]) -> Dict[str, Any]:
            request_id = str(payload.get("request_id", "")).strip()
            requester_id = str(payload.get("requester_id", "")).strip()
            template = str(payload.get("template", "warm_intro_v1")).strip()
            target = payload.get("target") or {}
            candidate = payload.get("candidate") or {}
            reveal_token = str(payload.get("reveal_token", "")).strip()

            if not requester_id:
                raise HTTPException(status_code=400, detail="requester_id is required")
            if not reveal_token:
                return {
                    "request_id": request_id,
                    "approved": False,
                    "reason": "missing_reveal_token",
                }

            with reveal_tokens_lock:
                cleanup_reveal_tokens_locked()
                token_record = issued_reveal_tokens.get(reveal_token)
                if token_record is None:
                    return {
                        "request_id": request_id,
                        "approved": False,
                        "reason": "invalid_reveal_token",
                    }
                token_request_id = str(token_record.get("request_id", ""))
                token_requester_id = str(token_record.get("requester_id", ""))
                if token_request_id != request_id or token_requester_id != requester_id:
                    return {
                        "request_id": request_id,
                        "approved": False,
                        "reason": "reveal_token_mismatch",
                    }
                issued_reveal_tokens.pop(reveal_token, None)

            try:
                validate_template(template)
            except PolicyError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

            expected_responder = str(candidate.get("responder_node_id", "")).strip()
            if expected_responder and expected_responder != ctx.config.node_id:
                return {
                    "request_id": request_id,
                    "approved": False,
                    "reason": "candidate_mismatch",
                }

            contacts = ctx.vault.load("contacts")
            interactions = ctx.vault.load("interactions")

            interaction_map: Dict[str, float] = {}
            for record in interactions:
                email = (record.get("email") or "").strip().lower()
                if not email:
                    continue
                interaction_map[email] = _coerce_strength(record.get("strength", 0.5))

            matches = [c for c in contacts if match_target(c, target)]
            if not matches:
                return {
                    "request_id": request_id,
                    "approved": False,
                    "reason": "no_target_match",
                }

            best_contact: Dict[str, Any] = matches[0]
            best_strength = 0.0
            for contact in matches:
                email = (contact.get("email") or "").strip().lower()
                strength = interaction_map.get(email, _coerce_strength(contact.get("strength", 0.5)))
                strength = _coerce_strength(strength)
                if strength >= best_strength:
                    best_strength = strength
                    best_contact = contact

            intro = {
                "connector": {
                    "node_id": ctx.config.node_id,
                    "pseudonym_id": ctx.config.pseudonym_id,
                },
                "target_contact": {
                    "name": best_contact.get("name"),
                    "email": best_contact.get("email"),
                    "org": best_contact.get("org"),
                    "role": best_contact.get("role"),
                },
                "relationship_strength": round(best_strength, 3),
                "next_step": "Ask connector to forward an intro to the target contact.",
            }

            return {
                "request_id": request_id,
                "approved": True,
                "intro": intro,
            }


def build_plugin() -> WarmIntroPlugin:
    return WarmIntroPlugin()
