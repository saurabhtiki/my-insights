"""AI assistant: a question in plain words → an SQL query on the query screen (phase 11c).

The AI sees the picked datasets' names, field names and types, plus a few sample rows only
when the user ticks "Send sample rows" (sensitive columns left out). It answers with JSON
holding the SQL, a plain explanation and a name, or a question back. The SQL is checked (one
read-only SELECT on loaded datasets) and opens on the query screen, where the user sees the
result, can change the SQL by hand or ask for changes, and presses Save.

Any "OpenAI-style" service works: POST {address}/chat/completions, GET {address}/models
(OpenAI, Claude's compatible endpoint, Groq, OpenRouter, a local Ollama …). The address goes
through the same safety rules as Import from API. Python's own urllib: no extra package.

    "sales by branch as a bar chart"
    → {"sql": "SELECT \"Branch\", SUM(\"Amount\") AS \"Sales\" FROM \"Sales\" GROUP BY 1",
       "explanation": "Adds up Amount for each branch.", "name": "Sales by branch",
       "chart": "bar"}
"""

import http.client
import json
import logging
import secrets
import urllib.error
import urllib.request
from dataclasses import dataclass
from urllib.parse import urlsplit

from . import api_import, charting, conf, querying, sql_check, sql_query
from .api_import import ApiFailed, safe_url
from .loading import display_value
from .workspace import SqlSpec

logger = logging.getLogger(__name__)

MAX_QUESTION = 1000
MAX_NOTES = 1000
MAX_HISTORY = 5  # earlier questions (and the AI's answers) sent with a follow-up
MAX_DRAFTS = 5  # AI drafts waiting to be opened on the query screen (browser tabs)
MAX_REPLY_BYTES = 256 * 1024
MAX_MODELS_BYTES = 4 * 1024 * 1024  # some services list hundreds of models
MAX_MODELS = 500
CHUNK = 64 * 1024
STATUS_HELP = {
    400: "it did not accept the request: check the model name",
    401: "the API key is wrong or has expired",
    403: "the key may not use this model",
    404: "not found: check the address and the model name",
    429: "too many requests, or the account is out of credit: wait a minute and try again",
}


class AiError(Exception):
    """Something went wrong. The message is shown to the user as it is."""


@dataclass
class AiSettings:
    address: str  # e.g. https://api.openai.com/v1
    key: str = ""  # kept in the in-memory workspace only; never logged or shown back
    model: str = ""

    @property
    def label(self) -> str:
        return f"{self.model or 'no model'} @ {urlsplit(self.address).hostname or self.address}"


@dataclass
class AiDraft:
    """An AI answer waiting to open on the query screen."""

    spec: SqlSpec
    chart_type: str  # "" = the screen's own pick
    question: str
    note: str  # the AI's plain explanation
    name: str = ""  # the AI's suggested query name
    query_id: int | None = None  # a saved SQL query being changed (Save updates it)


# ---------- talking to the service ----------


def clean_address(address: str) -> str:
    """The service's base address: spaces, a trailing / and a pasted /chat/completions go."""
    address = address.strip().rstrip("/")
    for tail in ("/chat/completions", "/models"):
        address = address.removesuffix(tail)
    return address


def check_address(address: str) -> None:
    """A usable web address that the safety rules allow. Raises AiError."""
    parts = urlsplit(address)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise AiError(
            "Type the service's full address, e.g. https://api.openai.com/v1 "
            "(or http://localhost:11434/v1 for Ollama)."
        )
    try:
        api_import.check_host(address)
    except ApiFailed as error:
        raise AiError(str(error).replace("API_ALLOWED_HOSTS", ALLOWED_HOSTS_NOTE)) from error


