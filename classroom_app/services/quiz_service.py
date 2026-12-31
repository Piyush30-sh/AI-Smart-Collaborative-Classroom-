"""Quiz source text extraction, NLP fallback generation, sanitization, and export services."""

import io
import random
import re
from collections import Counter
from datetime import datetime

from docx import Document
from flask import make_response
from pypdf import PdfReader

from ai_engine.mcq_engine import build_smart_quiz
from classroom_app.database import get_db

QUIZ_MAX_QUESTIONS = 5
QUIZ_MIN_SENTENCE_WORDS = 8
QUIZ_MAX_SENTENCE_WORDS = 45
QUIZ_STOPWORDS = {
    "about", "after", "again", "also", "because", "been", "being", "between",
    "could", "doing", "during", "each", "from", "have", "having", "into", "most",
    "other", "over", "such", "than", "that", "their", "there", "these", "they",
    "this", "those", "through", "under", "very", "were", "what", "when", "where",
    "which", "while", "with", "would", "your", "student", "study", "subject",
    "chapter", "section", "page", "pages", "figure", "table", "example",
    "can", "may", "might", "must", "should", "will", "shall", "using",
    "used", "use", "however", "therefore", "thus", "then",
    "onto", "across", "within", "without",
}

QUIZ_CUE_PATTERNS = [
    r"\b(is|are|was|were)\s+(?:the\s+)?(.{4,120}?)\s*(?:[.;,]|$)",
    r"\bmeans\s+(?:the\s+)?(.{4,120}?)\s*(?:[.;,]|$)",
    r"\brefers?\s+to\s+(?:the\s+)?(.{4,120}?)\s*(?:[.;,]|$)",
    r"\bdefined\s+as\s+(?:the\s+)?(.{4,120}?)\s*(?:[.;,]|$)",
    r"\bconsists?\s+of\s+(?:the\s+)?(.{4,120}?)\s*(?:[.;,]|$)",
    r"\bincludes?\s+(?:the\s+)?(.{4,120}?)\s*(?:[.;,]|$)",
    r"\brepresents?\s+(?:the\s+)?(.{4,120}?)\s*(?:[.;,]|$)",
    r"\bresults?\s+in\s+(?:the\s+)?(.{4,120}?)\s*(?:[.;,]|$)",
    r"\bleads?\s+to\s+(?:the\s+)?(.{4,120}?)\s*(?:[.;,]|$)",
]

QUIZ_GENERIC_CHOICES = [
    "concept", "method", "process", "principle", "factor", "system", "result", "effect",
    "feature", "property", "idea", "stage", "cause", "example", "solution",
]

QUIZ_GENERIC_PHRASES = {
    "main idea",
    "important concepts",
    "important concept",
    "these tasks",
    "this pdf",
    "sample quiz pdf",
    "overview",
    "core concepts",
    "revision notes",
    "real-world applications",
    "use this pdf",
    "regular sentences",
    "multiple-choice questions",
    "the main idea",
}

QUIZ_GENERIC_WORDS = {
    "important", "concept", "concepts", "overview", "notes", "applications",
    "review", "sample", "question", "questions", "sentence", "sentences",
    "tasks", "idea", "ideas", "pdf",
}

QUIZ_BAD_ANSWER_WORDS = {
    "perform", "learns", "learn", "uses", "used", "using", "helps", "allows",
    "combines", "supports", "creates", "creating", "made", "make", "making",
    "field", "human", "normally", "requiring", "that", "these", "this", "those",
    "carry", "needs", "include", "includes", "contains", "contain", "produce",
    "produces", "real", "world", "tasks",
}

QUIZ_DEFINITION_CUES = (
    "is", "are", "was", "were", "means", "refers to", "defined as",
    "consists of", "includes", "represents", "results in", "leads to",
)


def _extract_pdf_text(uploaded_file) -> str:
    uploaded_file.stream.seek(0)
    reader = PdfReader(uploaded_file.stream)
    pages = []
    for page in reader.pages:
        pages.append(page.extract_text() or "")
    return "\n".join(pages).strip()


