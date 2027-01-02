"""Quiz source text extraction, lightweight NLP MCQ generation, validation, and export services."""

import io
import math
import random
import re
import time
from collections import Counter, defaultdict
from datetime import datetime

from docx import Document
from flask import make_response
from pypdf import PdfReader
from pypdf.errors import PdfReadError

from ai_engine.mcq_engine import build_smart_quiz
from classroom_app.database import get_db

QUIZ_DEFAULT_LIMIT = 5
QUIZ_MAX_LIMIT = 10
QUIZ_MIN_SENTENCE_WORDS = 7
QUIZ_MAX_SENTENCE_WORDS = 55

QUIZ_STOPWORDS = {
    "about", "above", "across", "after", "again", "against", "almost", "alone",
    "along", "already", "also", "although", "always", "among", "another", "anyone",
    "anything", "around", "because", "before", "behind", "being", "below", "between",
    "both", "cannot", "chapter", "could", "doing", "during", "each", "either",
    "enough", "every", "example", "figure", "first", "following", "former", "from",
    "further", "have", "having", "hence", "here", "however", "including", "instead",
    "into", "itself", "just", "later", "latter", "less", "like", "likely", "made",
    "mainly", "make", "making", "many", "might", "more", "most", "much", "must",
    "neither", "never", "next", "none", "often", "only", "onto", "other", "others",
    "otherwise", "over", "page", "pages", "part", "perhaps", "quite", "rather",
    "really", "same", "section", "several", "shall", "should", "since", "some",
    "something", "sometimes", "still", "student", "students", "study", "subject",
    "such", "table", "than", "that", "their", "them", "then", "there", "therefore",
    "these", "they", "this", "those", "though", "through", "throughout", "thus",
    "together", "toward", "towards", "under", "unless", "until", "upon", "used",
    "using", "usually", "very", "well", "were", "what", "whatever", "when",
    "whenever", "where", "whereas", "whether", "which", "while", "whose", "will",
    "with", "within", "without", "would", "your",
}

QUIZ_BANNED_OPTIONS = {
    "before", "after", "model", "concept", "method", "process", "principle",
    "factor", "system", "result", "effect", "feature", "property", "idea",
    "stage", "cause", "example", "solution", "overview", "notes", "summary",
    "chapter", "section", "page", "figure", "table", "pdf", "document",
    "this", "that", "these", "those", "they", "them", "their", "there",
    "something", "anything", "everything", "nothing", "someone", "anyone",
    "none", "other", "others", "main idea", "important concepts",
}

NARRATIVE_PRONOUNS = {"he", "she", "him", "her", "his", "hers", "i", "we", "me", "my", "our"}
NARRATIVE_VERBS = {
    "walked", "ran", "laughed", "cried", "whispered", "shouted", "smiled",
    "frowned", "woke", "slept", "ate", "drank", "stared", "wondered", "remembered",
    "promised", "replied", "asked", "told", "felt", "loved", "hated",
}

CATEGORY_KEYWORDS = {
    "protocol": {"protocol", "protocols", "tcp", "udp", "http", "https", "dns", "ip", "icmp", "arp", "smtp", "ftp", "ssh", "tls", "ssl", "dhcp", "snmp"},
    "network_type": {"pan", "lan", "man", "wan", "wlan", "network", "networks", "topology", "intranet", "extranet"},
    "device": {"router", "routers", "switch", "switches", "hub", "bridge", "gateway", "modem", "repeater", "firewall", "firewalls", "proxy", "server", "host"},
    "security": {"firewall", "firewalls", "encryption", "decryption", "authentication", "authorization", "cipher", "certificate", "vpn", "malware", "phishing", "intrusion", "hash", "key"},
    "addressing": {"ipv4", "ipv6", "mac", "ip", "subnet", "cidr", "port", "ports", "address", "addresses", "mask", "nat"},
    "layer": {"layer", "layers", "osi", "application", "transport", "network", "datalink", "physical", "session", "presentation"},
}

CATEGORY_LABELS = {
    "protocol": "protocol",
    "network_type": "network type",
    "device": "network device",
    "security": "security mechanism",
    "addressing": "addressing concept",
    "layer": "network layer",
    "term": "concept",
}


