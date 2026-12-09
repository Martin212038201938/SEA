"""Chat über die Cockpit-Daten (große Chat-Seite und Seitenpanel).

Das Panel schickt bei jeder Frage die gerade geöffnete Seite mit; daraus entsteht ein Seitenkontext
(page_context), der dem Systemprompt angehängt wird – nicht der Historie, damit immer die aktuellen
Zahlen gelten. Die Werkzeuge bleiben verfügbar, um tiefer zu graben.
"""
from __future__ import annotations

import logging
import threading
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import ChatMessage
from . import attachments, choices, client as llm, memory as memory_mod, page_context
from .prompts import BANTER, BANTER_QUOTA_OPEN, BANTER_QUOTA_USED, CHAT_SYSTEM
from ..util import get_setting, set_setting, today_local
from .tools import call, openai_tools

log = logging.getLogger(__name__)
HISTORY_LIMIT = 24


def history(session: Session, thread_id: str, limit: int = HISTORY_LIMIT) -> list[ChatMessage]:
    rows = session.execute(select(ChatMessage).where(ChatMessage.thread_id == thread_id).order_by(ChatMessage.created_at.desc(), ChatMessage.id.desc()).limit(limit)).scalars().all()
    return list(reversed(rows))


def _thread_owned(user: str, thread_id: str) -> bool:
    return thread_id.startswith(f"{user}-") or thread_id.startswith(f"panel-{user}")


def list_threads(session: Session, user: str, limit: int = 200) -> list[dict[str, Any]]:
    """Gespräche eines Nutzers für die Seitenleiste: Titel = erste Frage, neueste Aktivität zuerst.
    Panel- und Großansicht-Threads gemeinsam; Threads ohne Nachricht erscheinen nicht."""
    from sqlalchemy import func

    rows = session.execute(
        select(ChatMessage.thread_id, func.max(ChatMessage.created_at), func.min(ChatMessage.id), func.count(ChatMessage.id))
        .where(ChatMessage.user == user, ChatMessage.role.in_(("user", "assistant")))
        .group_by(ChatMessage.thread_id)
        .order_by(func.max(ChatMessage.created_at).desc())
        .limit(limit)
    ).all()
    firsts = {}
    ids = [r[0] for r in rows]
    if ids:
        for tid, content in session.execute(
            select(ChatMessage.thread_id, ChatMessage.content).where(ChatMessage.thread_id.in_(ids), ChatMessage.role == "user").order_by(ChatMessage.id)
        ):
            firsts.setdefault(tid, content)
    out = []
    for tid, last, _first_id, n in rows:
        if not _thread_owned(user, tid):
            continue
        title = " ".join((firsts.get(tid) or "Gespräch").split())
        out.append({"thread": tid, "title": title[:80] + ("…" if len(title) > 80 else ""), "last": last, "messages": n, "panel": tid.startswith("panel-")})
    return out


def delete_thread(session: Session, user: str, thread_id: str) -> int:
    """Gespräch samt Anhängen löschen (nur eigene). Die nächtlichen Tageszusammenfassungen bleiben."""
    import shutil

    if not _thread_owned(user, thread_id):
        return 0
    n = session.query(ChatMessage).filter(ChatMessage.thread_id == thread_id).delete()
    shutil.rmtree(attachments.UPLOAD_DIR / attachments._safe_thread(thread_id), ignore_errors=True)
    return n


# Abbruch laufender Antworten (Stopp-Button). Der Server läuft als ein Prozess; die Anfrage selbst läuft in einem
# Thread des Threadpools, deshalb genügt eine Menge im Speicher. Ein laufender Modellaufruf wird nicht unterbrochen,
# aber vor jedem Werkzeug und vor dem Speichern geprüft: die Antwort wird dann verworfen.
_CANCEL_LOCK = threading.Lock()
_ACTIVE: dict[str, str] = {}  # request_id -> user
_CANCELLED: set[str] = set()


class ChatCancelled(llm.ToolAbort):
    pass


def cancel(request_id: str, user: str) -> bool:
    with _CANCEL_LOCK:
        if _ACTIVE.get(request_id) != user:
            return False
        _CANCELLED.add(request_id)
        return True


def _cancelled(request_id: str | None) -> bool:
    if not request_id:
        return False
    with _CANCEL_LOCK:
        return request_id in _CANCELLED


def _is_model_missing(exc: Exception) -> bool:
    s = str(exc).lower()
    return "model" in s and ("not_found" in s or "not found" in s or "does not exist" in s)


def _with_attachment_note(m: ChatMessage) -> str:
    notes = " ".join(attachments.note(e) for e in attachments.entries(m.attachments))
    return f"{notes} {m.content}".strip() if notes else m.content


def ask(session: Session, user: str, thread_id: str, question: str, page: dict[str, Any] | None = None, memory: bool = True, images: list[dict[str, Any]] | None = None, files: list[dict[str, Any]] | None = None, request_id: str | None = None) -> dict[str, Any]:
    if request_id:
        with _CANCEL_LOCK:
            _ACTIVE[request_id] = user
    try:
        return _ask(session, user, thread_id, question, page, memory, images, files, request_id)
    finally:
        if request_id:
            with _CANCEL_LOCK:
                _ACTIVE.pop(request_id, None)
                _CANCELLED.discard(request_id)


