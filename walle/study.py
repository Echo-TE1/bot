"""Study helper: saved notes per subject, and quizzes made from them.

A quiz is made once from the notes (one request to Gemini), stored, and then run question by question: July only relays what is stored and
grades the answers, so the questions and the right answers can't drift while the chat goes on. The running quiz is kept in the database,
so a restart doesn't lose it.
"""
from __future__ import annotations

import difflib
import logging
import re
import time
import unicodedata

from google.genai import types

log = logging.getLogger("walle.study")

MAX_SUBJECTS = 30
MAX_NOTE_CHARS = 20_000
MAX_QUESTIONS = 15

_STRING, _OBJECT, _ARRAY, _BOOL = types.Type.STRING, types.Type.OBJECT, types.Type.ARRAY, types.Type.BOOLEAN
QUIZ_SCHEMA = types.Schema(type=_OBJECT, properties={"questions": types.Schema(type=_ARRAY, items=types.Schema(type=_OBJECT, properties={
    "question": types.Schema(type=_STRING), "answer": types.Schema(type=_STRING), "explanation": types.Schema(type=_STRING)},
    required=["question", "answer"]))}, required=["questions"])
GRADE_SCHEMA = types.Schema(type=_OBJECT, properties={"correct": types.Schema(type=_BOOL), "feedback": types.Schema(type=_STRING)}, required=["correct"])
TEXT_SCHEMA = types.Schema(type=_OBJECT, properties={"text": types.Schema(type=_STRING)}, required=["text"])

QUIZ_RULES = ("You write quiz questions for a school student. Use ONLY the notes you are given (unless the notes say there are none and you are told to use general school "
              "knowledge). Ask short-answer questions that can be answered in a few words or one short sentence; mix remembering facts with understanding. "
              "Never repeat a question. Keep names, terms and Japanese exactly as in the notes; for Japanese vocabulary ask for the meaning or the reading, "
              "whichever the notes teach. 'answer' is the expected answer in as few words as possible, 'explanation' is one short sentence that comes from the notes.")
GRADE_RULES = ("You grade one answer in a school quiz. Accept an answer that means the same as the expected one: synonyms, spelling slips, different word order, "
               "kana versus kanji, a shorter version that still names the key idea. Mark it wrong when the key idea is missing or contradicted. Be fair, not generous. "
               "'feedback' is at most one short sentence, only needed when it is wrong.")


def key_of(subject: str) -> str:
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", str(subject or "")).casefold()).strip()


def _squash(text: str) -> str:
    return re.sub(r"[\W_]+", "", unicodedata.normalize("NFKC", str(text or "")).casefold())


def quick_grade(expected: str, answer: str) -> bool | None:
    """True or False when the answer is clearly right or clearly empty; None when a closer look is needed."""
    a, e = _squash(answer), _squash(expected)
    if not a or a in ("skip", "idk", "dontknow", "passs", "わからない", "分からない", "パス"):
        return False
    if a == e or (len(e) >= 3 and e in a and len(a) <= len(e) * 3):
        return True
    if difflib.SequenceMatcher(None, a, e).ratio() >= 0.92:
        return True
    return None


