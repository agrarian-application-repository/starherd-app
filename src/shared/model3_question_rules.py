"""Five-question mappings from existing Model 3 observation steps.

A retrieval match means relevant mapped observation text exists, *not* that
isolation, lameness or an anomaly has been confirmed. Positive findings are
separately evaluated when composing a cautious farmer-facing answer.
"""
from __future__ import annotations

import re
from collections import defaultdict
from typing import Any

from .time_range_filter import parse_time_window, utc_sort_key

INTENT_STEPS: dict[str, tuple[int, ...]] = {
    'detect_isolation': (3, 5),
    'check_lameness': (4, 6),
    'summarize_latest_observation': (1, 2, 3),
    'summarize_mission': (1, 2, 3, 4, 5, 7, 8),
    'show_observations_needing_review': (5,),
}
TOPIC_BY_INTENT = {
    'detect_isolation': 'isolation',
    'check_lameness': 'lameness',
    'summarize_latest_observation': 'latest_observation',
    'summarize_mission': 'mission_summary',
    'show_observations_needing_review': 'review_needed',
}

# Denials / uncertainty invalidate *positive* indications. Absence of positive
# text is unknown, not proof of absence. This is deliberately high-precision.
_NEGATION = re.compile(r"\b(?:no|not|none|cannot|can't|unable|unclear|unknown|without|insufficient|unreliable|undetermined|unconfirmed|notably absent)\b", re.I)
_ISOLATED_INDIVIDUAL = re.compile(
    r"\b(?:one|single|lone|individual|solitary)\s+(?:cow|animal|cattle|livestock)\b.{0,90}\b(?:separat\w*|isolat\w*|apart|away)\b"
    r"|\b(?:isolat\w*|separat\w*)\s+(?:(?:single|one|lone)\s+(?:cow|animal|cattle|livestock)|cow|animal)\b", re.I)
_LAMENESS = re.compile(r"\b(?:limp\w*|lameness|uneven gait|abnormal gait|favoring (?:one|a) leg)\b", re.I)
_REVIEW = re.compile(
    r"\b(?:requires? (?:review|follow[- ]up)|review (?:recommended|needed)|"
    r"follow[- ]up (?:recommended|required|needed)|possible (?:injury|entrapment|distress)|"
    r"animal (?:stuck|trapped|down)|unusual (?:movement|behaviou?r)|potential (?:concern|hazard))\b", re.I)


def model3_step_id(metadata: dict[str, Any]) -> int | None:
    """Also supports records already ingested before explicit step metadata."""
    step = metadata.get('model3_step_id')
    if isinstance(step, int) and 1 <= step <= 8:
        return step
    if not str(metadata.get('source_id', '')).startswith('source_model3_'):
        return None
    ref = metadata.get('source_ref')
    if metadata.get('source_kind') != 'observation' or not isinstance(ref, str):
        return None
    match = re.fullmatch(r'obs_model3_[0-9a-f]{24}_([1-8])', ref)
    return int(match.group(1)) if match else None


def is_model3(metadata: dict[str, Any]) -> bool:
    return str(metadata.get('source_id', '')).startswith('source_model3_')


def positive_clauses(text: str, pattern: re.Pattern[str]) -> bool:
    # Split at sentence and semicolon boundaries to keep unrelated disclaimers
    # from dominating affirmative descriptions, while never accepting a denial
    # in the same clause.
    return any(pattern.search(clause) and not _NEGATION.search(clause)
               for clause in re.split(r'[.;!?\n]+', text))


def selected_evidence(intent: str, step_texts: dict[int, str]) -> list[int]:
    """Step IDs with *explicit positive* evidence, not mere applicability."""
    if intent == 'detect_isolation':
        return [n for n in (3, 5) if positive_clauses(step_texts.get(n, ''), _ISOLATED_INDIVIDUAL)]
    if intent == 'check_lameness':
        return [4] if positive_clauses(step_texts.get(4, ''), _LAMENESS) else []
    if intent == 'show_observations_needing_review':
        return [5] if positive_clauses(step_texts.get(5, ''), _REVIEW) else []
    return []


_SPATIAL_LANGUAGE = re.compile(r'\b(?:group(?:s|ings)?|spatial|separat\w*|isolat\w*|cluster\w*|apart|herd)\b', re.I)
_CAUTION_LANGUAGE = re.compile(r'^(?:no\b|not\b|cannot\b|unknown\b|unclear\b|unable\b|\w+ cannot\b|\w+ may\b|\w+ might\b|(?:it|there|the image) (?:appears?|seems?)\b)', re.I)
_PRESENCE = re.compile(r'^Presence:\s*(Yes|No)\s+Count:\s*(\d+)(?:\s*[-–]\s*(\d+))?\.?$', re.I)


def _punctuate(text: str) -> str:
    return text if text.endswith(('.', '!', '?')) else text + '.'


