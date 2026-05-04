"""
╔══════════════════════════════════════════════════════════════╗
║   QUIZBOT — AI question generation                           ║
║                                                              ║
║   Reads a PDF / TXT and asks an LLM to produce MCQs in the   ║
║   exact .txt format the bot already understands:             ║
║                                                              ║
║       Question text?                                         ║
║       Option A                                               ║
║       Option B ✅                                            ║
║       Option C                                               ║
║       Option D                                               ║
║       Ex: Optional explanation                               ║
║                                                              ║
║   Provider order:                                            ║
║     1. The user's own Gemini API key (set via /gemini ...)   ║
║     2. Sandeep's free public copilot API                     ║
║     3. Pollinations free OpenAI-compatible API               ║
║                                                              ║
║   No bot-side API key is required for the default path.      ║
╚══════════════════════════════════════════════════════════════╝
"""

from __future__ import annotations

import asyncio
import base64
import json
import mimetypes
import os
import re
import urllib.parse
from typing import List, Optional, Tuple

import aiohttp

CHECK = "\u2705"

SANDEEP_URL = "https://copilotbysandeep.replit.app/chat"
SANDEEP_MAX_CHARS = int(os.getenv("AI_QUIZ_SANDEEP_MAX_CHARS", "6000"))
USER_GEMINI_MAX_CHARS = int(os.getenv("AI_QUIZ_GEMINI_MAX_CHARS", "120000"))
USER_GEMINI_MODEL = os.getenv("AI_QUIZ_USER_GEMINI_MODEL", "gemini-2.5-flash")
MAX_QUESTIONS = int(os.getenv("AI_QUIZ_MAX_QUESTIONS", "100"))

# Per-call cap for user-Gemini path: above this we split the request into
# multiple batches so each individual call fits the model's output budget.
GEMINI_BATCH_SIZE = int(os.getenv("AI_QUIZ_GEMINI_BATCH", "25"))
GEMINI_RETRIES = int(os.getenv("AI_QUIZ_GEMINI_RETRIES", "3"))

# When the primary model is overloaded, we transparently try these alternates
# in order. All of them are free-tier-friendly Gemini models.
GEMINI_FALLBACK_MODELS = [
    m.strip() for m in os.getenv(
        "AI_QUIZ_GEMINI_FALLBACK_MODELS",
        "gemini-2.0-flash,gemini-2.5-flash-lite,gemini-flash-latest",
    ).split(",") if m.strip()
]

# Sandeep retry config (handles transient 5xx / network blips).
SANDEEP_RETRIES = int(os.getenv("AI_QUIZ_SANDEEP_RETRIES", "3"))

# Pollinations free OpenAI-compatible API (no key needed).
POLLINATIONS_URL = "https://text.pollinations.ai/openai"
POLLINATIONS_MODEL = os.getenv("AI_QUIZ_POLLINATIONS_MODEL", "openai")
POLLINATIONS_MAX_CHARS = int(os.getenv("AI_QUIZ_POLLINATIONS_MAX_CHARS", "20000"))
POLLINATIONS_RETRIES = int(os.getenv("AI_QUIZ_POLLINATIONS_RETRIES", "3"))

# Tried in order if the primary Pollinations model returns garbage / unparseable
# output. Free public models — order matters (best general first).
POLLINATIONS_FALLBACK_MODELS = [
    m.strip() for m in os.getenv(
        "AI_QUIZ_POLLINATIONS_FALLBACK_MODELS",
        "openai-large,openai-fast,mistral",
    ).split(",") if m.strip()
]


# ── Source text loaders ────────────────────────────────────────
def extract_text_from_pdf(file_path: str, max_chars: int) -> str:
    try:
        from pypdf import PdfReader
    except Exception as e:
        raise RuntimeError(f"pypdf not installed: {e}")

    reader = PdfReader(file_path)
    chunks: List[str] = []
    for page in reader.pages:
        try:
            t = page.extract_text() or ""
        except Exception:
            t = ""
        if t.strip():
            chunks.append(t)
    text = "\n".join(chunks)
    if len(text) > max_chars:
        text = text[:max_chars]
    return text


def read_text_file(file_path: str, max_chars: int) -> str:
    with open(file_path, "r", encoding="utf-8", errors="ignore") as f:
        text = f.read()
    if len(text) > max_chars:
        text = text[:max_chars]
    return text


IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif")

# When a PDF has no extractable text (scanned/image-based), we rasterize each
# page to a PNG and OCR it via the same vision providers. These caps prevent
# huge PDFs from blowing the AI provider context.
PDF_OCR_MAX_PAGES = int(os.getenv("AI_QUIZ_PDF_OCR_MAX_PAGES", "10"))
PDF_OCR_DPI = int(os.getenv("AI_QUIZ_PDF_OCR_DPI", "180"))


def is_image_file(file_path: str) -> bool:
    return file_path.lower().endswith(IMAGE_EXTS)


