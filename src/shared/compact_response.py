"""Reversible compact representation of Model 3 semantic responses.

Versioned separately from the Farmer API and TCP protocol.
No filesystem, database, network or environment dependencies.
"""

from __future__ import annotations

import copy
import json

from .model3_question_rules import presentation_text

COMPACT_VERSION = "starherd-compact-response/v0.1"
SEMANTIC_VERSION = "semantic-retrieval-response/v0.1"
MAX_JSON_BYTES = 1_048_576


class CompactResponseError(ValueError):
    """Invalid or unsupported compact response."""


def _require(condition, message):
    if not condition:
        raise CompactResponseError(message)



def encode(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode('utf-8')

def query_from_request(request):
    query = {'question_id': request['question']['question_id'], 'intent': request['question']['intent'], 'domain': request['domain'], 'language': request['language']}
    if 'profile_id' in request:
        query['profile_id'] = request['profile_id']
    return query

def reconstructed_summary(rows):
    return ' '.join((presentation_text(row[0], row[1]) for row in rows))[:1000]

def compact_match(match):
    observations = match['observation_matches']
    if not observations:
        raise CompactResponseError('Unsupported or inconsistent semantic response.')
    cid = match['context_payload_id']
    if not cid.startswith('ctx_model3_'):
        raise CompactResponseError('Unsupported or inconsistent semantic response.')
    common_attributes = copy.deepcopy(observations[0]['attributes'])
    common_attributes.pop('step_id', None)
    for observation in observations[1:]:
        attrs = observation['attributes']
        for key in list(common_attributes):
            if key not in attrs or encode(attrs[key]) != encode(common_attributes[key]):
                common_attributes.pop(key)
    compact = {'context_id': cid, 'context': match['context'], 'observed_at': match['observed_at'], 'source': match['source'], 'location': match['location'], 'profile_id': match['profile_id'], 'topics': match['matched_topics'], 'summary_language': match['summary']['language'], 'shared_attributes': common_attributes, 'steps': []}
    for observation in observations:
        attrs = observation['attributes']
        step = attrs['step_id']
        if not type(step) is int:
            raise CompactResponseError('Unsupported or inconsistent semantic response.')
        row = [step, observation['summary']]
        expected_id = cid.replace('ctx_model3_', 'obs_model3_', 1) + '_' + str(step)
        exceptions = {}
        if observation['observation_id'] != expected_id:
            exceptions['observation_id'] = observation['observation_id']
        if observation['label'] != f'step_{step}':
            exceptions['label'] = observation['label']
        if observation['observation_type'] != 'livestock_step':
            exceptions['observation_type'] = observation['observation_type']
        if observation['observed_at'] != match['observed_at']:
            exceptions['observed_at'] = observation['observed_at']
        if observation['evidence_refs']:
            exceptions['evidence_refs'] = observation['evidence_refs']
        additional_attributes = {key: value for key, value in attrs.items() if key != 'step_id' and key not in common_attributes}
        if additional_attributes:
            exceptions['attributes'] = additional_attributes
        if exceptions:
            row.append(exceptions)
        compact['steps'].append(row)
    rebuilt_summary = reconstructed_summary(compact['steps'])
    if rebuilt_summary != match['summary']['text']:
        compact['summary_text'] = match['summary']['text']
    if match['evidence_refs']:
        compact['evidence_refs'] = match['evidence_refs']
    if match['related_events']:
        compact['related_events'] = match['related_events']
    return compact

def expand_match(compact, rank):
    cid = compact['context_id']
    observations = []
    for row in compact['steps']:
        step, summary = row[:2]
        exceptions = copy.deepcopy(row[2]) if len(row) == 3 else {}
        attrs = {'step_id': step, **compact['shared_attributes'], **exceptions.pop('attributes', {})}
        observation = {'observation_id': cid.replace('ctx_model3_', 'obs_model3_', 1) + '_' + str(step), 'observation_type': 'livestock_step', 'label': f'step_{step}', 'summary': summary, 'observed_at': compact['observed_at'], 'evidence_refs': [], 'attributes': attrs, **exceptions}
        observations.append(observation)
    summary = compact.get('summary_text')
    if summary is None:
        summary = reconstructed_summary(compact['steps'])
    return {'match_id': f'match_semantic_{rank}_{cid}', 'rank': rank, 'context_payload_id': cid, 'context': compact['context'], 'profile_id': compact['profile_id'], 'observed_at': compact['observed_at'], 'matched_topics': compact['topics'], 'summary': {'text': summary, 'language': compact['summary_language']}, 'observation_matches': observations, 'related_events': compact.get('related_events', []), 'evidence_refs': compact.get('evidence_refs', []), 'source': compact['source'], 'location': compact['location']}

def compact_response(response, request):
    if not response['schema_version'] == 'semantic-retrieval-response/v0.1':
        raise CompactResponseError('Unsupported or inconsistent semantic response.')
    if not response['request_id'] == request['request_id']:
        raise CompactResponseError('Unsupported or inconsistent semantic response.')
    if not response['query'] == query_from_request(request):
        raise CompactResponseError('Unsupported or inconsistent semantic response.')
    if not response['scope'] == request['scope']:
        raise CompactResponseError('Unsupported or inconsistent semantic response.')
    answer = copy.deepcopy(response['answer'])
    if not answer['supporting_match_refs'] == [match['match_id'] for match in response['matches']]:
        raise CompactResponseError('Unsupported or inconsistent semantic response.')
    answer.pop('supporting_match_refs')
    return {'schema_version': 'starherd-compact-response/v0.1', 'request_id': response['request_id'], 'response_id': response['response_id'], 'generated_at': response['generated_at'], 'status': response['status'], 'retrieval': response['retrieval'], 'answer': answer, 'records': [compact_match(match) for match in response['matches']]}

def expand_response(compact, request):
    if not compact['schema_version'] == 'starherd-compact-response/v0.1':
        raise CompactResponseError('Unsupported or inconsistent semantic response.')
    if not compact['request_id'] == request['request_id']:
        raise CompactResponseError('Unsupported or inconsistent semantic response.')
    matches = [expand_match(item, rank) for rank, item in enumerate(compact['records'], 1)]
    answer = {**compact['answer'], 'supporting_match_refs': [match['match_id'] for match in matches]}
    return {'schema_version': 'semantic-retrieval-response/v0.1', 'request_id': compact['request_id'], 'response_id': compact['response_id'], 'generated_at': compact['generated_at'], 'status': compact['status'], 'query': query_from_request(request), 'scope': request['scope'], 'retrieval': compact['retrieval'], 'matches': matches, 'answer': answer}




def _check_json(value):
    """Apply a bounded serialization check."""

    raw = encode(value)

    _require(
        0 < len(raw) <= MAX_JSON_BYTES,
        "Response exceeds codec capacity.",
    )

    return raw


def _check_request(request):

    _require(
        isinstance(request, dict)
        and request.get("schema_version")
        == "farmer-query-request/v0.1",
        "Invalid original farmer request.",
    )

    rid = request.get("request_id")

    _require(
        isinstance(rid, str)
        and 1 <= len(rid) <= 128,
        "Invalid request identity.",
    )

    scope = request.get("scope")

    _require(
        isinstance(scope, dict),
        "Invalid request scope.",
    )

    refs = scope.get("context_payload_refs")

    _require(
        isinstance(refs, list)
        and all(
            isinstance(ref, str) and ref
            for ref in refs
        ),
        "Invalid context references.",
    )

    for field in ("mission_id", "session_id"):

        value = scope.get(field)

        _require(
            value is None
            or isinstance(value, str) and bool(value),
            "Invalid deployment scope.",
        )

    _check_json(request)


def _check_full(response, request):

    _check_request(request)

    _require(
        isinstance(response, dict)
        and response.get("schema_version")
        == SEMANTIC_VERSION,
        "Unsupported semantic response version.",
    )

    _require(
        response.get("request_id")
        == request["request_id"],
        "Response request identity mismatch.",
    )

    _require(
        response.get("scope") == request["scope"],
        "Response scope mismatch.",
    )

    _require(
        response.get("query")
        == query_from_request(request),
        "Response query metadata mismatch.",
    )

    for field in ("response_id", "generated_at"):

        _require(
            isinstance(response.get(field), str)
            and bool(response[field]),
            "Missing response metadata.",
        )

    status = response.get("status")

    matches = response.get("matches")

    _require(
        status in ("matches_found", "no_matches")
        and isinstance(matches, list)
        and bool(matches) == (status == "matches_found"),
        "Inconsistent response status.",
    )

    answer = response.get("answer")

    _require(
        isinstance(answer, dict)
        and isinstance(answer.get("text"), str)
        and isinstance(
            answer.get("supporting_match_refs"), list
        ),
        "Invalid answer structure.",
    )

    _require(
        isinstance(response.get("retrieval"), dict),
        "Invalid retrieval metadata.",
    )

    scope = request["scope"]

    seen_contexts = set()

    for match in matches:

        _require(
            isinstance(match, dict),
            "Invalid semantic match.",
        )

        cid = match.get("context_payload_id")

        _require(
            isinstance(cid, str)
            and cid.startswith("ctx_model3_")
            and cid not in seen_contexts,
            "Unsupported or duplicate context.",
        )

        seen_contexts.add(cid)

        _require(
            not scope["context_payload_refs"]
            or cid in scope["context_payload_refs"],
            "Unexpected context reference.",
        )

        context = match.get("context")

        _require(
            isinstance(context, dict),
            "Missing context scope.",
        )

        for field in ("mission_id", "session_id"):

            requested = scope.get(field)

            if requested is not None:

                _require(
                    context.get(field) == requested,
                    "Matched context outside request scope.",
                )

        observations = match.get("observation_matches")

        _require(
            isinstance(observations, list)
            and 1 <= len(observations) <= 8,
            "Unsupported Model 3 observation structure.",
        )

        seen_steps = set()

        for observation in observations:

            _require(
                isinstance(observation, dict)
                and isinstance(
                    observation.get("attributes"), dict
                )
                and isinstance(
                    observation.get("summary"), str
                ),
                "Invalid observation.",
            )

            step = observation["attributes"].get("step_id")

            _require(
                type(step) is int
                and 1 <= step <= 8
                and step not in seen_steps,
                "Invalid or duplicate Model 3 step.",
            )

            seen_steps.add(step)

    _require(
        answer["supporting_match_refs"]
        == [match["match_id"] for match in matches],
        "Supporting evidence references mismatch.",
    )

    _check_json(response)


def _check_compact(compact, request):

    _check_request(request)

    _require(
        isinstance(compact, dict)
        and compact.get("schema_version")
        == COMPACT_VERSION,
        "Unsupported compact response version.",
    )

    _require(
        compact.get("request_id")
        == request["request_id"],
        "Compact request identity mismatch.",
    )

    _check_json(compact)

    records = compact.get("records")

    _require(
        isinstance(records, list),
        "Invalid compact records.",
    )

    allowed_exceptions = {
        "observation_id",
        "label",
        "observation_type",
        "observed_at",
        "evidence_refs",
        "attributes",
    }

    for record in records:

        _require(
            isinstance(record, dict),
            "Invalid compact record.",
        )

        shared = record.get("shared_attributes")

        _require(
            isinstance(shared, dict)
            and "step_id" not in shared,
            "Invalid shared attributes.",
        )

        steps = record.get("steps")

        _require(
            isinstance(steps, list)
            and 1 <= len(steps) <= 8,
            "Invalid compact step collection.",
        )

        seen = set()

        for row in steps:

            _require(
                isinstance(row, list)
                and len(row) in (2, 3),
                "Invalid compact step.",
            )

            step, summary = row[:2]

            _require(
                type(step) is int
                and 1 <= step <= 8
                and step not in seen
                and isinstance(summary, str),
                "Invalid or duplicate compact step.",
            )

            seen.add(step)

            if len(row) == 3:

                extra = row[2]

                _require(
                    isinstance(extra, dict)
                    and bool(extra)
                    and not set(extra) - allowed_exceptions,
                    "Invalid compact step exceptions.",
                )

                attributes = extra.get("attributes", {})

                _require(
                    isinstance(attributes, dict)
                    and "step_id" not in attributes
                    and not set(attributes) & set(shared),
                    "Conflicting observation attributes.",
                )


def encode_compact(response, request):
    """Create compact JSON-compatible data without silent loss."""

    try:

        _check_full(response, request)

        compact = compact_response(response, request)

        _check_compact(compact, request)

        reconstructed = expand_response(compact, request)

        _require(
            _check_json(reconstructed) == _check_json(response),
            "Response cannot be reconstructed exactly.",
        )

        return compact

    except CompactResponseError:
        raise

    except (
        KeyError, TypeError, ValueError, AttributeError,
        IndexError, RecursionError, OverflowError,
    ):
        raise CompactResponseError(
            "Invalid or unsupported semantic response."
        ) from None


def decode_compact(compact, request):
    """Restore the semantic response using the original request."""

    try:

        _check_compact(compact, request)

        result = expand_response(compact, request)

        _check_full(result, request)

        canonical = compact_response(result, request)

        _require(
            _check_json(canonical) == _check_json(compact),
            "Noncanonical or unsupported compact representation.",
        )

        return result

    except CompactResponseError:
        raise

    except (
        KeyError, TypeError, ValueError, AttributeError,
        IndexError, RecursionError, OverflowError,
    ):
        raise CompactResponseError(
            "Invalid or unsupported compact response."
        ) from None
