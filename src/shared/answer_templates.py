"""Predefined farmer-answer templates kept separate from semantic retrieval."""

from __future__ import annotations

import json
import math
import re
from pathlib import Path
from typing import Any

from .model3_question_rules import presentation_text, selected_evidence, _qualify_description


DEFAULT_PALETTE_PATH = Path(__file__).resolve().parent / "data" / "question_palette.json"



def farmer_step_text(step: int, body: str) -> str:
    """Minor display-only qualification; leave evidence and codec unchanged."""
    text = presentation_text(step, body)

    if step not in range(3, 9) or not text:
        return text

    if step in (6, 8):
        text = ' '.join(
            _qualify_description(p.strip(), step)
            for p in re.split(
                r'(?<=[.!?])\s+|\n+', text
            )
            if p.strip()
        )

    text = re.sub(
        r'\b(?:The (?:AI )?model '
        r'(?:suggests|indicates|reports|predicts)(?: that)?|'
        r'The image appears to suggest that)\s+',
        'It appears that ',
        text,
        flags=re.I
    )

    def case_word(original, replacement):
        if original.isupper():
            return replacement.upper()
        return (
            replacement.capitalize()
            if original[0].isupper()
            else replacement
        )

    ambiguous = r'(?:sheep|swine|buffalo)'

    text = re.sub(
        r'\b((?:a|an|one|1|single|lone|solitary|individual)\s+)'
        + ambiguous + r'\b',
        lambda m: m[1] + 'animal',
        text,
        flags=re.I
    )

    text = re.sub(
        r'\b' + ambiguous
        + r'\b(?=\s+(?:is|was|has|appears|seems|'
          r'looks|stands|lies|grazes|walks)\b)',
        lambda m: case_word(m[0], 'animal'),
        text,
        flags=re.I
    )

    text = re.sub(
        r'\b((?:[2-9]|[1-9]\d+|two|three|four|five|'
        r'six|seven|eight|nine|ten|several|multiple|'
        r'many|few|most)\s+)'
        + ambiguous + r'\b',
        lambda m: m[1] + 'animals',
        text,
        flags=re.I
    )

    text = re.sub(
        r'\b' + ambiguous + r'\b',
        lambda m: case_word(m[0], 'livestock'),
        text,
        flags=re.I
    )

    text = re.sub(
        r'\b(?:cows|cattle|calves|bulls|heifers|steers|'
        r'ewes|rams|lambs|goats|horses|ponies|donkeys|'
        r'mules|pigs|hogs)\b',
        lambda m: case_word(m[0], 'animals'),
        text,
        flags=re.I
    )

    text = re.sub(
        r'\b(?:cow|calf|bull|heifer|steer|ewe|ram|'
        r'lamb|goat|horse|pony|donkey|mule|pig|hog)\b',
        lambda m: case_word(m[0], 'animal'),
        text,
        flags=re.I
    )

    return re.sub(
        r'\b([Aa]) animal\b',
        r'\1n animal',
        text
    )