def _load_source(file_path: str, max_chars: int) -> str:
    if file_path.lower().endswith(".pdf"):
        return extract_text_from_pdf(file_path, max_chars)
    return read_text_file(file_path, max_chars)


def _rasterize_pdf_pages(file_path: str, max_pages: int, dpi: int) -> List[str]:
    """Render the first `max_pages` pages of a PDF to PNG files on disk.
    Returns a list of file paths (caller is responsible for cleanup)."""
    import fitz  # PyMuPDF

    out_paths: List[str] = []
    doc = fitz.open(file_path)
    try:
        n = min(len(doc), max_pages)
        # 72 DPI is the PDF native unit; matrix scales accordingly.
        zoom = dpi / 72.0
        mat = fitz.Matrix(zoom, zoom)
        base = os.path.splitext(file_path)[0]
        for i in range(n):
            page = doc.load_page(i)
            pix = page.get_pixmap(matrix=mat, alpha=False)
            out = f"{base}.page{i + 1}.png"
            pix.save(out)
            out_paths.append(out)
    finally:
        doc.close()
    return out_paths


async def _ocr_pdf_pages_via_vision(
    file_path: str,
    user_gemini_api_key: Optional[str],
    max_pages: int = PDF_OCR_MAX_PAGES,
    dpi: int = PDF_OCR_DPI,
) -> Tuple[str, str]:
    """Rasterize PDF pages and OCR each via the vision provider chain.
    Returns (joined_text, provider_label)."""
    page_paths = await asyncio.to_thread(
        _rasterize_pdf_pages, file_path, max_pages, dpi
    )
    if not page_paths:
        raise RuntimeError("PDF has no pages to OCR")

    try:
        chunks: List[str] = []
        provider_used: str = ""
        for idx, p in enumerate(page_paths, start=1):
            print(f"[ai_quiz] OCR PDF page {idx}/{len(page_paths)}")
            text, provider = await extract_text_from_image(
                p, user_gemini_api_key=user_gemini_api_key
            )
            if text.strip():
                chunks.append(text.strip())
            provider_used = provider  # last successful provider wins as label
        joined = "\n\n".join(chunks).strip()
        if not joined:
            raise RuntimeError("Vision OCR returned no text from any PDF page")
        label = f"{provider_used} (PDF OCR, {len(page_paths)} pages)"
        return joined, label
    finally:
        for p in page_paths:
            try:
                os.remove(p)
            except Exception:
                pass


# ── Vision OCR — extract text from an image via AI ─────────────
_OCR_PROMPT = (
    "You are an OCR + transcription engine. Extract ALL readable text from this "
    "image — questions, paragraphs, notes, equations, lists, captions, etc. "
    "Preserve the original language (Hindi/English/etc). Return ONLY the raw "
    "extracted text, no commentary, no markdown, no headings."
)


def _read_image_b64(file_path: str) -> Tuple[str, str]:
    mime, _ = mimetypes.guess_type(file_path)
    if not mime or not mime.startswith("image/"):
        ext = os.path.splitext(file_path)[1].lower().lstrip(".")
        mime = f"image/{ext or 'jpeg'}"
    with open(file_path, "rb") as f:
        data = f.read()
    return mime, base64.b64encode(data).decode("ascii")


def _gemini_ocr_once(file_path: str, api_key: str, model: str) -> str:
    from google import genai
    from google.genai import types

    client = genai.Client(api_key=api_key)
    mime, _b64 = _read_image_b64(file_path)
    with open(file_path, "rb") as f:
        img_bytes = f.read()
    response = client.models.generate_content(
        model=model,
        contents=[
            _OCR_PROMPT,
            types.Part.from_bytes(data=img_bytes, mime_type=mime),
        ],
        config=types.GenerateContentConfig(
            max_output_tokens=8192,
            temperature=0.1,
        ),
    )
    return (response.text or "").strip()


async def _ocr_via_user_gemini(file_path: str, api_key: str) -> str:
    last_err: Optional[BaseException] = None
    for model in [USER_GEMINI_MODEL] + [
        m for m in GEMINI_FALLBACK_MODELS if m != USER_GEMINI_MODEL
    ]:
        for attempt in range(1, GEMINI_RETRIES + 1):
            try:
                text = await asyncio.to_thread(
                    _gemini_ocr_once, file_path, api_key, model
                )
                if text.strip():
                    return text
                raise RuntimeError("Gemini vision returned empty text")
            except Exception as e:
                last_err = e
                if not _is_transient_gemini_error(e):
                    raise
                if attempt < GEMINI_RETRIES:
                    await asyncio.sleep(2 ** attempt)
                else:
                    break
    assert last_err is not None
    raise last_err