class Study:
    def __init__(self, notes_collection, quiz_collection):
        self.notes_db = notes_collection
        self.quiz_db = quiz_collection
        self.notes: dict[str, dict] = {}      # key -> {"_id", "subject", "text", "at"}
        self.quiz: dict | None = None         # {"_id": "active", "subject", "questions": [...], "index", "score", "log"}

    async def load(self):
        try:
            self.notes = {n["_id"]: n for n in await self.notes_db.find({}).to_list(length=MAX_SUBJECTS * 2)}
            self.quiz = await self.quiz_db.find_one({"_id": "active"})
        except Exception as exc:
            log.warning("Could not load study data (%s)", type(exc).__name__)

    # --- notes -----------------------------------------------------------------------

    def find(self, subject: str) -> dict | None:
        """The saved notes best matching a subject name: exact, then starts-with or contains, then a close spelling."""
        key = key_of(subject)
        if not key:
            return None
        if key in self.notes:
            return self.notes[key]
        for test in (lambda k: k.startswith(key) or key.startswith(k), lambda k: key in k or k in key):
            hits = [n for k, n in self.notes.items() if test(k)]
            if len(hits) == 1:
                return hits[0]
        close = difflib.get_close_matches(key, list(self.notes), n=1, cutoff=0.78)
        return self.notes[close[0]] if close else None

    async def save(self, subject: str, text: str, append: bool = False) -> str:
        subject = " ".join(str(subject or "").split())[:60]
        text = str(text or "").strip()
        if not subject:
            return "Which subject are these notes for?"
        if len(text) < 10:
            return "There's nothing to save: the notes are empty."
        existing = self.find(subject)
        key = existing["_id"] if existing else key_of(subject)
        if existing and append:
            text = (existing["text"].rstrip() + "\n\n" + text)
        if len(text) > MAX_NOTE_CHARS:
            text = text[:MAX_NOTE_CHARS]
            clipped = True
        else:
            clipped = False
        if key not in self.notes and len(self.notes) >= MAX_SUBJECTS:
            return f"I already hold notes for {MAX_SUBJECTS} subjects. Delete one first."
        note = {"_id": key, "subject": existing["subject"] if existing else subject, "text": text, "at": time.time()}
        self.notes[key] = note
        try:
            await self.notes_db.replace_one({"_id": key}, note, upsert=True)
        except Exception as exc:
            log.warning("Could not save study notes (%s)", type(exc).__name__)
            return "I couldn't save those notes just now (database problem)."
        return f"Saved {len(text)} characters of notes for {note['subject']}" + (" (the end was cut: notes are limited to 20,000 characters)." if clipped else ".")

    async def delete(self, subject: str) -> str:
        note = self.find(subject)
        if not note:
            return f"I have no notes for {subject}."
        self.notes.pop(note["_id"], None)
        try:
            await self.notes_db.delete_one({"_id": note["_id"]})
        except Exception as exc:
            log.warning("Could not delete study notes (%s)", type(exc).__name__)
        return f"Deleted the notes for {note['subject']}."

    def listing(self) -> list[str]:
        return [f"{n['subject']} ({len(n['text'])} characters)" for n in sorted(self.notes.values(), key=lambda n: n["subject"].casefold())]

    # --- quizzes ---------------------------------------------------------------------

    async def _store_quiz(self):
        try:
            if self.quiz is None:
                await self.quiz_db.delete_one({"_id": "active"})
            else:
                await self.quiz_db.replace_one({"_id": "active"}, self.quiz, upsert=True)
        except Exception as exc:
            log.warning("Could not store the quiz (%s)", type(exc).__name__)

    async def make_questions(self, voice, subject: str, notes: str, count: int) -> list[dict]:
        """Ask Gemini for the questions. Raises ValueError with a readable reason."""
        count = max(1, min(int(count or 5), MAX_QUESTIONS))
        material = notes.strip()[:24_000]
        if material:
            prompt = f"Subject: {subject}\nWrite {count} questions from these notes:\n\n{material}"
        else:
            prompt = f"Subject: {subject}\nThere are no notes. Write {count} questions of standard school level for this subject."
        try:
            data = await voice.vision_json([prompt], QUIZ_SCHEMA, QUIZ_RULES, temperature=0.4, max_tokens=6000, timeout=60)
        except Exception as exc:
            raise ValueError(f"I couldn't make the questions ({exc})")
        out, seen = [], set()
        for item in data.get("questions") or []:
            if not isinstance(item, dict):
                continue
            q, a = " ".join(str(item.get("question") or "").split()), " ".join(str(item.get("answer") or "").split())
            if q and a and key_of(q) not in seen:
                seen.add(key_of(q))
                out.append({"q": q[:300], "a": a[:200], "why": " ".join(str(item.get("explanation") or "").split())[:240]})
        if not out:
            raise ValueError("I couldn't make any questions from that")
        return out[:count]

    async def start(self, subject: str, questions: list[dict]) -> str:
        self.quiz = {"_id": "active", "subject": subject, "questions": questions, "index": 0, "score": 0, "log": [], "at": time.time()}
        await self._store_quiz()
        return self.current_line()

    def current_line(self) -> str:
        z = self.quiz
        return f"Question {z['index'] + 1} of {len(z['questions'])}: {z['questions'][z['index']]['q']}"

    async def answer(self, voice, text: str) -> dict:
        """Grade the answer to the current question and move on. Returns {"correct", "expected", "why", "feedback", "next", "done", "score", "total"}."""
        z = self.quiz
        item = z["questions"][z["index"]]
        verdict, feedback = quick_grade(item["a"], text), ""
        checked = verdict is not None
        if verdict is None:
            try:
                data = await voice.vision_json([f"Question: {item['q']}\nExpected answer: {item['a']}\nStudent's answer: {text}"], GRADE_SCHEMA, GRADE_RULES,
                                               temperature=0.0, max_tokens=300, timeout=30)
                verdict, feedback, checked = bool(data.get("correct")), " ".join(str(data.get("feedback") or "").split())[:200], True
            except Exception:
                verdict = difflib.SequenceMatcher(None, _squash(text), _squash(item["a"])).ratio() >= 0.75     # Gemini unavailable: a close spelling still counts
        z["score"] += 1 if verdict else 0
        z["log"].append({"q": item["q"], "a": item["a"], "said": str(text)[:200], "ok": bool(verdict)})
        z["index"] += 1
        done = z["index"] >= len(z["questions"])
        result = {"correct": bool(verdict), "expected": item["a"], "why": item.get("why", ""), "feedback": feedback, "checked_by_ai": checked,
                  "done": done, "score": z["score"], "total": len(z["questions"]), "next": None, "missed": [e for e in z["log"] if not e["ok"]]}
        if done:
            self.quiz = None
        else:
            result["next"] = self.current_line()
        await self._store_quiz()
        return result

    async def stop(self) -> str:
        if not self.quiz:
            return "There's no quiz running."
        z, self.quiz = self.quiz, None
        await self._store_quiz()
        return f"Stopped the {z['subject']} quiz after {z['index']} of {len(z['questions'])} questions ({z['score']} right)."

    def active_note(self) -> str | None:
        """What July should know on every message while a quiz is running."""
        z = self.quiz
        if not z or time.time() - z.get("at", 0) > 6 * 3600:
            return None
        return (f"A {z['subject']} quiz is running. {self.current_line()} If their message is an answer to it (or 'skip', 'I don't know'), call answer_quiz with their words "
                "exactly as written; if they want to stop, call stop_quiz. If the message has nothing to do with the quiz, answer it normally and leave the quiz open. "
                "Never grade or reveal an answer yourself.")