class TemplateAnswerService:
    def __init__(self, palette_path: Path = DEFAULT_PALETTE_PATH) -> None:
        palette = json.loads(palette_path.read_text(encoding="utf-8"))
        self.questions_by_intent = {
            item["intent"]: item for item in palette["questions"]
        }

    def build(
        self, request: dict[str, Any], matches: list[dict[str, Any]]
    ) -> dict[str, Any]:
        palette_item = self.questions_by_intent.get(request["question"]["intent"])
        supporting_refs = [match["match_id"] for match in matches]
        if not palette_item:
            return {
                "mode": "none",
                "language": request["language"],
                "supporting_match_refs": supporting_refs,
                "reason": "answer_template_unavailable",
            }

        model3_matches = [m for m in matches if str(m.get('source', {}).get('source_id', '')).startswith('source_model3_')]
        if model3_matches:
            # Render an actual user-facing statement in the service. Existing
            # Node 3 renderer already supports service_generated, so no app
            # upgrade is needed and legacy template answers remain intact.
            return self._build_model3_answer(request, model3_matches)

        template = palette_item["answer_template"]
        if not matches:
            return {
                "mode": "template",
                "language": request["language"],
                "supporting_match_refs": [],
                "template": {
                    "template_id": template["no_match_template_id"],
                    "parameters": {},
                },
            }

        latest = matches[0]
        review_count = sum(
            "review_needed" in match.get("matched_topics", []) for match in matches
        )
        # Mission summaries aggregate distinct observations chronologically.
        # Do not label retrieval counts as animal/event counts.
        mission_summary = ' | '.join(
            f"{m['observed_at']}: {m['summary']['text']}" for m in matches
        )[:1800]
        values: dict[str, Any] = {
            "finding_count": len(matches),
            "latest_observed_at": latest["observed_at"],
            "latest_summary": latest["summary"]["text"],
            "observed_at": latest["observed_at"],
            "observation_summary": latest["summary"]["text"],
            "summary_text": mission_summary,
            "observation_count": len(matches),
            "review_needed_count": review_count,
            "review_summary": latest["summary"]["text"],
        }
        parameters = {key: values[key] for key in template["parameter_keys"]}
        return {
            "mode": "template",
            "language": request["language"],
            "supporting_match_refs": supporting_refs,
            "template": {
                "template_id": template["template_id"],
                "parameters": parameters,
            },
        }

    @staticmethod
    def _build_model3_answer(request: dict[str, Any], matches: list[dict[str, Any]]) -> dict[str, Any]:
        """Question-specific, evidence-grounded answers for Model 3 observations.

        A retrieval match is not evidence of disease, isolation, or an anomaly.
        The five-observation backend page is never represented as the full mission.
        """
        intent = request['question']['intent']

        def step_bodies(match):
            return {
                int(o['attributes']['step_id']): o['summary']
                for o in match.get('observation_matches', [])
                if isinstance(o, dict)
                and isinstance(o.get('attributes'), dict)
                and type(o['attributes'].get('step_id')) is int
                and isinstance(o.get('summary'), str)
            }

        def step_text(match, n):
            raw = step_bodies(match).get(n)
            return farmer_step_text(n, raw).strip() if raw else ''

        def joined(match, numbers):
            seen = set()
            lines = []
            for n in numbers:
                value = step_text(match, n)
                if value and value not in seen:
                    seen.add(value)
                    lines.append(value)
            return ' '.join(lines)

        def capture_fields(match):
            for item in match.get('observation_matches', []):
                attrs = item.get('attributes') or {}
                local = attrs.get('captured_at_local')
                if isinstance(local, str) and local:
                    return local, attrs.get('capture_utc_offset')
            return None, None

        def capture_stamp(match):
            local, offset = capture_fields(match)
            if local:
                label = f'camera local, UTC{offset}' if offset else 'camera local, UTC offset unverified'
                return f'{local} ({label})'
            # Never silently label a stored/inference timestamp as capture time.
            return f"{match['observed_at']} (stored; capture time unavailable)"

        def capture_annotation(match):
            local, offset = capture_fields(match)
            if not local:
                return ''
            label = f'camera local, UTC{offset}' if offset else 'camera local, UTC offset unverified'
            return f' Image capture time ({label}): {local}.'

        def location_annotation(match):
            loc = match.get('location')
            if not isinstance(loc, dict):
                return ''
            lat, lon = loc.get('latitude'), loc.get('longitude')
            if (type(lat) not in (float, int) or type(lon) not in (float, int)
                    or not (math.isfinite(lat) and math.isfinite(lon))
                    or abs(lat) > 90 or abs(lon) > 180):
                return ''
            label = f' UAV camera location: {lat:.6f}, {lon:.6f}'
            alt = loc.get('altitude_m')
            if type(alt) in (float, int) and math.isfinite(alt):
                label += f'; altitude {alt:.1f} m'
            for item in match.get('observation_matches', []):
                rel = (item.get('attributes') or {}).get('relative_altitude_m')
                if type(rel) in (float, int) and math.isfinite(rel):
                    label += f'; relative altitude {rel:.1f} m'
                    break
            return label + '.'

        def count_fields(match):
            body = step_bodies(match)
            first, second = body.get(1, ''), body.get(2, '')
            presence_match = re.search(r'\bPresence:\s*(Yes|No)\b', first, re.I)
            range_match = re.search(r'\bCount:\s*(>\s*\d+|\d+\+|\d+(?:\s*[-–]\s*\d+)?)\b', first)
            count_match = re.search(r'\bEstimated count:\s*(\d+)\b', second, re.I)
            presence = presence_match.group(1).capitalize() if presence_match else 'Not provided'
            count_range = range_match.group(1).replace('-', '–').replace(' ', '') if range_match else 'Not provided'
            estimate = count_match.group(1) if count_match else 'Not provided'
            return f'Livestock visible: {presence}. Count range: {count_range}. Estimated count: {estimate}.'

        def overview(match):
            grouping = step_text(match, 3) or 'Not provided.'
            return f'{count_fields(match)} Grouping: {grouping}'

        def detail(match):
            # Step 3 already appears in Grouping; do not repeat it.
            extras = joined(match, (4, 5, 7, 8))
            return f' Additional details: {extras}' if extras else ''

        def cautious_isolation(match):
            positive = selected_evidence('detect_isolation', step_bodies(match))
            note = ('A possible individual spatial separation is described. '
                    if positive else '')
            return (note + 'Individual isolation cannot be confirmed from this observation. '
                    'Separated groups alone do not establish isolation.')

        def cautious_lameness(match):
            positive = selected_evidence('check_lameness', step_bodies(match))
            note = ('A possible movement concern is described; this is not a diagnosis. '
                    if positive else '')
            return note + 'Lameness cannot be assessed reliably from the available observation.'

        latest = matches[0]
        stored_stamp = latest['observed_at']
        if intent == 'detect_isolation':
            text = f"{stored_stamp}: {joined(latest, (3, 5))} {cautious_isolation(latest)}"
        elif intent == 'check_lameness':
            text = f"{stored_stamp}: {joined(latest, (4, 6))} {cautious_lameness(latest)}"
        elif intent == 'summarize_latest_observation':
            text = (f"{stored_stamp}: {overview(latest)}"
                    f"{location_annotation(latest)}{capture_annotation(latest)}")
        elif intent == 'summarize_mission':
            quantity = len(matches)
            page_note = (' (this response page; additional observations may exist)'
                         if quantity > 1 else '')
            # One selected observation gets the full Q4 mapping. Multiple matches
            # get a bounded page overview using the latest observation only.
            prefix = f'{stored_stamp}: Mission observations retrieved: {quantity}{page_note}.'
            focus = ' Latest observation on this page:' if quantity > 1 else ''
            text = (f'{prefix}{focus} {overview(latest)}{detail(latest)}'
                    f'{location_annotation(latest)}{capture_annotation(latest)}')
        elif intent == 'show_observations_needing_review':
            positive = [m for m in matches
                        if selected_evidence('show_observations_needing_review', step_bodies(m))]
            chosen = positive[0] if positive else latest
            if positive:
                note = ('A possible concern warrants human verification. '
                        'The available imagery does not establish a diagnosis or confirmed anomaly.')
            else:
                note = ('No specific follow-up concern was explicitly identified in the available observations; '
                        'this is not confirmation that all animals are healthy.')
            text = f"{chosen['observed_at']}: {joined(chosen, (5,))} {note}"
        else:
            return {'mode': 'none', 'language': request['language'],
                    'supporting_match_refs': [], 'reason': 'answer_template_unavailable'}

        display = ' '.join(text.split())
        if len(display) > 2000:
            # Safe boundary marker: source matches still retain full detail.
            display = display[:1996].rstrip(' ,.;:|') + ' ...'
        return {
            'mode': 'service_generated',
            'language': request['language'],
            'supporting_match_refs': [m['match_id'] for m in matches],
            'text': display,
        }