async def _ocr_via_pollinations(file_path: str) -> str:
    """Free vision OCR via Pollinations (OpenAI-compatible vision)."""
    mime, b64 = _read_image_b64(file_path)
    body = {
        "model": POLLINATIONS_MODEL,
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": _OCR_PROMPT},
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:{mime};base64,{b64}"},
                    },
                ],
            }
        ],
    }
    timeout = aiohttp.ClientTimeout(total=180)
    last_err: Optional[BaseException] = None
    for attempt in range(1, POLLINATIONS_RETRIES + 1):
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.post(POLLINATIONS_URL, json=body) as resp:
                    if resp.status != 200:
                        raise RuntimeError(f"Pollinations vision HTTP {resp.status}")
                    data = await resp.json(content_type=None)
            content = data["choices"][0]["message"]["content"]
            if not (content or "").strip():
                raise RuntimeError("Pollinations vision returned empty text")
            return content.strip()
        except (aiohttp.ClientError, asyncio.TimeoutError, RuntimeError, KeyError, IndexError, TypeError) as e:
            last_err = e
            if attempt >= POLLINATIONS_RETRIES:
                raise
            await asyncio.sleep(2 ** attempt)
    assert last_err is not None
    raise last_err


async def extract_text_from_image(
    file_path: str,
    user_gemini_api_key: Optional[str] = None,
) -> Tuple[str, str]:
    """OCR an image into raw text. Returns (text, provider_used).

    Provider chain:
      1. User's Gemini key (vision) — if provided
      2. Pollinations vision (free, no key)
    """
    failures: List[str] = []
    last_err: Optional[BaseException] = None

    if user_gemini_api_key:
        try:
            print("[ai_quiz] OCR via user's Gemini key")
            text = await _ocr_via_user_gemini(file_path, user_gemini_api_key)
            if text.strip():
                return text, "your Gemini key (vision)"
        except Exception as e:
            last_err = e
            failures.append("your Gemini key")
            print(f"[ai_quiz] Gemini OCR failed: {str(e)[:160]}")

    try:
        print("[ai_quiz] OCR via Pollinations vision (free)")
        text = await _ocr_via_pollinations(file_path)
        if text.strip():
            label = "Pollinations vision (free)"
            if failures:
                label += f" (after {', '.join(failures)} failed)"
            return text, label
    except Exception as e:
        last_err = e
        print(f"[ai_quiz] Pollinations OCR failed: {str(e)[:160]}")

    msg = "Couldn't read text from this image."
    if last_err:
        msg += f" Last error: {str(last_err)[:160]}"
    raise RuntimeError(msg)


# ── JSON parsing helpers ───────────────────────────────────────
def _strip_code_fence(s: str) -> str:
    s = s.strip()
    if s.startswith("```"):
        s = re.sub(r"^```(?:json)?\s*", "", s)
        s = re.sub(r"\s*```$", "", s)
    return s.strip()


def _try_parse_json(s: str):
    """Try several strategies to extract a parseable JSON value from `s`.
    Returns the parsed value or None."""
    s = s.strip()
    if not s:
        return None

    # 1. Direct parse
    try:
        return json.loads(s)
    except Exception:
        pass

    # 2. Find the largest balanced {...} or [...] block
    for opener, closer in (("{", "}"), ("[", "]")):
        start = s.find(opener)
        if start < 0:
            continue
        # Try shrinking from the end until it parses
        end = s.rfind(closer)
        while end > start:
            candidate = s[start:end + 1]
            try:
                return json.loads(candidate)
            except Exception:
                end = s.rfind(closer, start, end)

    # 3. Walk the string and try every balanced-bracket window
    for opener, closer in (("{", "}"), ("[", "]")):
        depth = 0
        start = -1
        for i, ch in enumerate(s):
            if ch == opener:
                if depth == 0:
                    start = i
                depth += 1
            elif ch == closer and depth > 0:
                depth -= 1
                if depth == 0 and start >= 0:
                    candidate = s[start:i + 1]
                    try:
                        return json.loads(candidate)
                    except Exception:
                        pass
                    start = -1
    return None


_CORRECT_FIELD_NAMES = (
    "correct_index", "correctIndex", "answer_index", "answerIndex",
    "correct", "answer", "correct_answer", "correctAnswer",
)


def _coerce_correct_index(q: dict, opts: List[str]) -> Optional[int]:
    """Many models produce 'answer': 'B' or 'correct': 2 — normalize to int 0..3."""
    for key in _CORRECT_FIELD_NAMES:
        if key not in q:
            continue
        v = q[key]
        if isinstance(v, bool):
            continue
        if isinstance(v, int) and 0 <= v < 4:
            return v
        if isinstance(v, int) and 1 <= v <= 4:
            return v - 1  # 1-based
        if isinstance(v, str):
            vs = v.strip()
            if vs.isdigit():
                n = int(vs)
                if 0 <= n < 4:
                    return n
                if 1 <= n <= 4:
                    return n - 1
            # Letter form: A/B/C/D or a/b/c/d, possibly with ')' or '.'
            letter = vs[0].upper() if vs else ""
            if letter in "ABCD":
                return ord(letter) - ord("A")
            # Full-text match against options
            for idx, o in enumerate(opts):
                if o.strip().lower() == vs.lower():
                    return idx
    return None


