"""Your story bank in Supabase: save drafts, review, embed, search and suggest.

Only approved stories are ever searched or suggested. Drafts are visible
only in review (and, clearly labelled, in a draft search).

Similarity is cosine similarity between embeddings: 1.0 means the same
direction (same meaning), around 0.5 means loosely related for this model.
The thresholds below were set from real scores; see docs/PLAN.md.
"""

from __future__ import annotations

import uuid
from typing import Any

from app.stories.embed import Embedder, EmbedError, as_pgvector, story_text
from app.stories.extract import DraftStory
from app.storage.supabase_store import Store

DUPLICATE_AT = 0.90  # a new draft this close to an existing story is flagged for merge
# Set from real scores on 3 Dec (14 draft stories from your resume):
# an unrelated question's best story scored 0.57; an answer retelling a
# story scored 0.79 against it and at most 0.58 against the others; a
# related question's best story beat the next by about 0.10.
USED_MIN = 0.68      # an answer this close to a story is taken to be using it
FIT_MIN = 0.62       # a story must be at least this close to a question to be suggested
BETTER_BY = 0.08     # and beat the story you used by this much on the question

STORY_ROUNDS = ("behavioural", "experience", "screening")  # rounds where every answer should be a story
SHOWN_COLUMNS = ("story_id,title,job_heading,situation,action,result,metrics,tags,source_bullets,status,"
                 "needs_detail,duplicate_of,embedding_model,created_at")


