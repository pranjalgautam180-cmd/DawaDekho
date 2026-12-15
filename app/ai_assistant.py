import asyncio
from difflib import SequenceMatcher
import math
import os
import re
from typing import Literal
from google import genai
from google.genai import types
from pydantic import BaseModel, Field


class ExtractedMedicine(BaseModel):
    medicine_query: str = Field(description="Brand name or active salt in standard English spelling")
    strength: str | None = Field(default=None, description="Dosage strength such as 650mg or 40mg")
    explicit_strips: int | None = Field(
        default=None,
        ge=1,
        le=200,
        description="Explicit strip/pack/bottle count if stated (e.g. '2 strips', 'x3', 'do patta'). Leave null if only daily schedule and days are given.",
    )
    daily_doses: float | None = Field(
        default=None,
        ge=0.25,
        le=24,
        description="Total tablets/capsules per day from schedule: '1-0-1'->2, '1-1-1'->3, 'OD'/'1-0-0'/'0-0-1'->1, 'BD'/'twice daily'/'subah-sham'->2, 'TDS'->3. Leave null if not stated.",
    )
    duration_days: int | None = Field(
        default=None,
        ge=1,
        le=365,
        description="Treatment duration in days (e.g. '15 days'->15, '10 din'->10, '2 weeks'->14, '1 month'->30). Leave null if not stated.",
    )
    dosage_note: str | None = Field(
        default=None,
        description="Short schedule note if present, e.g. '1-0-1 × 15 days'",
    )
    quantity: int = Field(default=1, ge=1, le=200, description="Requested strip/pack quantity (defaults to 1)")


class PrescriptionExtraction(BaseModel):
    intent: Literal["medicine_list", "symptom_query"] = Field(
        default="medicine_list",
        description="Use medicine_list if medicines/brands/salts are named; use symptom_query if only symptoms are described.",
    )
    items: list[ExtractedMedicine] = Field(default_factory=list)
    summary: str = Field(default="", description="Short non-clinical summary")
    reply_in_user_language: str = Field(
        default="",
        description="Short helpful response in Hindi (Devanagari) if language is hi, otherwise English.",
    )


def is_gemini_configured() -> bool:
    return bool(os.getenv("GEMINI_API_KEY", "").strip())


def _normalize_ocr_text(text: str) -> str:
    cleaned = text.lower().strip()
    cleaned = re.sub(r"[^a-z0-9\s]", " ", cleaned)
    tokens = []
    for tok in cleaned.split():
        if re.search(r"[a-z]", tok):
            tok = tok.replace("0", "o").replace("1", "l").replace("5", "s")
        tokens.append(tok)
    return " ".join(tokens)


def _extract_numbers(text: str) -> set[str]:
    return set(re.findall(r"\d+", text))


def _token_fuzzy_score(q_tokens: list[str], target_tokens: list[str]) -> float:
    if not q_tokens or not target_tokens:
        return 0.0
    scores = []
    for qt in q_tokens:
        best = max(SequenceMatcher(None, qt, tt).ratio() for tt in target_tokens)
        scores.append(best)
    return sum(scores) / len(scores)


def score_medicine_match(query: str, brand_name: str, salt_name: str) -> float:
    q_norm = _normalize_ocr_text(query)
    b_norm = _normalize_ocr_text(brand_name)
    s_norm = _normalize_ocr_text(salt_name)
    if not q_norm:
        return 0.0

    q_tokens = q_norm.split()
    b_tokens = b_norm.split()
    s_tokens = s_norm.split()

    seq_score = max(
        SequenceMatcher(None, q_norm, b_norm).ratio(),
        SequenceMatcher(None, q_norm, s_norm).ratio(),
    )
    tok_score = max(
        _token_fuzzy_score(q_tokens, b_tokens),
        _token_fuzzy_score(q_tokens, s_tokens),
    )

    base_score = 0.55 * tok_score + 0.45 * seq_score
    prefix_bonus = 0.12 if (b_norm.startswith(q_norm) or s_norm.startswith(q_norm)) else 0.0
    substring_bonus = 0.08 if (q_norm in b_norm or q_norm in s_norm) else 0.0

    q_nums = _extract_numbers(query)
    t_nums = _extract_numbers(f"{brand_name} {salt_name}")
    strength_bonus = 0.12 if (q_nums and q_nums.issubset(t_nums)) else 0.0

    return round(min(1.0, base_score + prefix_bonus + substring_bonus + strength_bonus), 4)