def _parse_questions_json(raw: str) -> List[dict]:
    cleaned = _strip_code_fence(raw)
    data = _try_parse_json(cleaned)
    if data is None:
        raise ValueError("AI response was not valid JSON")

    # Accept either {"questions": [...]} or a bare list of question dicts.
    if isinstance(data, dict):
        questions = data.get("questions") or data.get("mcqs") or data.get("data")
        if not isinstance(questions, list):
            # Maybe the dict itself is one question
            questions = [data]
    elif isinstance(data, list):
        questions = data
    else:
        raise ValueError("AI response missing 'questions' list")

    cleaned_qs: List[dict] = []
    for q in questions:
        if not isinstance(q, dict):
            continue
        text = (q.get("question") or q.get("q") or q.get("text") or "").strip()
        opts = q.get("options") or q.get("choices") or q.get("opts") or []
        expl = (q.get("explanation") or q.get("explain") or q.get("ex") or "").strip()

        if not text or not isinstance(opts, list) or len(opts) != 4:
            continue
        opts = [str(o).strip() for o in opts]
        # Strip leading "A) ", "1. ", "(a) " etc. that some models add anyway
        opts = [re.sub(r"^\s*[\(\[]?[A-Da-d1-4][\)\].\:\-]\s*", "", o).strip() for o in opts]
        if not all(opts):
            continue

        ci = _coerce_correct_index(q, opts)
        if ci is None:
            continue

        cleaned_qs.append(
            {
                "question": text,
                "options": opts,
                "correct_index": ci,
                "explanation": expl,
            }
        )
    return cleaned_qs


# ── Plain-text MCQ parser (fallback when JSON keeps failing) ───
def _parse_plain_text_mcqs(raw: str) -> List[dict]:
    """Parse the bot's native plain-text MCQ block format:

        Question text?
        Option A
        Option B ✅
        Option C
        Option D
        Ex: Optional explanation

    Blocks are separated by blank lines.
    """
    blocks = re.split(r"\n\s*\n+", raw.strip())
    out: List[dict] = []
    for block in blocks:
        lines = [ln.strip() for ln in block.splitlines() if ln.strip()]
        if len(lines) < 5:
            continue

        question = lines[0]
        # Strip any "Q1.", "1)", "Q." prefix
        question = re.sub(r"^(Q\s*\d*[\.\:\)]?|^\d+[\.\:\)])\s*", "", question).strip()

        option_lines = lines[1:5]
        explanation = ""
        for extra in lines[5:]:
            if re.match(r"^(ex|explanation|expl)[\s\:\-]+", extra, re.IGNORECASE):
                explanation = re.sub(r"^(ex|explanation|expl)[\s\:\-]+", "", extra, flags=re.IGNORECASE).strip()
                break

        opts: List[str] = []
        correct_idx: Optional[int] = None
        for idx, ln in enumerate(option_lines):
            # Detect the correct option (marked with ✅, ✓, *, [correct], (correct))
            is_correct = bool(re.search(r"(✅|✔|✓|\*|\[correct\]|\(correct\))", ln, re.IGNORECASE))
            cleaned = re.sub(r"(✅|✔|✓|\*|\[correct\]|\(correct\))", "", ln, flags=re.IGNORECASE)
            cleaned = re.sub(r"^\s*[\(\[]?[A-Da-d1-4][\)\].\:\-]\s*", "", cleaned).strip()
            if not cleaned:
                continue
            opts.append(cleaned)
            if is_correct and correct_idx is None:
                correct_idx = idx

        if len(opts) != 4 or correct_idx is None:
            continue

        out.append({
            "question": question,
            "options": opts,
            "correct_index": correct_idx,
            "explanation": explanation,
        })
    return out


# ── Prompt template (shared by both providers) ─────────────────
def _build_prompt(text: str, num_questions: int, difficulty: str) -> str:
    return (
        f"You are an expert exam-question writer. Read the source material below "
        f"and generate {num_questions} high-quality multiple-choice questions "
        f"(MCQs) STRICTLY based on it.\n\n"
        f"Rules:\n"
        f"- Each question must have EXACTLY 4 options.\n"
        f"- Exactly ONE option is correct.\n"
        f"- Question text ≤ 280 chars; each option ≤ 90 chars; "
        f"explanation ≤ 180 chars.\n"
        f"- No letter prefixes like 'A)', '1.', '(a)' — just plain option text.\n"
        f"- No markdown / bold / italics / surrounding quotes.\n"
        f"- Use the same language as the source (Hindi/English/etc).\n"
        f"- Difficulty: {difficulty}.\n\n"
        f"Return ONLY this JSON (no prose, no code fences):\n"
        f'{{"questions":[{{"question":"...","options":["o1","o2","o3","o4"],'
        f'"correct_index":0,"explanation":"..."}}]}}\n\n'
        f"Source material:\n<SRC>\n{text}\n</SRC>"
    )