def extract_quiz_source_text(uploaded_file) -> str:
    """Extract readable text from supported quiz source formats (PDF, DOCX, TXT)."""
    filename = (uploaded_file.filename or "").lower()

    if filename.endswith(".pdf"):
        return _extract_pdf_text(uploaded_file)

    if filename.endswith(".docx"):
        uploaded_file.stream.seek(0)
        document = Document(io.BytesIO(uploaded_file.read()))
        sections = []
        for paragraph in document.paragraphs:
            if paragraph.text.strip():
                sections.append(paragraph.text.strip())
        for table in document.tables:
            for row in table.rows:
                row_text = " | ".join(
                    cell.text.strip()
                    for cell in row.cells
                    if cell.text.strip()
                )
                if row_text:
                    sections.append(row_text)
        return "\n".join(sections).strip()

    if filename.endswith(".txt"):
        uploaded_file.stream.seek(0)
        raw = uploaded_file.read()
        for encoding in ("utf-8-sig", "utf-16", "cp1252", "latin-1"):
            try:
                text = raw.decode(encoding)
                if text.strip():
                    return text.strip()
            except (UnicodeDecodeError, LookupError):
                continue
        return ""

    raise ValueError("Unsupported file format. Use PDF, DOCX, or TXT.")


def _normalize_quiz_text(text: str) -> str:
    normalized = re.sub(r"\r\n?", "\n", text or "")
    normalized = re.sub(r"\n{2,}", ". ", normalized)
    normalized = re.sub(r"[\t ]+", " ", normalized)
    normalized = re.sub(r"\s*\n\s*", " ", normalized)
    return re.sub(r"\s+", " ", normalized).strip()


def _split_quiz_sentences(text: str):
    sentences = []
    for sentence in re.split(r"(?<=[.!?])\s+", text):
        cleaned = sentence.strip().strip("•-–—")
        word_count = len(cleaned.split())
        if QUIZ_MIN_SENTENCE_WORDS <= word_count <= QUIZ_MAX_SENTENCE_WORDS:
            sentences.append(cleaned)
    return sentences


def _looks_like_quiz_heading(line: str) -> bool:
    cleaned = re.sub(r"\s+", " ", line or "").strip()
    if not cleaned:
        return True
    if re.search(r"[.!?]$", cleaned):
        return False

    words = cleaned.split()
    word_count = len(words)
    if word_count > 10:
        return False

    if re.search(r"\b(is|are|was|were|means|refers?|defined|consists?|includes?|results?|leads?|helps|allows|supports|combines|uses|can|may|might|should)\b", cleaned, re.IGNORECASE):
        return False

    alpha_words = [word for word in words if re.search(r"[A-Za-z]", word)]
    if not alpha_words:
        return True

    title_like = sum(1 for word in alpha_words if word[:1].isupper()) / len(alpha_words) >= 0.6
    short_and_title_like = word_count <= 6 and title_like
    title_with_colon = word_count <= 8 and ":" in cleaned and title_like
    return short_and_title_like or title_with_colon


def _quiz_content_text(text: str) -> str:
    body_lines = []
    for raw_line in re.split(r"\r?\n", text or ""):
        line = re.sub(r"\s+", " ", raw_line).strip()
        if not line or _looks_like_quiz_heading(line):
            continue
        body_lines.append(line)
    return " ".join(body_lines)