_PATTERN_RE = re.compile(r"\b([0-3](?:\.5)?)-([0-3](?:\.5)?)-([0-3](?:\.5)?)(?:-([0-3](?:\.5)?))?\b", re.I)
_FREQ_RE = re.compile(
    r"\b(?:qid|four\s+times|tds|tid|thrice\s+daily|teen\s+baar|bd|bid|twice\s+daily|subah[\s-]+sham|do\s+baar|od|once\s+daily|once\s+a\s+day|hs|sos)\b",
    re.I,
)
_DUR_RE = re.compile(
    r"(?:for|x|\*)?\s*(\d{1,3})\s*(days?|din|dino|weeks?|hafte|hafta|months?|mahine|mahina)\b",
    re.I,
)
_STRIP_NUM_RE = re.compile(r"\b(\d{1,3})\s*(?:strips?|packs?|patta|patte|pattas|bottles?|tubes?|vials?)\b", re.I)
_STRIP_WORD_RE = re.compile(r"\b(ek|do|teen|char|paanch)\s*(?:patta|patte|pattas|strip|strips|pack|packs)\b", re.I)
_X_QTY_RE = re.compile(r"(?:x|\*)\s*(\d{1,2})\b", re.I)
_FORM_PREFIX_RE = re.compile(r"\b(?:tab|tablet|tablets|cap|capsule|capsules|syp|syrup|inj|injection|oint|ointment|drop|drops)\.?(?=\s|$)", re.I)
_HINDI_NUMS = {"ek": 1, "do": 2, "teen": 3, "char": 4, "paanch": 5}


def parse_schedule_from_text(text: str) -> tuple[float | None, int | None, str | None]:
    """Parses schedules like '1-0-1 x 15 days', 'BD for 10 days', or 'subah-sham 7 din'."""
    low = text.lower()
    daily_doses: float | None = None
    sched_label: str | None = None

    pattern_match = _PATTERN_RE.search(low)
    if pattern_match:
        parts = [float(g) for g in pattern_match.groups() if g is not None]
        total = sum(parts)
        if total > 0:
            daily_doses = total
            sched_label = pattern_match.group(0)
    elif re.search(r"\b(?:qid|four\s+times)\b", low):
        daily_doses, sched_label = 4.0, "QID"
    elif re.search(r"\b(?:tds|tid|thrice\s+daily|teen\s+baar)\b", low):
        daily_doses, sched_label = 3.0, "TDS"
    elif re.search(r"\b(?:bd|bid|twice\s+daily|subah[\s-]+sham|do\s+baar)\b", low):
        daily_doses, sched_label = 2.0, "BD"
    elif re.search(r"\b(?:od|once\s+daily|once\s+a\s+day|hs|sos)\b", low):
        daily_doses, sched_label = 1.0, "OD"

    duration_days: int | None = None
    dur_match = _DUR_RE.search(low)
    if dur_match:
        val = int(dur_match.group(1))
        unit = dur_match.group(2)
        if unit.startswith(("week", "haft")):
            duration_days = val * 7
        elif unit.startswith(("month", "mahin")):
            duration_days = val * 30
        else:
            duration_days = val

    return daily_doses, duration_days, sched_label


def fallback_extract_medicines(raw_text: str) -> list[ExtractedMedicine]:
    """Offline fallback parser that extracts clean medicine queries, strip counts, and dosage schedules."""
    normalized_lines = re.sub(r"\s+(?:and|aur|\u0914\u0930|&)\s+", "\n", raw_text, flags=re.I)
    items: list[ExtractedMedicine] = []

    for raw_line in normalized_lines.replace(",", "\n").replace(";", "\n").splitlines():
        line = " ".join(raw_line.strip().lstrip("-*0123456789. ").split())
        if len(line) < 2:
            continue

        daily_doses, duration_days, sched_label = parse_schedule_from_text(line)

        cleaned = _PATTERN_RE.sub(" ", line)
        cleaned = _FREQ_RE.sub(" ", cleaned)
        cleaned = _DUR_RE.sub(" ", cleaned)

        explicit_strips: int | None = None
        m_strip = _STRIP_NUM_RE.search(cleaned)
        if m_strip:
            explicit_strips = max(1, min(200, int(m_strip.group(1))))
            cleaned = _STRIP_NUM_RE.sub(" ", cleaned)
        else:
            m_word = _STRIP_WORD_RE.search(cleaned)
            if m_word:
                explicit_strips = _HINDI_NUMS.get(m_word.group(1).lower(), 1)
                cleaned = _STRIP_WORD_RE.sub(" ", cleaned)
            else:
                m_x = _X_QTY_RE.search(cleaned)
                if m_x:
                    explicit_strips = max(1, min(200, int(m_x.group(1))))
                    cleaned = _X_QTY_RE.sub(" ", cleaned)

        cleaned = _FORM_PREFIX_RE.sub(" ", cleaned)
        cleaned = " ".join(cleaned.split()).strip(" -:,.")
        if len(cleaned) < 2:
            cleaned = line

        items.append(
            ExtractedMedicine(
                medicine_query=cleaned,
                strength=None,
                explicit_strips=explicit_strips,
                daily_doses=daily_doses,
                duration_days=duration_days,
                dosage_note=sched_label,
                quantity=explicit_strips or 1,
            )
        )

    return items[:10]