# ── Provider 1: Sandeep public copilot API (default) ───────────
async def _sandeep_call_once(prompt: str) -> List[dict]:
    params = urllib.parse.urlencode({"text": prompt})
    url = f"{SANDEEP_URL}?{params}"

    timeout = aiohttp.ClientTimeout(total=90)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.get(url) as resp:
            if resp.status != 200:
                raise RuntimeError(f"Sandeep API HTTP {resp.status}")
            payload = await resp.json(content_type=None)

    if not isinstance(payload, dict) or not payload.get("status"):
        raise RuntimeError("Sandeep API returned status=false")
    inner = payload.get("text") or ""
    if not inner.strip():
        raise RuntimeError("Sandeep API returned empty text")
    return _parse_questions_json(inner)


async def _sandeep_call_once_with_prompt(prompt: str) -> str:
    """Single Sandeep request → returns the raw inner text string."""
    params = urllib.parse.urlencode({"text": prompt})
    url = f"{SANDEEP_URL}?{params}"
    timeout = aiohttp.ClientTimeout(total=90)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.get(url) as resp:
            if resp.status != 200:
                raise RuntimeError(f"Sandeep API HTTP {resp.status}")
            payload = await resp.json(content_type=None)
    if not isinstance(payload, dict) or not payload.get("status"):
        raise RuntimeError("Sandeep API returned status=false")
    inner = payload.get("text") or ""
    if not inner.strip():
        raise RuntimeError("Sandeep API returned empty text")
    return inner


async def _generate_via_sandeep(
    text: str, num_questions: int, difficulty: str
) -> List[dict]:
    """Sandeep call with retries; tries JSON first, then plain-text MCQ
    fallback if JSON parsing keeps failing."""
    prompt_json = _build_prompt(text, num_questions, difficulty)
    last_err: Optional[BaseException] = None

    # Phase 1 — JSON
    for attempt in range(1, SANDEEP_RETRIES + 1):
        try:
            inner = await _sandeep_call_once_with_prompt(prompt_json)
            try:
                parsed = _parse_questions_json(inner)
                if parsed:
                    return parsed
            except ValueError as pe:
                print(
                    f"[ai_quiz] Sandeep JSON parse failed "
                    f"(attempt {attempt}/{SANDEEP_RETRIES}): {str(pe)[:120]} — "
                    f"first 200 chars: {inner[:200]!r}"
                )
                if attempt < SANDEEP_RETRIES:
                    await asyncio.sleep(2 ** attempt)
                    continue
                break
            if attempt < SANDEEP_RETRIES:
                await asyncio.sleep(2 ** attempt)
                continue
            break
        except (aiohttp.ClientError, asyncio.TimeoutError, RuntimeError) as e:
            last_err = e
            transient = (
                isinstance(e, (aiohttp.ClientError, asyncio.TimeoutError))
                or any(tok in str(e) for tok in ("502", "503", "504", "timeout"))
            )
            err_msg = str(e)[:160]
            print(
                f"[ai_quiz] Sandeep error "
                f"(attempt {attempt}/{SANDEEP_RETRIES}): {err_msg}"
            )
            if attempt >= SANDEEP_RETRIES or not transient:
                break
            await asyncio.sleep(2 ** attempt)

    # Phase 2 — plain-text MCQ
    print("[ai_quiz] Sandeep JSON failed — trying plain-text MCQ fallback")
    prompt_plain = _build_plain_prompt(text, num_questions, difficulty)
    for attempt in range(1, SANDEEP_RETRIES + 1):
        try:
            inner = await _sandeep_call_once_with_prompt(prompt_plain)
            parsed = _parse_plain_text_mcqs(inner)
            if parsed:
                print(f"[ai_quiz] Sandeep plain-text fallback yielded {len(parsed)} questions")
                return parsed
            if attempt < SANDEEP_RETRIES:
                await asyncio.sleep(2 ** attempt)
                continue
            break
        except (aiohttp.ClientError, asyncio.TimeoutError, RuntimeError) as e:
            last_err = e
            transient = (
                isinstance(e, (aiohttp.ClientError, asyncio.TimeoutError))
                or any(tok in str(e) for tok in ("502", "503", "504", "timeout"))
            )
            if attempt >= SANDEEP_RETRIES or not transient:
                break
            await asyncio.sleep(2 ** attempt)

    if last_err:
        raise last_err
    raise RuntimeError("Sandeep returned no parseable questions in JSON or plain-text mode")


# ── Provider 1b: Pollinations free OpenAI-compatible API ──────
async def _pollinations_raw_call(prompt: str, model: str) -> str:
    """Single Pollinations request → returns the raw content string."""
    body = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
    }
    timeout = aiohttp.ClientTimeout(total=120)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.post(POLLINATIONS_URL, json=body) as resp:
            if resp.status != 200:
                raise RuntimeError(f"Pollinations API HTTP {resp.status}")
            data = await resp.json(content_type=None)
    try:
        content = data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError):
        raise RuntimeError("Pollinations returned unexpected payload shape")
    if not (content or "").strip():
        raise RuntimeError("Pollinations returned empty content")
    return content