def _original_presentation_text(step: int, body: str) -> str:
    """Create cautious display text. Stored evidence remains verbatim."""
    text = body.strip()
    if step in (3, 5):
        # Presentation only: the original Step evidence stays unchanged.
        # Do not weaken or remove existing negative/uncertainty safeguards.
        text = re.sub(
            r"\b(A single (?:livestock )?animal|One (?:livestock )?animal|A single cow|One cow) is present\b",
            r"\1 appears to be present", text, flags=re.I
        )
        text = re.sub(
            r"\bWith a single animal present\b",
            "With a single animal appearing to be present", text, flags=re.I
        )
    if step == 1:
        match = re.fullmatch(
            r'Presence:\s*(Yes|No)\s+Count:\s*(>\s*\d+|\d+\+|\d+(?:\s*[-–]\s*\d+)?)\.?',
            text, re.I
        )
        if match:
            presence = 'Yes' if match.group(1).lower() == 'yes' else 'No'
            amount = match.group(2).replace('-', '–').replace(' ', '')
            return f'Livestock visible: {presence}. Count range: {amount}.'
    if step == 2:
        # The presence statement is already carried by Step 1. Suppress its
        # duplicate *only* for the known two-sentence Model3 count template;
        # leave all nonstandard source descriptions intact.
        count_match = re.fullmatch(
            r'Livestock are visible\.\s*Estimated count:\s*(\d+)\.?', text, re.I
        )
        if count_match:
            return f'Estimated count: {count_match.group(1)}.'
    if step in (3, 5) and _SPATIAL_LANGUAGE.search(text):
        first = re.split(r'[.;!?]', text, maxsplit=1)[0].strip()
        if not _CAUTION_LANGUAGE.search(first) and not _NEGATION.search(first):
            if re.match(r'^Most cattle form\b', text, re.I):
                return _punctuate(re.sub(r'^Most cattle form\b', 'Most cattle appear to form', text, count=1, flags=re.I))
            if re.match(r'^Multiple separated livestock groupings are visible\b', text, re.I):
                return _punctuate(re.sub(r'^Multiple separated livestock groupings are visible\b',
                              'Multiple separated livestock groupings appear to be visible',
                              text, count=1, flags=re.I))
            return _punctuate('The image appears to suggest that ' + text[0].lower() + text[1:])
    return _punctuate(text)



def _qualify_description(text: str, step: int) -> str:
    text = text.strip()
    if not text:
        return ""

    first = text.split(";", 1)[0]

    if (
        _CAUTION_LANGUAGE.search(first)
        or _NEGATION.search(first)
        or re.search(
            r"\b(?:appear\w*|seem\w*|may|might|possible|"
            r"potential|uncertain|suggest\w*)\b",
            first, re.I
        )
    ):
        return _punctuate(text)

    replacements = (
        (r"^The cattle occupy\b",
         "The cattle appear to occupy"),
        (r"^The cattle form\b",
         "The cattle appear to form"),
        (r"^(\d+ animals) are spatially separated\b",
         r"\1 appear to be spatially separated"),
        (r"^One animal is spatially separated\b",
         "One animal appears to be spatially separated"),
        (r"^The environment includes\b",
         "The surroundings appear to include"),
        (r"^The surroundings include\b",
         "The surroundings appear to include"),
    )

    for pattern, wording in replacements:
        if re.search(pattern, text, re.I):
            return _punctuate(re.sub(
                pattern, wording, text,
                count=1, flags=re.I
            ))

    prefix = (
        "The model suggests that "
        if step == 4
        else "The image appears to suggest that "
    )

    body = text if text[:2].isupper() else (
        text[0].lower() + text[1:]
    )

    return _punctuate(prefix + body)


def presentation_text(step: int, body: str) -> str:
    """Scientific qualification of display text only."""
    if not body.strip():
        return ""

    # Preserve original structured facts and limitations.
    if step in (1, 6, 8):
        return _original_presentation_text(step, body)

    if step not in (2, 3, 4, 5, 7):
        return _original_presentation_text(step, body)

    text = _original_presentation_text(step, body)

    if step in (3, 5):
        # Refine the existing generic spatial wrapper.
        prefix = "The image appears to suggest that "
        if text.startswith(prefix):
            text = text[len(prefix):]
            text = text[0].upper() + text[1:]

    rendered = []

    for part in re.split(r'(?<=[.!?])\s+|\n+', text):
        part = part.strip()
        if not part:
            continue

        if step == 2 and re.fullmatch(
            r'Estimated count:\s*\d+\.?', part, re.I
        ):
            rendered.append(_punctuate(part))
        else:
            rendered.append(_qualify_description(part, step))

    result = " ".join(rendered)

    if step == 4 and re.search(
        r"\b(?:walk\w*|graz\w*|mov\w*|runn\w*|"
        r"lying|limp\w*|activity|gait)\b",
        body, re.I
    ):
        limitation = (
            "Movement and sustained behaviour cannot be "
            "reliably determined from a single image."
        )
        if limitation not in result:
            result += " " + limitation

    return result