def _clean_quiz_phrase(text: str) -> str:
    cleaned = re.sub(r"\s+", " ", text or "").strip(" \t\n\r.,;:!?()[]{}-")
    cleaned = re.sub(r"^(?:the|a|an)\s+", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\b(?:and|or|of|to|in|for|with|on|at|by)\s*$", "", cleaned, flags=re.IGNORECASE)
    return cleaned.strip()


def _quiz_words(text: str):
    return [
        token.lower()
        for token in re.findall(r"[A-Za-z][A-Za-z\-']+", text or "")
        if len(token) >= 4 and token.lower() not in QUIZ_STOPWORDS
    ]


def _phrase_candidates_for_sentence(sentence: str):
    words = _quiz_words(sentence)
    candidates = []
    for size in (3, 2, 1):
        for index in range(0, len(words) - size + 1):
            candidate = " ".join(words[index:index + size]).strip()
            if len(candidate.split()) == 1 and candidate in QUIZ_STOPWORDS:
                continue
            candidates.append(candidate)
    return candidates


def _extract_definition_pair(sentence: str):
    patterns = [
        r"\b(?P<subject>.+?)\s+(?:is|are|was|were)\s+(?:the|a|an|one of the|part of the|type of|form of|kind of)?\s*(?P<predicate>[^.;:]{4,140}?)\s*(?:[.;,]|$)",
        r"\b(?P<subject>.+?)\s+means\s+(?:the|a|an)?\s*(?P<predicate>[^.;:]{4,140}?)\s*(?:[.;,]|$)",
        r"\b(?P<subject>.+?)\s+refers?\s+to\s+(?:the|a|an)?\s*(?P<predicate>[^.;:]{4,140}?)\s*(?:[.;,]|$)",
        r"\b(?P<subject>.+?)\s+defined\s+as\s+(?:the|a|an)?\s*(?P<predicate>[^.;:]{4,140}?)\s*(?:[.;,]|$)",
        r"\b(?P<subject>.+?)\s+consists?\s+of\s+(?:the|a|an)?\s*(?P<predicate>[^.;:]{4,140}?)\s*(?:[.;,]|$)",
        r"\b(?P<subject>.+?)\s+includes?\s+(?:the|a|an)?\s*(?P<predicate>[^.;:]{4,140}?)\s*(?:[.;,]|$)",
        r"\b(?P<subject>.+?)\s+represents?\s+(?:the|a|an)?\s*(?P<predicate>[^.;:]{4,140}?)\s*(?:[.;,]|$)",
        r"\b(?P<subject>.+?)\s+results?\s+in\s+(?:the|a|an)?\s*(?P<predicate>[^.;:]{4,140}?)\s*(?:[.;,]|$)",
        r"\b(?P<subject>.+?)\s+leads?\s+to\s+(?:the|a|an)?\s*(?P<predicate>[^.;:]{4,140}?)\s*(?:[.;,]|$)",
    ]

    for pattern in patterns:
        match = re.search(pattern, sentence, re.IGNORECASE)
        if not match:
            continue
        subject = _clean_quiz_phrase(re.split(r"[,;:]", match.group("subject"), maxsplit=1)[0])
        predicate = _clean_quiz_phrase(match.group("predicate"))
        if subject and predicate and _is_valid_quiz_answer(subject):
            return subject, predicate
    return None, None


def _find_original_phrase(sentence: str, phrase: str):
    if not phrase:
        return ""
    match = re.search(rf"\b{re.escape(phrase)}\b", sentence, re.IGNORECASE)
    return match.group(0).strip() if match else phrase


def _is_valid_quiz_answer(answer: str) -> bool:
    cleaned = _clean_quiz_phrase(answer).lower()
    if not cleaned:
        return False
    if cleaned in QUIZ_GENERIC_PHRASES:
        return False
    if cleaned.startswith(("this ", "that ", "these ", "those ", "important ", "use this ", "sample ")):
        return False

    words = cleaned.split()
    if len(words) == 1:
        return len(cleaned) >= 4 and cleaned not in QUIZ_GENERIC_WORDS and cleaned not in QUIZ_STOPWORDS
    if len(words) > 4:
        return False
    if any(word in QUIZ_BAD_ANSWER_WORDS for word in words):
        return False
    return True


def _is_meta_quiz_sentence(sentence: str) -> bool:
    lowered = re.sub(r"\s+", " ", sentence or "").strip().lower()
    if not lowered:
        return True
    return any(
        phrase in lowered
        for phrase in (
            "main idea",
            "important concepts",
            "use this pdf",
            "sample quiz pdf",
            "multiple-choice questions",
            "contains regular sentences",
            "regular sentences",
            "test the quiz generator",
        )
    )


def _extract_salient_phrase(sentence: str, phrase_frequency: Counter, token_frequency: Counter):
    best_phrase = None
    best_score = -1

    words = _quiz_words(sentence)
    if not words:
        return None

    for candidate in _phrase_candidates_for_sentence(sentence):
        if not _is_valid_quiz_answer(candidate):
            continue
        candidate_words = candidate.split()
        if not candidate_words:
            continue
        score = phrase_frequency.get(candidate, 0) * 3
        score += sum(token_frequency.get(word, 0) for word in candidate_words)
        score += len(candidate_words) * 2
        if score > best_score:
            best_phrase = candidate
            best_score = score

    if best_phrase:
        candidate = _find_original_phrase(sentence, best_phrase)
        candidate_words = candidate.split()
        if len(candidate_words) > 1:
            has_title_case = any(word[:1].isupper() or word.isupper() for word in candidate_words)
            if not has_title_case and phrase_frequency.get(best_phrase, 0) <= 1:
                best_phrase = None
            else:
                return candidate if _is_valid_quiz_answer(candidate) else None
        else:
            return candidate if _is_valid_quiz_answer(candidate) else None

    fallback_words = [word for word in words if word not in QUIZ_STOPWORDS]
    if not fallback_words:
        return None
    fallback_words.sort(key=lambda word: (token_frequency.get(word, 0), len(word)), reverse=True)
    candidate = _find_original_phrase(sentence, fallback_words[0])
    return candidate if _is_valid_quiz_answer(candidate) else None


def _sentence_score(sentence: str) -> int:
    score = len(sentence.split())
    if re.search(r"\b(is|are|was|were|means|refers?|defined|consists?|includes?|results?|leads?|represents?)\b", sentence, re.IGNORECASE):
        score += 10
    if re.search(r"\b(?:important|main|key|primary|central|significant|because|therefore)\b", sentence, re.IGNORECASE):
        score += 4
    return score


def _mask_phrase(sentence: str, phrase: str) -> str:
    if not phrase:
        return sentence
    masked = re.sub(
        rf"\b{re.escape(phrase)}\b",
        "_____",
        sentence,
        count=1,
        flags=re.IGNORECASE,
    )
    return masked if masked != sentence else sentence.replace(phrase, "_____", 1)


def _build_question_prompt(sentence: str, answer: str, kind: str, clue: str = ""):
    if kind == "definition" and clue:
        return f"Which term is described by this statement? {clue}"
    if kind == "definition":
        return f"Which term is described by this statement? {sentence}"
    if kind == "topic":
        return f"What is the main concept discussed here? {sentence}"
    word_count = len(answer.split())
    if word_count <= 4 and len(answer) <= 28:
        return f"Fill in the blank: {_mask_phrase(sentence, answer)}"
    return f"Which option best matches this idea? {sentence}"


def _is_good_distractor(candidate: str, answer: str) -> bool:
    candidate_norm = candidate.lower()
    answer_norm = answer.lower()
    if candidate_norm == answer_norm:
        return False
    if len(candidate_norm) < 3 or len(answer_norm) < 3:
        return False
    candidate_words = set(candidate_norm.split())
    answer_words = set(answer_norm.split())
    if candidate_words & answer_words:
        return False
    return True


def _quiz_prompt_for(sentence: str, answer: str) -> str:
    word_count = len(answer.split())
    if word_count <= 3 and len(answer) <= 24:
        return f"Fill the blank: {_mask_phrase(sentence, answer)}"
    return f"Best answer: {sentence}"


def _build_distractors(answer: str, answer_pool, term_frequency: Counter):
    answer_words = answer.lower().split()
    answer_size = len(answer_words)
    candidates = []

    for candidate in answer_pool:
        if not _is_good_distractor(candidate, answer):
            continue
        candidate_size = len(candidate.split())
        size_penalty = abs(candidate_size - answer_size)
        frequency_score = term_frequency.get(candidate.lower(), 0)
        candidates.append((size_penalty, -frequency_score, candidate))

    candidates.sort()
    distractors = []
    for _, __, candidate in candidates:
        if candidate not in distractors:
            distractors.append(candidate)
        if len(distractors) == 3:
            break

    if len(distractors) < 3:
        for fallback in QUIZ_GENERIC_CHOICES:
            if fallback not in distractors and _is_good_distractor(fallback, answer):
                distractors.append(fallback)
            if len(distractors) == 3:
                break

    return distractors


def _build_quiz_questions_nlp_fallback(text: str, limit: int = 50):
    normalized = _normalize_quiz_text(_quiz_content_text(text))
    if not normalized:
        return []

    sentences = _split_quiz_sentences(normalized)
    tokens = _quiz_words(normalized)
    if not sentences or not tokens:
        return []

    frequency = Counter(tokens)
    phrase_frequency = Counter()
    for sentence in sentences:
        phrase_frequency.update(_phrase_candidates_for_sentence(sentence))

    candidate_rows = []
    for sentence in sentences:
        if _is_meta_quiz_sentence(sentence):
            continue

        subject_text, predicate_text = _extract_definition_pair(sentence)
        if subject_text and predicate_text:
            subject_bonus = 8 if any(part[:1].isupper() or part.isupper() for part in subject_text.split()) else 0
            candidate_rows.append({
                "sentence": sentence,
                "answer": subject_text,
                "question": _build_question_prompt(sentence, subject_text, "definition", clue=predicate_text),
                "kind": "definition",
                "score": _sentence_score(sentence) + (len(subject_text.split()) * 5) + min(len(predicate_text.split()), 6) + subject_bonus,
            })
            continue

        answer_text = _extract_salient_phrase(sentence, phrase_frequency, frequency)
        if not answer_text:
            continue

        answer_bonus = 8 if any(part[:1].isupper() or part.isupper() for part in answer_text.split()) else 0
        if len(answer_text.split()) == 1 and answer_text.lower() == answer_text:
            answer_bonus -= 3

        candidate_rows.append({
            "sentence": sentence,
            "answer": answer_text,
            "question": _build_question_prompt(sentence, answer_text, "topic"),
            "kind": "topic",
            "score": _sentence_score(sentence) + (len(answer_text.split()) * 5) + answer_bonus,
        })

    candidate_rows.sort(key=lambda row: row["score"], reverse=True)

    questions = []
    used_answers = set()
    answer_pool = [row["answer"] for row in candidate_rows]

    for row in candidate_rows:
        answer_text = row["answer"]
        answer_key = answer_text.lower()
        if answer_key in used_answers:
            continue

        distractors = _build_distractors(answer_text, answer_pool, frequency)
        options = [answer_text] + distractors
        options = list(dict.fromkeys(options))
        if len(options) < 4:
            continue

        random.shuffle(options)
        questions.append({
            "question": row["question"],
            "options": options,
            "answer": answer_text,
        })
        used_answers.add(answer_key)

        if len(questions) >= limit:
            break

    if questions:
        return questions

    unique_terms = []
    for term, _ in frequency.most_common():
        if term not in unique_terms:
            unique_terms.append(term)

    for term in unique_terms:
        sentence = next((s for s in sentences if re.search(rf"\b{re.escape(term)}\b", s, re.IGNORECASE)), None)
        if not sentence:
            continue
        distractors = _build_distractors(term, unique_terms, frequency)
        options = [term] + distractors
        options = list(dict.fromkeys(options))
        if len(options) < 4:
            continue
        random.shuffle(options)
        questions.append({
            "question": _quiz_prompt_for(sentence, term),
            "options": options,
            "answer": term,
        })
        if len(questions) >= limit:
            break

    return questions


def sanitize_quiz_questions(questions):
    """Normalize and validate MCQ items so every question has 4 clean options."""
    sanitized = []
    fallback_choices = ["Concept", "Method", "Process", "Principle", "Feature", "System"]

    for item in questions or []:
        if not isinstance(item, dict):
            continue
        question = re.sub(r"\s+", " ", str(item.get("question") or "")).strip()
        answer = re.sub(r"\s+", " ", str(item.get("answer") or "")).strip()
        if not question or not answer:
            continue

        options = []
        for option in item.get("options") or []:
            cleaned = re.sub(r"\s+", " ", str(option or "")).strip()
            if cleaned and cleaned.lower() not in {value.lower() for value in options}:
                options.append(cleaned)

        if answer not in options:
            if len(options) >= 4:
                options[0] = answer
            else:
                options.append(answer)

        for fallback in fallback_choices:
            if len(options) >= 4:
                break
            if fallback.lower() not in {value.lower() for value in options}:
                options.append(fallback)

        if len(options) > 4:
            options = [answer] + [option for option in options if option != answer][:3]
        if len(options) != 4:
            continue

        if not re.search(r"[A-Za-z0-9]", question):
            continue
        sanitized.append({
            "question": question,
            "options": options,
            "answer": answer,
            "explanation": re.sub(r"\s+", " ", str(item.get("explanation") or "")).strip(),
            "difficulty": (str(item.get("difficulty") or "Medium").strip().title()
                           if str(item.get("difficulty") or "Medium").strip().title() in {"Easy", "Medium", "Hard"}
                           else "Medium"),
        })
    return sanitized


def build_quiz_questions(text: str, limit: int = 10):
    """Build sanitized MCQ questions using Answer Key / Groq / NLP fallback."""
    questions = build_smart_quiz(text, fallback_builder_fn=_build_quiz_questions_nlp_fallback, limit=limit)
    return sanitize_quiz_questions(questions)


def fetch_quiz_attempts(user_id: int, limit: int = 10):
    """Fetch recent practice quiz attempts for a user."""
    conn = get_db()
    attempts = conn.execute(
        """
        SELECT id, user_id, source_name, total_questions, correct_answers, score,
               quiz_data, quiz_results, created_at
        FROM quiz_attempts
        WHERE user_id = ?
        ORDER BY datetime(created_at) DESC, id DESC
        LIMIT ?
        """,
        (user_id, limit),
    ).fetchall()
    conn.close()
    return attempts


def build_quiz_txt_content(title: str, quiz_questions, source_name: str = "", attempt=None, quiz_results=None) -> str:
    """Build quiz content as plain text format for download."""
    lines = []
    lines.append("=" * 80)
    lines.append(title.center(80))
    lines.append("=" * 80)
    lines.append("")
    lines.append(f"Generated on: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")

    if source_name:
        lines.append(f"Source: {source_name}")

    if attempt:
        lines.append(f"Score: {attempt['score']}%")
        lines.append(f"Correct Answers: {attempt['correct_answers']}/{attempt['total_questions']}")

    lines.append("")
    lines.append("-" * 80)
    lines.append("")

    for index, question in enumerate(quiz_questions, start=1):
        lines.append(f"Question {index}")
        lines.append("-" * 40)
        lines.append(question.get("question", ""))
        lines.append("")
        lines.append("Options:")

        options = question.get("options", [])
        for opt_index, option in enumerate(options, start=1):
            lines.append(f"  {chr(64 + opt_index)}. {option}")

        if quiz_results:
            result = quiz_results[index - 1] if index - 1 < len(quiz_results) else {}
            selected = result.get("selected", "No answer selected")
            correct = result.get("correct", question.get("answer", ""))
            status = "✓ CORRECT" if result.get("is_correct") else "✗ INCORRECT"
            lines.append("")
            lines.append(f"Your Answer: {selected}")
            lines.append(f"Correct Answer: {correct}")
            lines.append(f"Status: {status}")

        lines.append("")
        lines.append("")

    return "\n".join(lines)


def quiz_txt_response(filename: str, content: str):
    """Return TXT file as a Flask download response."""
    response = make_response(content.encode("utf-8"))
    response.headers["Content-Type"] = "text/plain; charset=utf-8"
    response.headers["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response