def _build_plain_prompt(text: str, num_questions: int, difficulty: str) -> str:
    """Same task as _build_prompt but ask for the bot's native plain-text
    MCQ format instead of JSON. Used as a final fallback when models
    refuse to produce parseable JSON."""
    return (
        f"You are an expert exam-question writer. Generate {num_questions} "
        f"high-quality MCQs STRICTLY based on the source material below.\n\n"
        f"Output format — EXACTLY this, no JSON, no markdown, no numbering:\n"
        f"<question text>\n"
        f"<option 1>\n"
        f"<option 2> ✅\n"
        f"<option 3>\n"
        f"<option 4>\n"
        f"Ex: <short explanation>\n\n"
        f"Rules:\n"
        f"- Mark the ONE correct option by adding a single ✅ at the end.\n"
        f"- Each question must have EXACTLY 4 options.\n"
        f"- No 'A)', '1.', '(a)' prefixes — just the option text.\n"
        f"- Use the same language as the source (Hindi/English/etc).\n"
        f"- Difficulty: {difficulty}.\n"
        f"- Separate every question block with ONE blank line.\n\n"
        f"Source material:\n<SRC>\n{text}\n</SRC>"
    )


async def _generate_via_pollinations(
    text: str, num_questions: int, difficulty: str
) -> List[dict]:
    """Robust Pollinations generation:
       1. Try JSON prompt against primary + fallback models
       2. If JSON keeps failing, ask for plain-text MCQs and parse those.
    Each step retries transient HTTP errors.
    """
    prompt_json = _build_prompt(text, num_questions, difficulty)
    models_to_try = [POLLINATIONS_MODEL] + [
        m for m in POLLINATIONS_FALLBACK_MODELS if m != POLLINATIONS_MODEL
    ]

    last_err: Optional[BaseException] = None
    parse_failures: List[str] = []

    # ── Phase 1: JSON across all models ─────────────────────────
    for model in models_to_try:
        for attempt in range(1, POLLINATIONS_RETRIES + 1):
            try:
                content = await _pollinations_raw_call(prompt_json, model)
                try:
                    parsed = _parse_questions_json(content)
                except ValueError as pe:
                    parse_failures.append(model)
                    print(
                        f"[ai_quiz] Pollinations[{model}] JSON parse failed "
                        f"(attempt {attempt}/{POLLINATIONS_RETRIES}): "
                        f"{str(pe)[:120]} — first 200 chars of response: "
                        f"{content[:200]!r}"
                    )
                    if attempt < POLLINATIONS_RETRIES:
                        await asyncio.sleep(2 ** attempt)
                        continue
                    break  # exhausted retries on this model → next model
                if parsed:
                    return parsed
                # Empty parse → try again / next model
                if attempt < POLLINATIONS_RETRIES:
                    await asyncio.sleep(2 ** attempt)
                    continue
                break
            except (aiohttp.ClientError, asyncio.TimeoutError, RuntimeError) as e:
                last_err = e
                transient = (
                    isinstance(e, (aiohttp.ClientError, asyncio.TimeoutError))
                    or any(tok in str(e) for tok in ("502", "503", "504", "timeout"))
                )
                err_msg = str(e)[:160]
                print(
                    f"[ai_quiz] Pollinations[{model}] error "
                    f"(attempt {attempt}/{POLLINATIONS_RETRIES}): {err_msg}"
                )
                if attempt >= POLLINATIONS_RETRIES or not transient:
                    break  # → try next model
                await asyncio.sleep(2 ** attempt)

    # ── Phase 2: plain-text MCQ fallback ────────────────────────
    print("[ai_quiz] All Pollinations JSON attempts failed — trying plain-text MCQ fallback")
    prompt_plain = _build_plain_prompt(text, num_questions, difficulty)
    for model in models_to_try:
        for attempt in range(1, POLLINATIONS_RETRIES + 1):
            try:
                content = await _pollinations_raw_call(prompt_plain, model)
                parsed = _parse_plain_text_mcqs(content)
                if parsed:
                    print(
                        f"[ai_quiz] Pollinations[{model}] plain-text fallback "
                        f"yielded {len(parsed)} questions"
                    )
                    return parsed
                if attempt < POLLINATIONS_RETRIES:
                    await asyncio.sleep(2 ** attempt)
                    continue
                break
            except (aiohttp.ClientError, asyncio.TimeoutError, RuntimeError) as e:
                last_err = e
                transient = (
                    isinstance(e, (aiohttp.ClientError, asyncio.TimeoutError))
                    or any(tok in str(e) for tok in ("502", "503", "504", "timeout"))
                )
                if attempt >= POLLINATIONS_RETRIES or not transient:
                    break
                await asyncio.sleep(2 ** attempt)

    if last_err:
        raise last_err
    raise RuntimeError(
        f"Pollinations returned no parseable questions across "
        f"{len(models_to_try)} models in JSON or plain-text mode"
    )