ALLOWED_HOSTS_NOTE = "API_ALLOWED_HOSTS (also used for the AI service)"


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    """AI services answer directly. A redirect is refused: urllib would send the key
    (Authorization header) on to the new host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        logger.warning(
            "AI service redirect refused: %s → %s", safe_url(req.full_url), safe_url(newurl)
        )
        raise AiError(
            "The AI service sent us to another address. Type the final address instead "
            f"(it starts with {safe_url(newurl)[:80]})."
        )


def _open(request, timeout):
    """Send the request (replaced in tests)."""
    return urllib.request.build_opener(
        _NoRedirects, api_import.CheckedHTTPHandler, api_import.CheckedHTTPSHandler
    ).open(request, timeout=timeout)


def _call(settings: AiSettings, path: str, payload: dict | None, max_bytes: int) -> dict:
    """GET (payload None) or POST JSON to {address}{path}; the reply as JSON. Raises AiError."""
    check_address(settings.address)
    url = settings.address + path
    headers = {"Accept": "application/json", "User-Agent": "my-insights"}
    if settings.key:
        headers["Authorization"] = f"Bearer {settings.key}"
    body = None
    if payload is not None:
        body = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=body, headers=headers)
    timeout = conf.get("AI_TIMEOUT_SECONDS")
    try:
        with _open(request, timeout) as response:
            chunks, size = [], 0
            while chunk := response.read(CHUNK):
                size += len(chunk)
                if size > max_bytes:
                    raise AiError("The AI service sent a reply that is too large.")
                chunks.append(chunk)
    except ApiFailed as error:  # its address now points inside the network
        raise AiError(str(error).replace("API_ALLOWED_HOSTS", ALLOWED_HOSTS_NOTE)) from error
    except urllib.error.HTTPError as error:
        reason = STATUS_HELP.get(error.code) or (
            "its server had a problem: try again later" if error.code >= 500 else error.reason
        )
        logger.info("AI service replied %s for %s", error.code, safe_url(url))
        raise AiError(f"The AI service replied {error.code} ({reason}).") from error
    except TimeoutError as error:
        logger.info("AI service timed out: %s", safe_url(url))
        raise AiError(f"The AI service took longer than {timeout} seconds to answer.") from error
    except urllib.error.URLError as error:
        if isinstance(error.reason, TimeoutError):
            raise AiError(
                f"The AI service took longer than {timeout} seconds to answer."
            ) from error
        logger.info("AI service not reachable: %s (%s)", safe_url(url), error.reason)
        raise AiError(f"Could not reach the AI service ({error.reason}).") from error
    except (OSError, http.client.HTTPException) as error:  # e.g. the connection dropped
        logger.info("AI service connection failed: %s (%r)", safe_url(url), error)
        raise AiError(
            "The AI service closed the connection without answering. Try again."
        ) from error
    try:
        return json.loads(b"".join(chunks))
    except (json.JSONDecodeError, UnicodeDecodeError) as error:
        logger.info("AI service sent something that is not JSON: %s", safe_url(url))
        raise AiError(
            "The AI service's reply was not understood. Check the address: it usually ends in /v1."
        ) from error


def list_models(settings: AiSettings) -> list[str]:
    """The model names the service offers, sorted. Raises AiError."""
    reply = _call(settings, "/models", None, MAX_MODELS_BYTES)
    items = reply.get("data") if isinstance(reply, dict) else None
    if not isinstance(items, list):
        raise AiError("The service did not list its models. Type the model name instead.")
    names = {
        item["id"] for item in items if isinstance(item, dict) and isinstance(item.get("id"), str)
    }
    return sorted(names, key=str.casefold)[:MAX_MODELS]


def ask(settings: AiSettings, messages: list[dict]) -> str:
    """The AI's answer text. Raises AiError."""
    if not settings.model:
        raise AiError("Pick or type a model first, e.g. gpt-4o-mini.")
    reply = _call(
        settings,
        "/chat/completions",
        {"model": settings.model, "messages": messages},
        MAX_REPLY_BYTES,
    )
    try:
        text = reply["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as error:
        logger.info("AI reply without choices[0].message.content: %s", str(reply)[:200])
        raise AiError("The AI service's answer was empty or not understood. Try again.") from error
    if not isinstance(text, str) or not text.strip():
        raise AiError("The AI gave an empty answer. Try again or use another model.")
    return text


# ---------- the question ----------

INSTRUCTIONS = """You write ONE DuckDB SQL query that answers a question about the user's data.
Answer with ONE JSON object and nothing else:
{
  "sql": "<one SELECT statement>",
  "explanation": "<one or two plain sentences a non-technical person understands>",
  "name": "<a short name for the query, e.g. Sales by branch>",
  "chart": "<chart type, or empty>"
}
If you must ask the user something first (the question is unclear), answer {"question": "<your question>"}.
If it cannot be answered with these datasets, answer {"error": "<short reason, naming what is missing>"}.

Rules:
- Read only the datasets listed below, by name, in double quotes (e.g. "Sales"). Use only their fields, spelled exactly, in double quotes.
- One SELECT only (WITH blocks are fine). Never change data. No files, no other tables, no parameters ($x or ?): write values in the SQL.
- Give result columns short readable names with AS, e.g. SUM("Amount") AS "Sales".
- Put rows in a sensible order (ORDER BY). The financial year runs April to March.
- Chart types: CHARTS. Pick one only if asked for a chart or it clearly helps, else "".
  For a chart, put the label column (e.g. Branch, Month) first and the number columns after it.
- A follow-up changes your previous SQL: keep what the user did not ask to change.
- The user may write @dataset or @dataset.field (names with spaces in quotes, e.g. @"sales 2024"."Net Amt") to point at an exact dataset or column. Use exactly those.
"""


def describe_tables(workspace, datasets, send_samples: bool = False, hidden=()) -> str:
    """Each dataset's name and fields with their kinds; sample rows only when asked for,
    without the hidden columns. Call while holding the workspace lock."""
    hidden_set = {name.casefold() for name in hidden}
    lines = []
    for dataset in datasets:
        lines.append(f'Dataset "{dataset.name}" ({dataset.row_count:,} rows):')
        for name, info in querying.field_catalog(dataset).items():
            if info.error or info.is_total:
                continue
            kind = info.kind_class + (", calculated" if info.calculated else "")
            lines.append(f'  - "{name}" ({kind})')
        shown = [c.name for c in dataset.columns if c.name.casefold() not in hidden_set]
        if send_samples and shown:
            count = int(conf.get("AI_SAMPLE_ROWS"))
            select = ", ".join(sql_check.quote(name) for name in shown)
            rows = workspace.connection.execute(
                f"SELECT {select} FROM {sql_check.quote(dataset.table_name)} LIMIT {count}"
            ).fetchall()
            lines.append(f"  Sample rows ({', '.join(shown)}):")
            lines += ["    " + " | ".join(display_value(value) for value in row) for row in rows]
    return "\n".join(lines)


def build_messages(
    workspace, question: str, datasets, send_samples=False, hidden=(), current_sql="", exact=""
) -> list[dict]:
    """The chat sent to the AI: instructions + datasets + notes, earlier turns, the question
    (with the SQL on the screen now, so a change typed by hand is not lost). `exact`: the line
    naming the fields the user @-mentioned."""
    system = (
        INSTRUCTIONS.replace("CHARTS", ", ".join(charting.CHART_TYPES))
        + "\nDatasets:\n"
        + describe_tables(workspace, datasets, send_samples, hidden)
    )
    notes = workspace.ai_notes.strip()
    if notes:
        system += "\n\nThe user's notes (their words for fields, and other hints):\n" + notes
    messages = [{"role": "system", "content": system}]
    for earlier_question, earlier_answer in workspace.ai_history:
        messages.append({"role": "user", "content": earlier_question})
        messages.append({"role": "assistant", "content": earlier_answer})
    text = question + ("\n" + exact if exact else "")
    if current_sql.strip():
        text += f"\n(The SQL on the screen now is:\n{current_sql.strip()}\n)"
    messages.append({"role": "user", "content": text})
    return messages


def remember(workspace, question: str, answer: dict) -> None:
    """Keep a question and the AI's answer for follow-ups: the last few only."""
    workspace.ai_history.append((question, json.dumps(answer, ensure_ascii=False)))
    del workspace.ai_history[:-MAX_HISTORY]


# ---------- the answer ----------


def parse_answer(text: str) -> dict:
    """The JSON object in the AI's answer (``` fences and words around it are allowed)."""
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end < start:
        logger.info("AI answer without JSON: %s", text[:200])
        raise AiError("The AI did not answer with a query. Try asking again in other words.")
    try:
        answer = json.loads(text[start : end + 1])
    except json.JSONDecodeError as error:
        logger.info("AI answer with broken JSON: %s", text[:200])
        raise AiError("The AI's answer was not complete. Try again.") from error
    if not isinstance(answer, dict):
        raise AiError("The AI did not answer with a query. Try again.")
    if answer.get("error"):
        raise AiError(f"The AI could not build this: {str(answer['error'])[:300]}")
    return answer


class AiQuestion(AiError):
    """The AI asks the user something before it writes the SQL."""


def _text(value) -> str:
    return value if isinstance(value, str) else ("" if value is None else str(value))


def to_draft(workspace, answer: dict, question: str, old_tables=None) -> AiDraft:
    """The AI's (parsed) answer → an SQL draft for the screen. Raises AiQuestion when the AI
    asks something, AiError when the SQL is missing or not safe (naming the problem)."""
    asked = " ".join(_text(answer.get("question")).split())
    if asked and not answer.get("sql"):
        raise AiQuestion(f"The AI asks: {asked[:500]}")
    sql = _text(answer.get("sql")).strip()
    if not sql:
        raise AiError("The AI's answer has no SQL. Try again in other words.")
    try:
        tables = sql_query.bind(workspace, sql, old_tables)
    except sql_check.SqlRefused as error:
        logger.info("AI SQL refused: %s", error)
        raise AiError(f"The AI's SQL can't be used: {error}") from error
    explanation = " ".join(_text(answer.get("explanation")).split())[:600]
    chart_type = _text(answer.get("chart"))
    chart_type = chart_type if chart_type in charting.CHART_TYPES else ""
    name = " ".join(_text(answer.get("name")).split())[: querying.MAX_NAME_LENGTH]
    return AiDraft(SqlSpec(sql, tables, explanation), chart_type, question, explanation, name)


def keep_draft(workspace, draft: AiDraft) -> str:
    """Hold a draft for the query screen; returns its key for ?ai=<key>."""
    key = secrets.token_hex(8)
    workspace.ai_drafts[key] = draft
    while len(workspace.ai_drafts) > MAX_DRAFTS:
        workspace.ai_drafts.pop(next(iter(workspace.ai_drafts)))
    return key