def _ask(session: Session, user: str, thread_id: str, question: str, page: dict[str, Any] | None, memory: bool, images: list[dict[str, Any]] | None, files: list[dict[str, Any]] | None, request_id: str | None) -> dict[str, Any]:
    """page = {"path": "/suchbegriffe", "query": {"days": "28", "waste": "1"}} (vom Panel) oder None (große Chat-Seite).
    files (früher images) = geprüfte Anhänge aus attachments.decode(); sie gehen nur mit dieser Frage ans Modell,
    später liest der Analyst sie bei Bedarf mit read_chat_file."""
    images = (files or []) + (images or [])
    stored = attachments.store(thread_id, images) if images else []
    if images and not question:
        only_images = all(i["kind"] == "image" for i in images)
        question = "Was siehst du auf dem Screenshot, und was bedeutet es für unsere Kampagnen?" if only_images else "Was steht in der Datei, und was bedeutet es für unsere Kampagnen?"
    current = ChatMessage(thread_id=thread_id, user=user, role="user", content=question, attachments=stored or None)
    session.add(current)
    session.commit()  # Frage sofort festschreiben; die Datenbank bleibt während des Modellaufrufs frei
    # ältere Nachrichten: Anhänge nur als Hinweis; die aktuelle bekommt die Anhänge selbst (unten)
    msgs = [{"role": m.role, "content": _with_attachment_note(m) if (m.role == "user" and m.id != current.id) else m.content} for m in history(session, thread_id) if m.role in ("user", "assistant")]
    if not msgs or msgs[-1]["role"] != "user":
        msgs.append({"role": "user", "content": question})
    # Anthropic verlangt abwechselnde Rollen und einen Nutzer-Start
    cleaned: list[dict[str, Any]] = []
    for m in msgs:
        if cleaned and cleaned[-1]["role"] == m["role"]:
            cleaned[-1]["content"] += "\n\n" + m["content"]
        else:
            cleaned.append(dict(m))
    while cleaned and cleaned[0]["role"] != "user":
        cleaned.pop(0)
    msgs = cleaned
    if images and msgs:
        msgs[-1]["attachments"] = attachments.for_model(images)
        names = ", ".join(f"„{e['name']}“ (Kennung {e['file']})" for e in stored if e["kind"] != "image")
        if names:
            msgs[-1]["content"] += f"\n\n[Angehängt: {names}. Für Folgefragen mit read_chat_file erneut lesbar.]"

    system = CHAT_SYSTEM
    joke_key = f"banter_joke_{user}_{today_local().isoformat()}"
    if user in BANTER:
        used = get_setting(session, joke_key, "0") == "1"
        system += BANTER[user].format(quota=BANTER_QUOTA_USED if used else BANTER_QUOTA_OPEN)
    if memory:
        try:
            system += memory_mod.prompt_block(session)
        except Exception:
            log.exception("Gedächtnis konnte nicht geladen werden")
    else:
        system += "\n\nGEDÄCHTNIS AUS: Der Nutzer will frisch denken. Beziehe dich nicht auf frühere Gespräche außerhalb dieses Threads."
    context_title = None
    if page and page.get("path"):
        try:
            ctx = page_context.build(session, page["path"], page.get("query") or {})
            system += page_context.as_prompt(ctx)
            context_title = ctx["title"]
        except Exception:
            log.exception("Seitenkontext fehlgeschlagen")

    def executor(name: str, args: dict[str, Any]):
        if _cancelled(request_id):
            raise ChatCancelled()
        if name == "read_chat_file":  # nur Dateien aus diesem Thread
            args = {**(args or {}), "_thread": thread_id}
        return call(session, user, name, args)

    model = llm.model_name(chat=True)
    was_cancelled = False
    try:
        try:
            answer, calls = llm.run_with_tools(system, msgs, openai_tools(True, memory=memory), executor, model=model)
        except Exception as exc:
            if not _is_model_missing(exc) or model == llm.model_name():
                raise
            log.warning("Chat-Modell %s nicht verfügbar, Rückfall auf %s", model, llm.model_name())
            model = llm.model_name()
            answer, calls = llm.run_with_tools(system, msgs, openai_tools(True, memory=memory), executor, model=model)
    except ChatCancelled:
        answer, calls = "", []
        was_cancelled = True
    except llm.LLMUnavailable as exc:
        answer, calls = f"Chat nicht verfügbar: {exc}", []
    except Exception as exc:
        log.exception("Chat fehlgeschlagen")
        answer, calls = f"Fehler bei der Anfrage an das Modell: {str(exc)[:300]}", []
    if was_cancelled or _cancelled(request_id):
        # abgebrochen: Antwort verwerfen, im Verlauf nur vermerken (Schreibwerkzeuge, die schon liefen, bleiben wirksam)
        session.add(ChatMessage(thread_id=thread_id, user=user, role="assistant", content="_Abgebrochen._"))
        session.flush()
        return {"answer": "_Abgebrochen._", "choices": [], "tool_calls": [], "model": model, "context": context_title, "cancelled": True}
    if "[[MUTTERWITZ]]" in answer:
        answer = answer.replace("[[MUTTERWITZ]]", "").rstrip()
        set_setting(session, joke_key, "1")
    session.add(ChatMessage(thread_id=thread_id, user=user, role="assistant", content=answer))
    session.flush()
    clean, cards = choices.parse(answer)
    return {"answer": clean, "choices": cards, "tool_calls": calls, "model": model, "context": context_title}