# ── Provider 2: User-supplied Gemini API key ───────────────────
_TRANSIENT_TOKENS = (
    "503",
    "429",
    "unavailable",
    "overloaded",
    "resource_exhausted",
    "rate limit",
    "deadline",
    "timeout",
)


def _is_transient_gemini_error(err: BaseException) -> bool:
    s = str(err).lower()
    return any(tok in s for tok in _TRANSIENT_TOKENS)


def _gemini_call_once(
    text: str, num_questions: int, difficulty: str, api_key: str,
    avoid_questions: Optional[List[str]] = None,
    model: str = USER_GEMINI_MODEL,
) -> List[dict]:
    from google import genai
    from google.genai import types

    client = genai.Client(api_key=api_key)
    prompt = _build_prompt(text, num_questions, difficulty)
    if avoid_questions:
        sample = "\n".join(f"- {q[:140]}" for q in avoid_questions[:40])
        prompt += (
            "\n\nIMPORTANT: Do NOT repeat or paraphrase any of these "
            f"already-generated questions:\n{sample}"
        )

    response = client.models.generate_content(
        model=model,
        contents=prompt,
        config=types.GenerateContentConfig(
            max_output_tokens=32768,
            response_mime_type="application/json",
            temperature=0.4,
        ),
    )
    raw = response.text or ""
    if not raw.strip():
        raise RuntimeError("Gemini returned an empty response")
    return _parse_questions_json(raw)


async def _gemini_call_with_retry(
    text: str, num_questions: int, difficulty: str, api_key: str,
    avoid_questions: Optional[List[str]] = None,
) -> List[dict]:
    """Try the primary Gemini model with retries; if it stays overloaded,
    transparently fall through to alternate models in GEMINI_FALLBACK_MODELS.
    """
    models_to_try = [USER_GEMINI_MODEL] + [
        m for m in GEMINI_FALLBACK_MODELS if m != USER_GEMINI_MODEL
    ]
    last_err: Optional[BaseException] = None

    for model in models_to_try:
        for attempt in range(1, GEMINI_RETRIES + 1):
            try:
                return await asyncio.to_thread(
                    _gemini_call_once,
                    text, num_questions, difficulty, api_key,
                    avoid_questions, model,
                )
            except Exception as e:
                last_err = e
                err_msg = str(e)[:160]
                if not _is_transient_gemini_error(e):
                    # Non-transient (bad key, quota exhausted, etc.) — bubble up.
                    raise
                if attempt < GEMINI_RETRIES:
                    backoff = 2 ** attempt  # 2s, 4s, 8s
                    print(
                        f"[ai_quiz] Gemini[{model}] transient error "
                        f"(attempt {attempt}/{GEMINI_RETRIES}): {err_msg} — "
                        f"retrying in {backoff}s"
                    )
                    await asyncio.sleep(backoff)
                else:
                    print(
                        f"[ai_quiz] Gemini[{model}] still failing after "
                        f"{GEMINI_RETRIES} attempts: {err_msg} — trying next model"
                    )
                    break  # exhaust retries on this model → try next model

    assert last_err is not None
    raise last_err


async def _generate_via_user_gemini(
    text: str, num_questions: int, difficulty: str, api_key: str
) -> List[dict]:
    """Batched generation: split large requests into chunks of GEMINI_BATCH_SIZE
    so each model call fits the output budget reliably."""
    remaining = num_questions
    collected: List[dict] = []
    seen: set = set()

    def _norm(q: str) -> str:
        return re.sub(r"\s+", " ", q.strip().lower())

    batch_idx = 0
    while remaining > 0:
        batch_idx += 1
        ask = min(GEMINI_BATCH_SIZE, remaining)
        avoid = [q["question"] for q in collected]
        try:
            batch = await _gemini_call_with_retry(
                text, ask, difficulty, api_key, avoid_questions=avoid,
            )
        except Exception as e:
            # Partial success: keep what we already collected and surface
            # the failure to the caller so it can decide on fallback.
            if collected:
                err_msg = str(e)[:160]
                print(
                    f"[ai_quiz] Gemini batch {batch_idx} failed after retries "
                    f"({err_msg}); returning {len(collected)} partial questions"
                )
                return collected
            raise

        new_count_before = len(collected)
        for q in batch:
            key = _norm(q["question"])
            if key in seen:
                continue
            seen.add(key)
            collected.append(q)

        added = len(collected) - new_count_before
        remaining = num_questions - len(collected)

        # Safety: model returned nothing new — stop to avoid infinite loop.
        if added == 0:
            print(
                f"[ai_quiz] Gemini batch {batch_idx} produced no new "
                f"questions; stopping early at {len(collected)}"
            )
            break

    return collected[:num_questions]