def apply_dosage_strip_math(
    item: ExtractedMedicine,
    pack_size: float | int | None,
    unit_type: str | None = None,
) -> ExtractedMedicine:
    """Computes required strip/pack quantity from daily_doses * duration_days / pack_size."""
    if item.explicit_strips is not None and item.explicit_strips >= 1:
        item.quantity = item.explicit_strips
        return item

    daily = item.daily_doses
    days = item.duration_days
    sched_label = item.dosage_note

    if daily is None or days is None:
        fb_daily, fb_days, fb_label = parse_schedule_from_text(item.medicine_query)
        daily = daily if daily is not None else fb_daily
        days = days if days is not None else fb_days
        sched_label = sched_label or fb_label

    if not daily or not days or daily <= 0 or days <= 0:
        return item

    non_strip_units = {"ml", "gm", "g", "bottle", "tube", "vial", "inhaler", "drop", "drops"}
    u_norm = (unit_type or "tab").strip().lower()
    p_size = float(pack_size or 0)

    if p_size < 2 or u_norm in non_strip_units:
        return item

    total_units = math.ceil(daily * days)
    strips = max(1, min(200, math.ceil(total_units / p_size)))
    item.daily_doses = daily
    item.duration_days = days
    item.quantity = strips

    daily_str = f"{int(daily)}/day" if float(daily).is_integer() else f"{daily}/day"
    pack_str = int(p_size) if p_size.is_integer() else p_size
    prefix = sched_label if sched_label and "\u00d7" not in sched_label else daily_str
    item.dosage_note = f"{prefix} \u00d7 {days}d = {total_units} {u_norm} \u2192 {strips} pack{'s' if strips > 1 else ''} of {pack_str}"
    return item


async def parse_prescription_text(prescription_text: str, language: str = "en") -> PrescriptionExtraction:
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY is not configured")

    lang_label = "Hindi (Devanagari script)" if language == "hi" else "English"
    client = genai.Client(api_key=api_key)
    model_name = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")
    config = types.GenerateContentConfig(
        system_instruction=(
            "You are a pharmacy search assistant for DawaDekho in India. "
            "Users may type or speak in English, Hindi, or Hinglish. "
            "1) If the user names medicines, brands, or salts (e.g. 'do patta dolo 650 aur pan 40' or 'Tab Glycomet SR 500 1-0-1 for 15 days'), "
            "set intent='medicine_list', normalize medicine_query to standard English spelling (excluding schedule/days from medicine_query), "
            "and extract strength, explicit_strips (only if strip/pack count is directly stated), "
            "daily_doses (e.g. '1-0-1'->2, '1-1-1'->3, 'OD'->1, 'BD'/'subah-sham'->2), duration_days (e.g. '15 days'->15, '10 din'->10, '1 month'->30), "
            "and dosage_note (e.g. '1-0-1 \u00d7 15 days'). Write a 1-sentence confirmation in reply_in_user_language. "
            "2) If the user ONLY describes symptoms (e.g. fever, headache, bukhar, sar dard, khansi) without naming medicines, "
            "set intent='symptom_query', leave items=[], do NOT prescribe or recommend specific medicines, "
            "and write a brief, polite reply_in_user_language advising them to consult a doctor or licensed pharmacist "
            "and pointing them to the nearby verified pharmacies listed below."
        ),
        response_mime_type="application/json",
        response_schema=PrescriptionExtraction,
        temperature=0.1,
    )

    last_exc: Exception | None = None
    for attempt in range(2):
        try:
            response = await client.aio.models.generate_content(
                model=model_name,
                contents=f"User language: {lang_label}\nUser input:\n{prescription_text}",
                config=config,
            )
            if response.parsed is not None:
                return response.parsed
            return PrescriptionExtraction.model_validate_json(response.text or "{}")
        except Exception as exc:
            last_exc = exc
            if attempt == 0 and ("503" in str(exc) or "UNAVAILABLE" in str(exc).upper()):
                await asyncio.sleep(0.6)
                continue
            raise
    raise last_exc or RuntimeError("Gemini request failed")