def _strip_repeated_headers_footers(pages_lines: list[list[str]]) -> list[list[str]]:
    """Remove lines that repeat at the top or bottom across multiple pages."""
    if len(pages_lines) < 2:
        return pages_lines

    def _norm_edge(line: str) -> str:
        return re.sub(r"\d+", "#", line.strip().lower())

    edge_counts: Counter = Counter()
    for lines in pages_lines:
        if not lines:
            continue
        candidates = set()
        for line in lines[:2] + lines[-2:]:
            if len(line) <= 85:
                candidates.add(_norm_edge(line))
        for cand in candidates:
            edge_counts[cand] += 1

    threshold = max(2, len(pages_lines) // 2)
    repeated = {cand for cand, count in edge_counts.items() if count >= threshold}
    if not repeated:
        return pages_lines

    cleaned_pages = []
    for lines in pages_lines:
        kept = []
        for idx, line in enumerate(lines):
            is_edge = idx < 2 or idx >= len(lines) - 2
            if is_edge and len(line) <= 85 and _norm_edge(line) in repeated:
                continue
            kept.append(line)
        cleaned_pages.append(kept)
    return cleaned_pages


def _clean_extracted_pages(raw_pages: list[str]) -> str:
    """Clean extracted PDF pages: remove page numbers, headers/footers, broken wraps, and duplicates."""
    page_number_re = re.compile(
        r"^(?:page\s*)?\d+(?:\s*(?:/|of)\s*\d+)?$|^[-–—•*]\s*\d+\s*[-–—•*]$",
        re.IGNORECASE,
    )
    isolated_noise_re = re.compile(r"^[\W_]+$")

    pages_lines: list[list[str]] = []
    for raw_page in raw_pages:
        if not raw_page:
            pages_lines.append([])
            continue
        # Rejoin words hyphenated across line breaks before splitting lines
        page_text = re.sub(r"([A-Za-z]{2,})-\s*\r?\n\s*([A-Za-z]{2,})", r"\1\2", raw_page)
        lines = []
        for raw_line in page_text.splitlines():
            line = re.sub(r"[ \t]+", " ", raw_line).strip()
            if not line:
                continue
            if page_number_re.match(line) or isolated_noise_re.match(line):
                continue
            if len(line) <= 2 and not line.isalnum():
                continue
            lines.append(line)
        pages_lines.append(lines)

    pages_lines = _strip_repeated_headers_footers(pages_lines)

    # Reconstruct paragraphs/sentences broken across lines
    reconstructed_blocks: list[str] = []
    buffer = ""
    for lines in pages_lines:
        for line in lines:
            is_bullet = bool(re.match(r"^(?:[•\-\*▪◦]|\d+[\.\)])\s+", line))
            if is_bullet:
                line = re.sub(r"^[•\-\*▪◦]\s+", "", line).strip()
                if buffer:
                    reconstructed_blocks.append(buffer)
                    buffer = ""
                reconstructed_blocks.append(line if re.search(r"[.!?]$", line) else f"{line}.")
                continue

            if _looks_like_quiz_heading(line):
                if buffer:
                    reconstructed_blocks.append(buffer)
                    buffer = ""
                reconstructed_blocks.append(line)
                continue

            if not buffer:
                buffer = line
            elif re.search(r"[.!?]$", buffer):
                reconstructed_blocks.append(buffer)
                buffer = line
            else:
                buffer = f"{buffer} {line}"

        if buffer:
            reconstructed_blocks.append(buffer)
            buffer = ""

    # Deduplicate blocks/lines while preserving order
    seen_blocks = set()
    final_blocks = []
    for block in reconstructed_blocks:
        norm = re.sub(r"\s+", " ", block).strip()
        if not norm:
            continue
        key = norm.lower()
        if key in seen_blocks:
            continue
        seen_blocks.add(key)
        final_blocks.append(norm)

    return "\n".join(final_blocks).strip()


def _extract_pdf_text(uploaded_file) -> str:
    """Extract and clean text from an uploaded PDF, raising clear ValueErrors on failure."""
    try:
        uploaded_file.stream.seek(0)
        reader = PdfReader(uploaded_file.stream)
    except PdfReadError as exc:
        raise ValueError("The uploaded file is not a valid or readable PDF.") from exc
    except Exception as exc:
        raise ValueError("Could not open the PDF file. Please verify it is not corrupted.") from exc

    if reader.is_encrypted:
        try:
            decrypted = reader.decrypt("")
            if not decrypted:
                raise ValueError("This PDF is password-protected. Please upload an unlocked PDF.")
        except Exception as exc:
            raise ValueError("This PDF is password-protected. Please upload an unlocked PDF.") from exc

    if not reader.pages:
        raise ValueError("The uploaded PDF contains no pages.")

    raw_pages = []
    for page in reader.pages:
        try:
            raw_pages.append(page.extract_text() or "")
        except Exception:
            raw_pages.append("")

    total_chars = sum(len(re.sub(r"\s+", "", p)) for p in raw_pages)
    if total_chars < 30:
        raise ValueError(
            "No readable text was found in this PDF. If it is a scanned document, please upload a text-based PDF, DOCX, or TXT file."
        )

    cleaned = _clean_extracted_pages(raw_pages)
    if len(re.sub(r"\s+", "", cleaned)) < 30:
        raise ValueError("The PDF did not contain enough readable text after cleaning.")
    return cleaned


def extract_quiz_source_text(uploaded_file) -> str:
    """Extract readable text from supported quiz source formats (PDF, DOCX, TXT)."""
    filename = (uploaded_file.filename or "").lower()

    if filename.endswith(".pdf"):
        return _extract_pdf_text(uploaded_file)

    if filename.endswith(".docx"):
        try:
            uploaded_file.stream.seek(0)
            document = Document(io.BytesIO(uploaded_file.read()))
        except Exception as exc:
            raise ValueError("Could not read the Word (.docx) file. Please verify it is valid.") from exc

        sections = []
        for paragraph in document.paragraphs:
            if paragraph.text.strip():
                sections.append(paragraph.text.strip())
        for table in document.tables:
            for row in table.rows:
                row_text = " | ".join(cell.text.strip() for cell in row.cells if cell.text.strip())
                if row_text:
                    sections.append(row_text)
        result = "\n".join(sections).strip()
        if not result:
            raise ValueError("The uploaded Word document is empty.")
        return result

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
        raise ValueError("The uploaded TXT file is empty or unreadable.")

    raise ValueError("Unsupported file format. Use PDF, DOCX, or TXT.")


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

    if re.search(
        r"\b(is|are|was|were|means|refers?|defined|consists?|includes?|results?|leads?|helps|allows|supports|combines|uses|connects|forwards|routes|encrypts|provides|operates)\b",
        cleaned,
        re.IGNORECASE,
    ):
        return False

    alpha_words = [word for word in words if re.search(r"[A-Za-z]", word)]
    if not alpha_words:
        return True

    title_like = sum(1 for word in alpha_words if word[:1].isupper()) / len(alpha_words) >= 0.6
    return word_count <= 8 and title_like


def _split_clean_sentences(text: str) -> list[str]:
    """Segment text into deduplicated, grammatically complete educational sentences."""
    body_lines = []
    for raw_line in re.split(r"\r?\n", text or ""):
        line = re.sub(r"\s+", " ", raw_line).strip()
        if not line or _looks_like_quiz_heading(line):
            continue
        body_lines.append(line)

    joined = " ".join(body_lines)
    joined = re.sub(r"\s+", " ", joined).strip()
    if not joined:
        return []

    seen = set()
    sentences = []
    for raw_sent in re.split(r"(?<=[.!?])\s+", joined):
        sent = raw_sent.strip().strip("•-–—")
        if not sent or not re.search(r"[A-Za-z]{3,}", sent):
            continue
        words = sent.split()
        if not (QUIZ_MIN_SENTENCE_WORDS <= len(words) <= QUIZ_MAX_SENTENCE_WORDS):
            continue
        if _is_meta_or_narrative_sentence(sent):
            continue
        key = sent.lower()
        if key not in seen:
            seen.add(key)
            sentences.append(sent)
    return sentences


def _is_meta_or_narrative_sentence(sentence: str) -> bool:
    """Filter out document boilerplate and narrative story sentences."""
    lowered = sentence.lower()
    meta_phrases = (
        "main idea", "important concepts", "use this pdf", "sample quiz pdf",
        "multiple-choice questions", "contains regular sentences", "test the quiz generator",
        "click here", "all rights reserved", "copyright", "table of contents",
    )
    if any(phrase in lowered for phrase in meta_phrases):
        return True

    tokens = re.findall(r"[A-Za-z']+", lowered)
    if not tokens:
        return True

    pronoun_hits = sum(1 for t in tokens if t in NARRATIVE_PRONOUNS)
    narrative_verb_hits = sum(1 for t in tokens if t in NARRATIVE_VERBS)
    has_tech_signal = bool(re.search(r"\b[A-Z]{2,}[0-9]*\b", sentence)) or bool(
        re.search(
            r"\b(is|are|means|refers|defined|protocol|network|device|layer|address|packet|data|system|security|algorithm|function|difference|unlike|whereas)\b",
            lowered,
        )
    )

    if narrative_verb_hits >= 1 and not has_tech_signal:
        return True
    if pronoun_hits >= 2 and not has_tech_signal:
        return True
    return False


def _clean_phrase(text: str) -> str:
    cleaned = re.sub(r"\s+", " ", text or "").strip(" \t\n\r.,;:!?()[]{}-'\"")
    cleaned = re.sub(r"^(?:the|a|an)\s+", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s+(?:and|or|of|to|in|for|with|on|at|by)$", "", cleaned, flags=re.IGNORECASE)
    return cleaned.strip()


def _is_valid_term_or_option(text: str) -> bool:
    """Verify an option or answer is meaningful, not a fragment or banned word."""
    cleaned = _clean_phrase(text)
    if not cleaned or len(cleaned) < 2:
        return False
    lowered = cleaned.lower()
    if lowered in QUIZ_BANNED_OPTIONS:
        return False
    if lowered.startswith(("this ", "that ", "these ", "those ", "it ", "they ", "which ", "when ", "where ")):
        return False
    words = cleaned.split()
    if len(words) > 12:
        return False
    if len(words) == 1:
        # Allow short acronyms like IP, OSI, TCP, UDP, DNS, LAN, WAN, PAN, MAN, MAC
        if not (cleaned.isupper() and len(cleaned) >= 2) and len(cleaned) < 4:
            return False
        if lowered in QUIZ_STOPWORDS:
            return False
    if not re.search(r"[A-Za-z0-9]", cleaned):
        return False
    return True


def _infer_category(term: str, context: str = "") -> str:
    combined = f"{term} {context}".lower()
    tokens = set(re.findall(r"[a-z0-9]+", combined))
    term_tokens = set(re.findall(r"[a-z0-9]+", term.lower()))

    for category in ("protocol", "network_type", "device", "security", "addressing", "layer"):
        if term_tokens & CATEGORY_KEYWORDS[category]:
            return category

    best_cat = "term"
    best_hits = 0
    for category, kw_set in CATEGORY_KEYWORDS.items():
        hits = len(tokens & kw_set)
        if hits > best_hits:
            best_hits = hits
            best_cat = category
    return best_cat


def _compute_tfidf_scores(sentences: list[str]) -> dict[str, float]:
    """Lightweight pure-Python TF-IDF over sentence tokens."""
    num_docs = len(sentences)
    if num_docs == 0:
        return {}

    tf: Counter = Counter()
    df: Counter = Counter()
    for sent in sentences:
        tokens = [
            t.lower()
            for t in re.findall(r"[A-Za-z][A-Za-z0-9\-]*", sent)
            if len(t) >= 2 and t.lower() not in QUIZ_STOPWORDS
        ]
        tf.update(tokens)
        for unique_t in set(tokens):
            df[unique_t] += 1

    scores = {}
    for term, freq in tf.items():
        idf = math.log((num_docs + 1) / (df[term] + 1)) + 1.0
        scores[term] = freq * idf
    return scores


def _extract_domain_terms(sentences: list[str]) -> dict[str, list[str]]:
    """Extract categorized technical terms & concepts from the document."""
    buckets: dict[str, list[str]] = defaultdict(list)
    seen_lower: set[str] = set()

    def _add(term: str, context: str):
        cleaned = _clean_phrase(term)
        if not _is_valid_term_or_option(cleaned):
            return
        if len(cleaned.split()) > 4:
            return
        key = cleaned.lower()
        if key in seen_lower:
            return
        seen_lower.add(key)
        cat = _infer_category(cleaned, context)
        buckets[cat].append(cleaned)
        if cat != "term":
            buckets["term"].append(cleaned)

    for sent in sentences:
        # Acronyms (e.g. TCP, UDP, DNS, HTTP, HTTPS, IPv4, IPv6, PAN, LAN, MAN, WAN)
        for acr in re.findall(r"\b[A-Z][A-Za-z0-9]{1,7}\b", sent):
            if acr.isupper() or re.match(r"^[A-Z]{2,}v\d+$", acr):
                _add(acr, sent)

        # Subject of definition/action sentences
        subj_match = re.match(
            r"^(?:The\s+|An?\s+)?([A-Z][A-Za-z0-9\-]*(?:\s+[A-Za-z0-9\-]+){0,3}?)\s+(?:is|are|means|refers\s+to|defined\s+as|stands\s+for|connects|forwards|routes|provides|encrypts|filters|verifies|translates|operates|uses)\b",
            sent,
        )
        if subj_match:
            _add(subj_match.group(1), sent)

        # Capitalized multi-word phrases
        for phrase in re.findall(r"\b([A-Z][a-z]+(?:\s+[A-Z][a-z]+){1,2})\b", sent):
            _add(phrase, sent)

    return buckets


def _clean_predicate_for_option(text: str) -> str:
    cleaned = _clean_phrase(text)
    cleaned = re.sub(r"^(?:used\s+to|designed\s+to|responsible\s+for)\s+", "", cleaned, flags=re.IGNORECASE)
    if cleaned:
        cleaned = cleaned[0].upper() + cleaned[1:]
    return cleaned


def _format_clause_for_prompt(text: str) -> str:
    cleaned = _clean_phrase(text)
    if not cleaned:
        return ""
    return cleaned[0].lower() + cleaned[1:] if not cleaned[:2].isupper() else cleaned


def _build_candidates(sentences: list[str], term_buckets: dict[str, list[str]], tfidf: dict[str, float]):
    """Generate structured, source-grounded MCQ candidates across Easy, Medium, and Hard."""
    candidates = []
    predicate_pool: list[str] = []
    comparison_pool: list[str] = []

    # First pass: collect clean predicates & comparative statements for realistic distractors
    for sent in sentences:
        def_m = re.match(
            r"^(?:The\s+|An?\s+)?(?P<subj>[A-Za-z0-9\-]+(?:\s+[A-Za-z0-9\-]+){0,3})\s+(?:is|are|means|refers\s+to|defined\s+as)\s+(?:(?:the|a|an)\s+)?(?P<pred>[^.;:]{12,110}?)(?:[.;]|$)",
            sent,
            re.IGNORECASE,
        )
        if def_m:
            pred = _clean_predicate_for_option(def_m.group("pred"))
            if _is_valid_term_or_option(pred) and 3 <= len(pred.split()) <= 12:
                predicate_pool.append(pred)

    # Second pass: build typed question candidates
    for sent in sentences:
        sent_score = sum(tfidf.get(w.lower(), 0.0) for w in re.findall(r"[A-Za-z0-9\-]+", sent)) / max(len(sent.split()), 1)

        # 1. Fact-based (Easy): numeric bit/byte/port/layer facts
        bit_m = re.search(
            r"\b(?P<subj>IPv[46]|[A-Z][A-Za-z0-9\-]{1,15}(?:\s+address)?)\b[^.]{0,45}?\b(?P<num>\d+)\s*-?\s*(?P<unit>bits?|bytes?|layers?|ports?)\b",
            sent,
            re.IGNORECASE,
        )
        if bit_m:
            subj = _clean_phrase(bit_m.group("subj"))
            num = int(bit_m.group("num"))
            unit = bit_m.group("unit").lower()
            unit_norm = unit if unit.endswith("s") else f"{unit}s"
            answer = f"{num} {unit_norm}"
            if _is_valid_term_or_option(subj) and num > 0:
                if "bit" in unit:
                    alt_nums = [n for n in (8, 16, 32, 64, 128, 256) if n != num][:3]
                elif "layer" in unit:
                    alt_nums = [n for n in (3, 4, 5, 7, 8) if n != num][:3]
                else:
                    alt_nums = [num * 2, max(1, num // 2), num + 8]
                distractors = [f"{n} {unit_norm}" for n in alt_nums if n != num][:3]
                if len(distractors) == 3:
                    candidates.append({
                        "question": f"How many {unit_norm} are used in {subj}?",
                        "options": [answer] + distractors,
                        "answer": answer,
                        "difficulty": "Easy",
                        "category": "addressing",
                        "source_sentence": sent,
                        "score": sent_score + 6.0,
                    })

        # 2. Acronym expansion (Easy)
        acr_m = re.search(
            r"\b(?P<acr>[A-Z]{2,6})\s+(?:stands\s+for|is\s+(?:short|an\s+acronym)\s+for)\s+(?P<exp>[A-Za-z][A-Za-z0-9\s\-]{5,60}?)(?:[.,;]|$)",
            sent,
        )
        if acr_m:
            acr = acr_m.group("acr").strip()
            exp = _clean_phrase(acr_m.group("exp"))
            if _is_valid_term_or_option(exp) and 2 <= len(exp.split()) <= 6:
                cat = _infer_category(acr, sent)
                candidates.append({
                    "question": f"What does {acr} stand for?",
                    "options": [exp],
                    "answer": exp,
                    "difficulty": "Easy",
                    "category": cat,
                    "distractor_source": "term",
                    "source_sentence": sent,
                    "score": sent_score + 5.5,
                })

        # 3. Definition-based (Easy)
        def_m = re.match(
            r"^(?:The\s+|An?\s+)?(?P<subj>[A-Z][A-Za-z0-9\-]*(?:\s+[A-Za-z0-9\-]+){0,3})\s+(?:is|are|means|refers\s+to|defined\s+as)\s+(?:(?:the|a|an)\s+)?(?P<pred>[^.;]{12,110}?)(?:[.;]|$)",
            sent,
        )
        if def_m:
            subj = _clean_phrase(def_m.group("subj"))
            pred = _clean_predicate_for_option(def_m.group("pred"))
            if _is_valid_term_or_option(subj) and _is_valid_term_or_option(pred) and subj.lower() not in pred.lower():
                cat = _infer_category(subj, sent)
                cat_label = CATEGORY_LABELS.get(cat, "concept")
                # Term-as-answer style: "Which protocol is defined as ...?"
                candidates.append({
                    "question": f"Which {cat_label} is described as {_format_clause_for_prompt(pred)}?",
                    "options": [subj],
                    "answer": subj,
                    "difficulty": "Easy",
                    "category": cat,
                    "distractor_source": "term",
                    "source_sentence": sent,
                    "score": sent_score + 5.0,
                })
                # Purpose-as-answer style: "What is the primary purpose of DNS?"
                if 3 <= len(pred.split()) <= 12:
                    candidates.append({
                        "question": f"What is the primary purpose of {subj}?",
                        "options": [pred],
                        "answer": pred,
                        "difficulty": "Easy",
                        "category": cat,
                        "distractor_source": "predicate",
                        "source_sentence": sent,
                        "score": sent_score + 4.5,
                    })

        # 4. Function-based (Medium): "X connects/forwards/routes/provides/encrypts/filters Y"
        func_m = re.match(
            r"^(?:The\s+|An?\s+)?(?P<subj>[A-Z][A-Za-z0-9\-]*(?:\s+[A-Za-z0-9\-]+){0,2})\s+(?P<verb>connects|forwards|routes|provides|encrypts|decrypts|filters|translates|verifies|controls|manages|blocks|delivers|assigns|maps|resolves)\s+(?P<obj>[^.;]{6,95}?)(?:[.;]|$)",
            sent,
        )
        if func_m:
            subj = _clean_phrase(func_m.group("subj"))
            verb = func_m.group("verb").lower()
            obj = _format_clause_for_prompt(func_m.group("obj"))
            if _is_valid_term_or_option(subj) and len(obj.split()) >= 2:
                cat = _infer_category(subj, sent)
                cat_label = CATEGORY_LABELS.get(cat, "component")
                candidates.append({
                    "question": f"Which {cat_label} {verb} {obj}?",
                    "options": [subj],
                    "answer": subj,
                    "difficulty": "Medium",
                    "category": cat,
                    "distractor_source": "term",
                    "source_sentence": sent,
                    "score": sent_score + 5.2,
                })

        # 5. Comparison-based (Medium): "Unlike X, Y ..." or "X ... whereas Y ..."
        comp_m = re.search(
            r"\bUnlike\s+(?P<x>[A-Z][A-Za-z0-9\-]{1,18})\s*,\s*(?P<y>[A-Z][A-Za-z0-9\-]{1,18})\s+(?P<diff>[^.;]{10,95}?)(?:[.;]|$)",
            sent,
        )
        if not comp_m:
            comp_m = re.search(
                r"\b(?P<y>[A-Z][A-Za-z0-9\-]{1,18})\s+(?P<diff>[^,;]{8,75}?)\s*,?\s*whereas\s+(?P<x>[A-Z][A-Za-z0-9\-]{1,18})\b",
                sent,
            )
        if comp_m:
            x_term = _clean_phrase(comp_m.group("x"))
            y_term = _clean_phrase(comp_m.group("y"))
            diff_text = _clean_predicate_for_option(comp_m.group("diff"))
            if _is_valid_term_or_option(x_term) and _is_valid_term_or_option(y_term) and 3 <= len(diff_text.split()) <= 12:
                ans = f"{y_term} {diff_text[0].lower() + diff_text[1:]}"
                comparison_pool.append(ans)
                candidates.append({
                    "question": f"What is a key difference between {x_term} and {y_term}?",
                    "options": [ans],
                    "answer": ans,
                    "difficulty": "Medium",
                    "category": _infer_category(y_term, sent),
                    "distractor_source": "comparison",
                    "source_sentence": sent,
                    "score": sent_score + 5.4,
                })

        # 6. Application / Scenario / Reasoning (Hard)
        hard_m = re.search(
            r"\b(?P<subj>[A-Z][A-Za-z0-9\-]*(?:\s+[A-Za-z0-9\-]+){0,2})\s+(?:is\s+used\s+to|prevents|protects\s+against|ensures|guarantees|helps\s+to)\s+(?P<goal>[^.;]{10,95}?)(?:[.;]|$)",
            sent,
        )
        if hard_m:
            subj = _clean_phrase(hard_m.group("subj"))
            goal = _format_clause_for_prompt(hard_m.group("goal"))
            if _is_valid_term_or_option(subj) and len(goal.split()) >= 3:
                cat = _infer_category(subj, sent)
                cat_label = CATEGORY_LABELS.get(cat, "mechanism")
                candidates.append({
                    "question": f"In a network scenario requiring {goal}, which {cat_label} is most appropriate?",
                    "options": [subj],
                    "answer": subj,
                    "difficulty": "Hard",
                    "category": cat,
                    "distractor_source": "term",
                    "source_sentence": sent,
                    "score": sent_score + 5.0,
                })

    return candidates, predicate_pool, comparison_pool


def _select_distractors(
    candidate: dict,
    term_buckets: dict[str, list[str]],
    predicate_pool: list[str],
    comparison_pool: list[str],
) -> list[str]:
    """Select 3 plausible, distinct distractors from the same PDF without generic junk."""
    if len(candidate.get("options", [])) == 4:
        return candidate["options"][1:]

    answer = candidate["answer"]
    answer_lower = answer.lower()
    answer_words = set(re.findall(r"[a-z0-9]+", answer_lower))
    source_type = candidate.get("distractor_source", "term")

    if source_type == "predicate":
        pool = predicate_pool
    elif source_type == "comparison":
        pool = comparison_pool + predicate_pool
    else:
        cat = candidate.get("category", "term")
        same_cat = term_buckets.get(cat, [])
        general_terms = term_buckets.get("term", [])
        # Prefer same semantic category first, then other domain terms from the same PDF
        pool = same_cat + [t for t in general_terms if t not in same_cat]

    distractors = []
    seen = {answer_lower}
    for item in pool:
        cleaned = _clean_phrase(item) if source_type == "term" else item.strip()
        if not _is_valid_term_or_option(cleaned):
            continue
        item_lower = cleaned.lower()
        if item_lower in seen:
            continue
        # Avoid ambiguous substring/overlap with the correct answer
        if item_lower in answer_lower or answer_lower in item_lower:
            continue
        item_words = set(re.findall(r"[a-z0-9]+", item_lower))
        if source_type == "term" and answer_words and item_words == answer_words:
            continue
        seen.add(item_lower)
        distractors.append(cleaned)
        if len(distractors) == 3:
            break

    return distractors


def _validate_mcq_item(item: dict, source_text_lower: str, rejection_counter: Counter | None = None) -> bool:
    """Strictly validate question grammar, 4 unique options, and PDF-supported answer."""
    question = (item.get("question") or "").strip()
    answer = (item.get("answer") or "").strip()
    options = item.get("options") or []

    if not question or len(question.split()) < 5 or not question.endswith(("?", ":")):
        if rejection_counter is not None:
            rejection_counter["Incomplete question"] += 1
        return False
    if not answer or not _is_valid_term_or_option(answer):
        if rejection_counter is not None:
            rejection_counter["Invalid answer"] += 1
        return False
    if len(options) != 4:
        if rejection_counter is not None:
            rejection_counter["Invalid or unrelated distractors"] += 1
        return False

    norm_opts = [o.strip().lower() for o in options if o and o.strip()]
    if len(norm_opts) != 4 or len(set(norm_opts)) != 4:
        if rejection_counter is not None:
            rejection_counter["Invalid or unrelated distractors"] += 1
        return False
    if answer not in options:
        if rejection_counter is not None:
            rejection_counter["Invalid answer"] += 1
        return False
    if any(not _is_valid_term_or_option(o) for o in options):
        if rejection_counter is not None:
            rejection_counter["Invalid or unrelated distractors"] += 1
        return False

    # Confirm answer is grounded in source text
    ans_tokens = [t for t in re.findall(r"[a-z0-9]+", answer.lower()) if t not in QUIZ_STOPWORDS]
    if ans_tokens and not all(tok in source_text_lower for tok in ans_tokens[:3]):
        if rejection_counter is not None:
            rejection_counter["Invalid answer"] += 1
        return False

    return True


def _generate_nlp_with_stats(text: str, limit: int = QUIZ_DEFAULT_LIMIT, difficulty: str = "mixed"):
    """Lightweight deterministic NLP MCQ generator returning (questions, rejection_counter)."""
    rejection_counter: Counter = Counter()
    sentences = _split_clean_sentences(text)
    if not sentences:
        rejection_counter["Insufficient context"] += 1
        return [], rejection_counter

    term_buckets = _extract_domain_terms(sentences)
    tfidf = _compute_tfidf_scores(sentences)
    candidates, predicate_pool, comparison_pool = _build_candidates(sentences, term_buckets, tfidf)
    if not candidates:
        rejection_counter["Insufficient context"] += 1
        return [], rejection_counter

    target_diff = (difficulty or "mixed").strip().title()
    if target_diff in {"Easy", "Medium", "Hard"}:
        candidates = [c for c in candidates if c["difficulty"] == target_diff]
        candidates.sort(key=lambda c: c["score"], reverse=True)
        if not candidates:
            rejection_counter["Insufficient context"] += 1
            return [], rejection_counter
    else:
        by_diff = {"Easy": [], "Medium": [], "Hard": []}
        for c in candidates:
            by_diff.get(c["difficulty"], by_diff["Medium"]).append(c)
        for bucket in by_diff.values():
            bucket.sort(key=lambda c: c["score"], reverse=True)
        ordered = []
        max_len = max((len(b) for b in by_diff.values()), default=0)
        for i in range(max_len):
            for d_name in ("Easy", "Medium", "Hard"):
                if i < len(by_diff[d_name]):
                    ordered.append(by_diff[d_name][i])
        candidates = ordered

    source_text_lower = text.lower()

    # For very short 1-2 sentence educational inputs, allow non-answer content nouns from the text as distractors
    if len(sentences) <= 2 and len(term_buckets.get("term", [])) < 4:
        for tok in re.findall(r"\b[A-Za-z][A-Za-z\-]{3,}\b", text):
            cleaned_tok = _clean_phrase(tok)
            if _is_valid_term_or_option(cleaned_tok) and cleaned_tok.lower() not in {t.lower() for t in term_buckets["term"]}:
                term_buckets["term"].append(cleaned_tok)

    questions = []
    used_questions = set()
    used_answers = set()
    used_sentences = set()

    for pass_num in (1, 2):
        for cand in candidates:
            src_sent = cand.get("source_sentence", "")
            if pass_num == 1 and src_sent in used_sentences:
                continue

            q_key = re.sub(r"\W+", " ", cand["question"].lower()).strip()
            a_key = cand["answer"].lower().strip()
            if q_key in used_questions:
                rejection_counter["Duplicate question"] += 1
                continue
            if a_key in used_answers:
                rejection_counter["Duplicate question"] += 1
                continue

            distractors = _select_distractors(cand, term_buckets, predicate_pool, comparison_pool)
            if len(distractors) < 3:
                rejection_counter["Invalid or unrelated distractors"] += 1
                continue

            options = [cand["answer"]] + distractors
            random.shuffle(options)

            item = {
                "question": cand["question"],
                "options": options,
                "answer": cand["answer"],
                "difficulty": cand["difficulty"],
                "explanation": src_sent,
            }
            if not _validate_mcq_item(item, source_text_lower, rejection_counter=rejection_counter):
                continue

            questions.append(item)
            used_questions.add(q_key)
            used_answers.add(a_key)
            used_sentences.add(src_sent)
            if len(questions) >= limit:
                return questions, rejection_counter

    return questions, rejection_counter


def _build_quiz_questions_nlp_fallback(text: str, limit: int = QUIZ_DEFAULT_LIMIT, difficulty: str = "mixed"):
    """Lightweight deterministic NLP MCQ generator with strict validation."""
    questions, _ = _generate_nlp_with_stats(text, limit=limit, difficulty=difficulty)
    return questions


def sanitize_quiz_questions(questions, rejection_counter: Counter | None = None):
    """Strictly validate MCQ items: require 4 unique options and an answer present in options."""
    sanitized = []
    seen_questions = set()

    for item in questions or []:
        if not isinstance(item, dict):
            if rejection_counter is not None:
                rejection_counter["Incomplete question"] += 1
            continue
        question = re.sub(r"\s+", " ", str(item.get("question") or "")).strip()
        answer = re.sub(r"\s+", " ", str(item.get("answer") or "")).strip()
        if not question or not answer or not re.search(r"[A-Za-z0-9]", question):
            if rejection_counter is not None:
                rejection_counter["Incomplete question" if not question else "Invalid answer"] += 1
            continue

        q_key = question.lower()
        if q_key in seen_questions:
            if rejection_counter is not None:
                rejection_counter["Duplicate question"] += 1
            continue

        options = []
        seen_opts = set()
        for option in item.get("options") or []:
            cleaned = re.sub(r"\s+", " ", str(option or "")).strip()
            if cleaned and cleaned.lower() not in seen_opts:
                options.append(cleaned)
                seen_opts.add(cleaned.lower())

        if len(options) != 4:
            if rejection_counter is not None:
                rejection_counter["Invalid or unrelated distractors"] += 1
            continue
        if answer not in options:
            if rejection_counter is not None:
                rejection_counter["Invalid answer"] += 1
            continue

        seen_questions.add(q_key)
        diff = str(item.get("difficulty") or "Medium").strip().title()
        if diff not in {"Easy", "Medium", "Hard"}:
            diff = "Medium"

        sanitized.append({
            "question": question,
            "options": options,
            "answer": answer,
            "explanation": re.sub(r"\s+", " ", str(item.get("explanation") or "")).strip(),
            "difficulty": diff,
        })
    return sanitized


def clamp_question_limit(raw_limit) -> int:
    """Enforce server-side question count limit (default 5, max 10)."""
    try:
        parsed = int(raw_limit)
    except (TypeError, ValueError):
        return QUIZ_DEFAULT_LIMIT
    return max(1, min(QUIZ_MAX_LIMIT, parsed))


def compute_quality_status(requested_count: int, valid_count: int, rejected_count: int) -> tuple[str, str]:
    """Calculate content quality status from actual validation results."""
    if valid_count <= 0:
        return (
            "INSUFFICIENT CONTENT",
            "No reliable questions could be generated. The document needs more definitions, factual information, explanations, or comparisons.",
        )
    if valid_count < requested_count:
        return (
            "LIMITED CONTENT",
            f"Generated {valid_count} of {requested_count} requested questions. The document contains limited suitable educational information for additional validated questions.",
        )
    if rejected_count > valid_count * 2 and valid_count < 4:
        return (
            "LIMITED CONTENT",
            f"Generated {valid_count} validated questions, though several candidate sentences were rejected due to limited context or distractors.",
        )
    return (
        "GOOD CONTENT",
        f"All {valid_count} generated questions passed strict answer and distractor validation against the source document.",
    )


def build_generation_summary(
    requested_count: int,
    valid_count: int,
    rejected_count: int,
    processing_time_ms: float,
    difficulty: str = "Mixed",
    method: str = "Local NLP",
    rejection_reasons: dict[str, int] | None = None,
) -> dict:
    """Build a structured generation summary with quality status and rejection breakdown."""
    status, message = compute_quality_status(requested_count, valid_count, rejected_count)
    norm_diff = (difficulty or "Mixed").strip().title()
    if norm_diff not in {"Easy", "Medium", "Hard", "Mixed"}:
        norm_diff = "Mixed"

    return {
        "requested_count": requested_count,
        "valid_count": valid_count,
        "rejected_count": rejected_count,
        "processing_time_ms": round(processing_time_ms, 1),
        "difficulty": norm_diff,
        "generation_method": method,
        "quality_status": status,
        "quality_message": message,
        "rejection_reasons": dict(rejection_reasons or {}),
    }


def build_quiz_with_summary(text: str, limit: int = QUIZ_DEFAULT_LIMIT, difficulty: str = "mixed") -> dict:
    """Generate validated MCQs and return both the questions and a generation summary."""
    t0 = time.perf_counter()
    clamped_limit = clamp_question_limit(limit)
    norm_diff = (difficulty or "mixed").strip().title()
    if norm_diff not in {"Easy", "Medium", "Hard", "Mixed"}:
        norm_diff = "Mixed"

    rejection_counter: Counter = Counter()
    generation_method = "Local NLP"

    def _tracked_fallback(src_text: str, limit: int = clamped_limit, difficulty: str = norm_diff):
        qs, reasons = _generate_nlp_with_stats(src_text, limit=limit, difficulty=difficulty)
        rejection_counter.update(reasons)
        return qs

    raw_questions = build_smart_quiz(
        text,
        fallback_builder_fn=_tracked_fallback,
        limit=clamped_limit,
        difficulty=norm_diff,
    )
    sanitized = sanitize_quiz_questions(raw_questions, rejection_counter=rejection_counter)[:clamped_limit]
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    rejected_total = sum(rejection_counter.values())

    summary = build_generation_summary(
        requested_count=clamped_limit,
        valid_count=len(sanitized),
        rejected_count=rejected_total,
        processing_time_ms=elapsed_ms,
        difficulty=norm_diff,
        method=generation_method,
        rejection_reasons=rejection_counter,
    )
    return {
        "questions": sanitized,
        "summary": summary,
    }


def build_quiz_questions(text: str, limit: int = QUIZ_DEFAULT_LIMIT, difficulty: str = "mixed"):
    """Build and strictly validate MCQ questions from extracted source text."""
    return build_quiz_with_summary(text, limit=limit, difficulty=difficulty)["questions"]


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