# ── Public API ─────────────────────────────────────────────────
def format_questions_as_txt(questions: List[dict]) -> str:
    """Render parsed questions in the bot's native .txt block format."""
    blocks: List[str] = []
    for q in questions:
        lines: List[str] = [q["question"]]
        for idx, opt in enumerate(q["options"]):
            if idx == q["correct_index"]:
                lines.append(f"{opt} {CHECK}")
            else:
                lines.append(opt)
        if q.get("explanation"):
            lines.append(f"Ex: {q['explanation']}")
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


async def generate_questions_txt_from_file(
    file_path: str,
    num_questions: int = 25,
    difficulty: str = "medium",
    user_gemini_api_key: Optional[str] = None,
) -> Tuple[str, int, str]:
    """High-level helper: file → (txt, count, provider_name).

    Accepts .pdf, .txt, and image files (.jpg/.png/.webp/etc).
    If `user_gemini_api_key` is provided, it is used. Otherwise the Sandeep
    public copilot API is used as the free fallback. Raises on failure.
    """
    n = max(1, min(int(num_questions), MAX_QUESTIONS))

    # Image files: OCR via vision model first to obtain raw text.
    if is_image_file(file_path):
        ocr_text, ocr_provider = await extract_text_from_image(
            file_path, user_gemini_api_key=user_gemini_api_key
        )
        # Drop the OCR'd text into a temporary file so the rest of the
        # pipeline (which already handles .txt) can be reused unchanged.
        tmp_txt = file_path + ".ocr.txt"
        with open(tmp_txt, "w", encoding="utf-8") as f:
            f.write(ocr_text)
        try:
            txt, count, gen_provider = await generate_questions_txt_from_file(
                tmp_txt,
                num_questions=n,
                difficulty=difficulty,
                user_gemini_api_key=user_gemini_api_key,
            )
        finally:
            try:
                os.remove(tmp_txt)
            except Exception:
                pass
        combined_provider = f"{ocr_provider} → {gen_provider}"
        return txt, count, combined_provider

    # Always read the largest variant once; each provider gets its own
    # appropriately-truncated copy below so we don't re-parse the PDF.
    base_source = _load_source(file_path, USER_GEMINI_MAX_CHARS)

    # Scanned/image-based PDF: no embedded text → rasterize each page and
    # OCR through the same vision provider chain, then continue normally.
    used_pdf_ocr_provider: Optional[str] = None
    if not base_source.strip() and file_path.lower().endswith(".pdf"):
        print("[ai_quiz] PDF has no extractable text — falling back to OCR")
        try:
            base_source, used_pdf_ocr_provider = await _ocr_pdf_pages_via_vision(
                file_path, user_gemini_api_key=user_gemini_api_key
            )
            if len(base_source) > USER_GEMINI_MAX_CHARS:
                base_source = base_source[:USER_GEMINI_MAX_CHARS]
        except Exception as e:
            raise RuntimeError(
                f"This PDF is scanned/image-based and OCR also failed: "
                f"{str(e)[:200]}"
            )

    if not base_source.strip():
        raise RuntimeError(
            "Couldn't read any text — is the PDF scanned/image-based?"
        )

    # Build the provider chain (priority order, top first).
    chain: List[Tuple[str, callable]] = []  # type: ignore[type-arg]

    if user_gemini_api_key:
        gem_src = base_source[:USER_GEMINI_MAX_CHARS]
        chain.append((
            "your Gemini key",
            lambda: _generate_via_user_gemini(
                gem_src, n, difficulty, user_gemini_api_key
            ),
        ))

    sand_src = base_source[:SANDEEP_MAX_CHARS]
    chain.append((
        "Sandeep AI (free)",
        lambda: _generate_via_sandeep(sand_src, n, difficulty),
    ))

    poll_src = base_source[:POLLINATIONS_MAX_CHARS]
    chain.append((
        "Pollinations AI (free)",
        lambda: _generate_via_pollinations(poll_src, n, difficulty),
    ))

    questions: List[dict] = []
    used_provider: str = ""
    last_err: Optional[BaseException] = None
    failures: List[str] = []

    for provider_name, run in chain:
        try:
            print(f"[ai_quiz] Trying provider: {provider_name}")
            result = await run()
            if result:
                questions = result
                used_provider = provider_name
                if failures:
                    used_provider += f" (after {', '.join(failures)} failed)"
                break
            failures.append(provider_name)
        except Exception as e:
            last_err = e
            err_msg = str(e)[:120]
            print(f"[ai_quiz] Provider {provider_name} failed: {err_msg}")
            failures.append(provider_name)
            continue

    if not questions:
        if last_err:
            raise RuntimeError(
                f"All AI providers are temporarily unavailable. "
                f"Last error: {str(last_err)[:160]}"
            )
        raise RuntimeError("AI did not return any valid questions")

    if used_pdf_ocr_provider:
        used_provider = f"{used_pdf_ocr_provider} → {used_provider}"

    return format_questions_as_txt(questions), len(questions), used_provider