def selected_steps(intent: str, step_texts: dict[int, str]) -> list[int]:
    """Always expose relevant observations, including uncertainty/negative findings."""
    mapped = INTENT_STEPS.get(intent, ())
    if intent == 'show_observations_needing_review':
        # Step 5 supplies the baseline. Only pull additional Steps 3/4/6/8
        # when they explicitly request follow-up; boilerplate isn't an alert.
        relevant = {5, *selected_evidence(intent, step_texts)}
        return [n for n in mapped if n in step_texts and n in relevant]
    return [n for n in mapped if n in step_texts]


def build_model3_matches(records: list[Any], request: dict[str, Any], max_results: int) -> tuple[list[dict[str, Any]], int]:
    intent = request['question']['intent']
    if intent not in INTENT_STEPS:
        return [], 0
    scope = request['scope']
    window = parse_time_window(request)
    refs = set(scope.get('context_payload_refs') or [])
    grouped: dict[str, list[Any]] = defaultdict(list)
    for record in records:
        m = record.metadata
        if not is_model3(m):
            continue
        if refs and m['context_payload_id'] not in refs:
            continue
        if scope.get('mission_id') and m.get('mission_id') != scope['mission_id']:
            continue
        if scope.get('session_id') and m.get('session_id') != scope['session_id']:
            continue
        if request.get('profile_id') and m.get('profile_id') != request['profile_id']:
            continue
        if window and not window.contains(m.get('observed_at', '')):
            continue
        grouped[m['context_payload_id']].append(record)
    candidates: list[tuple[str, str, dict[str, Any]]] = []
    for payload_id, items in grouped.items():
        by_step: dict[int, Any] = {}
        for record in sorted(items, key=lambda r: r.metadata.get('chunk_index', 0)):
            step = model3_step_id(record.metadata)
            if step is not None and step not in by_step:
                by_step[step] = record
        texts = {step: record.text for step, record in by_step.items()}
        selected = selected_steps(intent, texts)
        if not selected:
            continue
        m = items[0].metadata
        observed = m['observed_at']
        # The match text is traceable to the precise steps, not to the best
        # arbitrary semantic chunk. A 'match' here means relevant information;
        # positive Q1/Q2/Q5 findings are separate from retrieval matching.
        summary = ' '.join(presentation_text(n, texts[n]) for n in selected if n in texts)[:1000]
        if not summary:
            continue
        matched = [{
            'observation_id': by_step[n].metadata['source_ref'],
            'observation_type': 'livestock_step',
            'label': f'step_{n}', 'summary': texts[n][:500],
            'observed_at': observed, 'evidence_refs': [],
            'attributes': {'step_id': n,
                           **({'captured_at_local': by_step[n].metadata['uav_metadata']['captured_at_local']}
                              if isinstance(by_step[n].metadata.get('uav_metadata'), dict)
                              and by_step[n].metadata['uav_metadata'].get('captured_at_local') else {}),
                           **({'relative_altitude_m': by_step[n].metadata['uav_metadata']['relative_altitude_m']}
                              if isinstance(by_step[n].metadata.get('uav_metadata'), dict)
                              and type(by_step[n].metadata['uav_metadata'].get('relative_altitude_m')) in (int, float) else {}),
                           **({'capture_utc_offset': by_step[n].metadata['uav_metadata']['capture_utc_offset']}
                              if isinstance(by_step[n].metadata.get('uav_metadata'), dict)
                              and by_step[n].metadata['uav_metadata'].get('capture_utc_offset') else {})},
        } for n in selected if n in by_step]
        item = {
            'match_id': f'match_semantic_1_{payload_id}', 'rank': 1,
            'context_payload_id': payload_id,
            'context': {'mission_id': m.get('mission_id'), 'session_id': m.get('session_id')},
            'profile_id': m['profile_id'], 'observed_at': observed,
            'matched_topics': [TOPIC_BY_INTENT[intent]],
            'summary': {'text': summary, 'language': m['language']},
            'observation_matches': matched, 'related_events': [], 'evidence_refs': [],
            'source': {'source_id': m['source_id'], 'source_type': m.get('source_type', 'uav')},
            'location': m.get('location'),
        }
        candidates.append((observed, payload_id, item))
    # The latest observation / mission summary must be chronological, not
    # selected by cosine similarity to generic question text.
    candidates.sort(key=lambda item: (utc_sort_key(item[0]) if window else item[0], item[1]), reverse=True)
    if intent in ('summarize_latest_observation', 'detect_isolation', 'check_lameness'):
        # These questions concern the latest herd check, not stale conditions.
        candidates = candidates[:1]
    found = len(candidates)
    matches = [item for _, _, item in candidates[:max_results]]
    for rank, match in enumerate(matches, 1):
        match['rank'] = rank
        match['match_id'] = f'match_semantic_{rank}_{match["context_payload_id"]}'
    return matches, found
