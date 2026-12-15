from difflib import SequenceMatcher
import os
import re
from typing import Literal
from google import genai
from google.genai import types
from pydantic import BaseModel, Field


class ExtractedMedicine(BaseModel):
    medicine_query: str = Field(description="Brand name or active salt in standard English spelling")
    strength: str | None = Field(default=None, description="Dosage strength such as 650mg or 40mg")
    quantity: int = Field(default=1, ge=1, le=200, description="Requested quantity or strip count")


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


async def parse_prescription_text(prescription_text: str, language: str = "en") -> PrescriptionExtraction:
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY is not configured")

    lang_label = "Hindi (Devanagari script)" if language == "hi" else "English"
    client = genai.Client(api_key=api_key)
    response = await client.aio.models.generate_content(
        model=os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite"),
        contents=f"User language: {lang_label}\nUser input:\n{prescription_text}",
        config=types.GenerateContentConfig(
            system_instruction=(
                "You are a pharmacy search assistant for DawaDekho in India. "
                "Users may type or speak in English, Hindi, or Hinglish. "
                "1) If the user names medicines, brands, or salts (e.g. 'do patta dolo 650 aur pan 40'), "
                "set intent='medicine_list', normalize medicine_query to standard English spelling, extract quantity and strength, "
                "and write a 1-sentence confirmation in reply_in_user_language. "
                "2) If the user ONLY describes symptoms (e.g. fever, headache, bukhar, sar dard, khansi) without naming medicines, "
                "set intent='symptom_query', leave items=[], do NOT prescribe or recommend specific medicines, "
                "and write a brief, polite reply_in_user_language advising them to consult a doctor or licensed pharmacist "
                "and pointing them to the nearby verified pharmacies listed below."
            ),
            response_mime_type="application/json",
            response_schema=PrescriptionExtraction,
            temperature=0.1,
        ),
    )
    if response.parsed is not None:
        return response.parsed
    return PrescriptionExtraction.model_validate_json(response.text or "{}")
