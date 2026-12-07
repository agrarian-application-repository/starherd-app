"""Compact Q1-Q5 bundle for one selected observation."""

import hashlib
import json


class BundleError(ValueError):
    pass


def encode_json(value):
    return json.dumps(
        value,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
        allow_nan=False,
    ).encode("utf-8")


def build_q1q5_bundle(context_payload_id, results):
    """Build one bundle from five existing CDS query results."""

    if not isinstance(context_payload_id, str) or not context_payload_id:
        raise BundleError("Selected observation ID is required.")

    if not isinstance(results, (list, tuple)) or len(results) != 5:
        raise BundleError("Exactly five CDS responses are required.")

    answers = []

    for number, result in enumerate(results, start=1):
        if not isinstance(result, dict):
            raise BundleError("Invalid CDS response.")

        if result.get("status") != "matches_found":
            raise BundleError("Missing CDS observation match.")

        matches = result.get("matches")
        if (
            not isinstance(matches, list)
            or not matches
            or any(
                not isinstance(m, dict)
                or m.get("context_payload_id") != context_payload_id
                for m in matches
            )
        ):
            raise BundleError("Response does not match selected observation.")

        answer = result.get("answer")

        if (
            not isinstance(answer, dict)
            or not isinstance(answer.get("text"), str)
            or not isinstance(answer.get("supporting_match_refs"), list)
        ):
            raise BundleError("Incomplete answer or evidence references.")

        answers.append({
            "q": number,
            "answer": answer,
        })

    content = {
        "schema_version": "starherd-q1q5-bundle/v1",
        "context_payload_id": context_payload_id,
        "answers": answers,
    }

    # Content-derived ID enables integrity checking and deduplication.
    bundle_id = hashlib.sha256(encode_json(content)).hexdigest()

    return {
        **content,
        "bundle_id": bundle_id,
    }


def plan_q1q5_delivery(bundle, response_header, max_frame_bytes=5000):
    """Plan one complete bundle or five individually framed answers.

    response_header contains the normal CDS reply metadata, without result.
    This plans payloads; actual TCP sending/ACKs are implemented separately.
    """
    if (
        not isinstance(bundle, dict)
        or not isinstance(response_header, dict)
        or "result" in response_header
        or not 0 < max_frame_bytes <= 5000
    ):
        raise BundleError("Invalid delivery parameters.")

    content = {k: v for k, v in bundle.items() if k != "bundle_id"}
    expected = hashlib.sha256(encode_json(content)).hexdigest()

    if bundle.get("bundle_id") != expected:
        raise BundleError("Bundle integrity verification failed.")

    answers = bundle.get("answers")

    if (
        not isinstance(answers, list)
        or len(answers) != 5
        or [x.get("q") for x in answers] != [1, 2, 3, 4, 5]
    ):
        raise BundleError("Complete ordered Q1-Q5 required.")

    def framed_size(payload):
        return 4 + len(encode_json({
            **response_header,
            "result": payload,
        }))

    # Preferred path: all five answers in one transmitted frame.
    full_size = framed_size(bundle)

    if full_size <= max_frame_bytes:
        return {
            "mode": "bundle",
            "messages": [bundle],
            "frame_bytes": [full_size],
        }

    # Fallback: preserve each complete answer and its evidence references.
    messages = []

    for item in answers:
        part = {
            "schema_version": "starherd-q1q5-part/v1",
            "bundle_id": bundle["bundle_id"],
            "context_payload_id": bundle["context_payload_id"],
            "q": item["q"],
            "total": 5,
            "answer": item["answer"],
        }

        part["part_sha256"] = hashlib.sha256(
            encode_json(part)
        ).hexdigest()

        messages.append(part)

    sizes = [framed_size(part) for part in messages]

    # An exceptionally oversized individual answer would require a
    # separate bounded fragmentation mechanism; never truncate it.
    if any(size > max_frame_bytes for size in sizes):
        raise BundleError(
            "An individual answer exceeds the per-message limit."
        )

    return {
        "mode": "individual",
        "messages": messages,
        "frame_bytes": sizes,
    }