class StoryBank:
    def __init__(self, store: Store, user_id: str, embedder: Embedder | None = None):
        self.store, self.user_id = store, user_id
        self.embedder = embedder or Embedder()

    # --- reading ---------------------------------------------------------------------------

    def stories(self, status: str | None = None) -> list[dict[str, Any]]:
        eq = {"status": status} if status else None
        return self.store.select("stories", self.user_id, eq=eq, order="created_at.asc", columns=SHOWN_COLUMNS)

    def get(self, story_id: str) -> dict[str, Any] | None:
        rows = self.store.select("stories", self.user_id, eq={"story_id": story_id}, columns=SHOWN_COLUMNS)
        return rows[0] if rows else None

    def _match(self, vector: list[float], count: int, approved_only: bool) -> list[dict[str, Any]]:
        return self.store.rpc("match_stories", self.user_id, {
            "query_embedding": as_pgvector(vector), "match_count": count, "approved_only": approved_only})

    def search(self, question: str, k: int = 3, approved_only: bool = True) -> list[dict[str, Any]]:
        """The k stories closest in meaning to the question, closest first, with "similarity"."""
        return self._match(self.embedder.query(question), k, approved_only)

    def not_embedded(self, status: str | None = "approved") -> int:
        return sum(1 for s in self.stories(status) if not s.get("embedding_model"))

    # --- writing -----------------------------------------------------------------------------

    def _vector(self, story: dict[str, Any]) -> list[float] | None:
        try:
            return self.embedder.document(story_text(story))
        except EmbedError:
            return None

    def _duplicate_of(self, vector: list[float], skip: str | None = None) -> dict[str, Any] | None:
        for m in self._match(vector, 2, approved_only=False):
            if m["story_id"] != skip and m["similarity"] > DUPLICATE_AT:
                return m
        return None

    def save_drafts(self, drafts: list[DraftStory], resume_id: str | None = None) -> dict[str, Any]:
        """Save new drafts one by one. Near-copies of an existing story are flagged, not added as new.

        Returns counts: saved, flagged (for merge) and not_embedded (Ollama was down).
        """
        out = {"saved": 0, "flagged": 0, "not_embedded": 0}
        for d in drafts:
            row = {"story_id": str(uuid.uuid4()), "user_id": self.user_id, "resume_id": resume_id,
                   **d.model_dump(), "status": "draft"}
            vector = self._vector(row)
            if vector is None:
                out["not_embedded"] += 1
            else:
                dup = self._duplicate_of(vector)
                if dup:
                    row["duplicate_of"] = dup["story_id"]
                    out["flagged"] += 1
                row["embedding"], row["embedding_model"] = as_pgvector(vector), self.embedder.label
            self.store.upsert("stories", [row])
            out["saved"] += 1
        return out

    def embed_missing(self) -> tuple[int, int]:
        """Embed every story that has no numbers yet, checking each for duplicates. Returns (done, left)."""
        missing = [s for s in self.stories() if not s.get("embedding_model")]
        done = 0
        for s in missing:
            vector = self._vector(s)
            if vector is None:
                break  # Ollama is down: the rest wait for the next run
            values = {"embedding": as_pgvector(vector), "embedding_model": self.embedder.label}
            dup = self._duplicate_of(vector, skip=s["story_id"]) if s["status"] == "draft" else None
            if dup:
                values["duplicate_of"] = dup["story_id"]
            self.store.update("stories", self.user_id, {"story_id": s["story_id"]}, values)
            done += 1
        return done, len(missing) - done

    def approve(self, story_id: str) -> None:
        self.store.update("stories", self.user_id, {"story_id": story_id},
                          {"status": "approved", "duplicate_of": None})

    def edit(self, story_id: str, field: str, text: str) -> None:
        """Your own words for one field. They replace the model's, the field leaves needs_detail and the story is re-embedded."""
        story = self.get(story_id)
        if story is None:
            raise KeyError(story_id)
        if field in ("metrics", "tags"):
            value: Any = [x.strip() for x in text.split(";") if x.strip()]
        elif field in ("title", "situation", "action", "result"):
            value = text.strip()
        else:
            raise ValueError(f"cannot edit {field}")
        story[field] = value
        story["needs_detail"] = [n for n in story.get("needs_detail") or [] if not n.lower().startswith(field)]
        values = {field: value, "needs_detail": story["needs_detail"], "embedding": None, "embedding_model": None}
        vector = self._vector(story)
        if vector is not None:
            values["embedding"], values["embedding_model"] = as_pgvector(vector), self.embedder.label
        self.store.update("stories", self.user_id, {"story_id": story_id}, values)

    def delete(self, story_id: str) -> None:
        self.store.delete("stories", self.user_id, {"story_id": story_id})

    def merge(self, story_id: str) -> str:
        """Fold a flagged draft into the story it copies: its bullets and open details join that story, the draft goes."""
        draft = self.get(story_id)
        if draft is None or not draft.get("duplicate_of"):
            raise ValueError("only a story flagged as a duplicate can be merged")
        target = self.get(draft["duplicate_of"])
        if target is None:
            raise ValueError("the story it duplicates no longer exists")
        bullets = list(dict.fromkeys([*target["source_bullets"], *draft["source_bullets"]]))
        needs = list(dict.fromkeys([*(target.get("needs_detail") or []), *(draft.get("needs_detail") or [])]))
        self.store.update("stories", self.user_id, {"story_id": target["story_id"]},
                          {"source_bullets": bullets, "needs_detail": needs})
        self.delete(story_id)
        return target["story_id"]

    # --- suggestions after an interview ----------------------------------------------------------

    @staticmethod
    def _answers(values: dict[str, Any]):
        """(record, plan question, answer text) for each answered question."""
        plan = values.get("plan") or {}
        questions = {q["bank_id"]: q for q in plan.get("questions", [])}
        for record in values.get("questions") or []:
            q = questions.get(record["question_id"])
            if record["status"] != "answered" or q is None:
                continue
            answer = " ".join(t["text"] for t in values.get("transcript") or []
                              if t["speaker"] == "candidate" and t.get("question_id") == q["bank_id"]
                              and t["kind"] == "answer")
            if answer.strip():
                yield record, q, answer

    def used_stories(self, values: dict[str, Any]) -> list[dict[str, Any]]:
        """The approved story each answer retold, if any: one entry per question that used one."""
        out = []
        for record, q, answer in self._answers(values):
            used = self.search(answer, k=1)
            if used and used[0]["similarity"] >= USED_MIN:
                out.append({"question_id": q["bank_id"], "position": record["position"],
                            "story_id": used[0]["story_id"], "title": used[0]["title"],
                            "similarity": round(used[0]["similarity"], 3)})
        return out

    def suggestions(self, values: dict[str, Any]) -> list[dict[str, Any]]:
        """For each answered question: a clearly better approved story than the one used, if there is one."""
        return self.suggestions_with_reason(values)[0]

    def suggestions_with_reason(self, values: dict[str, Any]) -> tuple[list[dict[str, Any]], str | None]:
        """The suggestions, plus why there are none when the list is empty."""
        plan = values.get("plan") or {}
        round_type = plan.get("round_type") or (values.get("setup") or {}).get("round_type")
        out = []
        answered, closest = 0, 0.0
        for record, q, answer in self._answers(values):
            answered += 1
            on_question = {m["story_id"]: m for m in self.search(q["bank_text"], k=20)}
            if not on_question:
                return [], "none of your approved stories is embedded yet (run: stories embed)"
            best = max(on_question.values(), key=lambda m: m["similarity"])
            closest = max(closest, best["similarity"])
            used = self.search(answer, k=1)
            used = used[0] if used and used[0]["similarity"] >= USED_MIN else None
            if best["similarity"] < FIT_MIN or (used and used["story_id"] == best["story_id"]):
                continue
            if used:
                used_score = on_question.get(used["story_id"], {}).get("similarity", 0.0)
                if best["similarity"] - used_score < BETTER_BY:
                    continue
            elif round_type not in STORY_ROUNDS:
                continue  # no story used in a product or metrics answer is normal
            bullets = ", ".join(best["source_bullets"])
            text = (f"For Q{record['position']}, your {best['title']} story ({bullets}) fits better"
                    + (f" than {used['title']}." if used else "."))
            out.append({"question_id": q["bank_id"], "position": record["position"], "story_id": best["story_id"],
                        "used_story_id": used["story_id"] if used else None,
                        "similarity": round(best["similarity"], 3), "text": text})
        if out:
            return out, None
        if not answered:
            return [], "no question was answered"
        if closest < FIT_MIN:
            return [], (f"no story fit any question well enough (the closest scored {closest:.2f}; "
                        f"a suggestion needs {FIT_MIN:.2f})")
        return [], "no story was clearly better than the one you used"
