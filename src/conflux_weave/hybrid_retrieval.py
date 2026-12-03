"""Traceable S1.3 BM25 + LanceDB + RRF + rerank pipeline."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import json
from pathlib import Path
import re
from threading import RLock
from typing import Any
import logging

from conflux_weave.indexing import LanceDBDenseIndex
from conflux_weave.provider import (
    OpenAICompatibleEmbeddingAdapter,
    OpenAICompatibleRerankerAdapter,
    ProviderPortError,
)
from conflux_weave.retrieval import (
    BM25Retriever,
    RetrievalDocument,
    RetrievalHit,
    RetrievalQueryResult,
    RetrievalStrategy,
    reciprocal_rank_fusion,
)

logger = logging.getLogger(__name__)


class PartialIndexError(RuntimeError):
    def __init__(self, error: Exception, added_count: int, embedding_artifacts: list[dict[str, str]]) -> None:
        super().__init__(str(error))
        self.added_count = added_count
        self.embedding_artifacts = embedding_artifacts


@dataclass(frozen=True, slots=True)
class HybridRetrievalRun:
    query: str
    bm25: RetrievalQueryResult
    dense: RetrievalQueryResult
    hybrid: RetrievalQueryResult
    final: RetrievalQueryResult
    rerank_status: str
    embedding_request_artifact: str
    embedding_response_artifact: str
    rerank_request_artifact: str | None
    rerank_response_artifact: str | None
    rerank_error_code: str | None = None
    dense_unavailable_reason: str | None = None


class HybridRetrievalPipeline:
    def __init__(
        self,
        documents: tuple[RetrievalDocument, ...],
        dense_index: LanceDBDenseIndex | None,
        embedding: OpenAICompatibleEmbeddingAdapter | None,
        reranker: OpenAICompatibleRerankerAdapter | None,
        *,
        inactive_document_ids: Callable[[], set[str]] | None = None,
        refresh_documents: Callable[[], tuple[RetrievalDocument, ...] | None] | None = None,
    ) -> None:
        self.documents = documents
        self.document_by_id = {document.document_id: document for document in documents}
        self.bm25 = BM25Retriever(documents) if documents else None
        self.dense_index = dense_index
        self.embedding = embedding
        self.reranker = reranker
        self._inactive_document_ids = inactive_document_ids
        self._refresh_documents = refresh_documents
        self._index_lock = RLock()

    @property
    def can_index(self) -> bool:
        return self.dense_index is not None and self.embedding is not None

    def inactive_document_ids(self) -> set[str]:
        return self._inactive_document_ids() if self._inactive_document_ids else set()

    @classmethod
    def _normalize_id(cls, identifier: str) -> set[str]:
        text = str(identifier or "").strip()
        if not text:
            return set()
        variants = {text}
        lower = text.lower()
        variants.add(lower)

        if "#" in lower:
            variants.add(lower.split("#", 1)[0])

        for item in list(variants):
            if Path(item).suffix in {".pdf", ".md", ".markdown", ".txt"}:
                variants.add(Path(item).stem)

        for item in list(variants):
            unprefixed = re.sub(r"^(?:doc|document|paper|snap|snapshot)[-_]", "", item)
            if unprefixed:
                variants.add(unprefixed)

        for item in list(variants):
            unversioned = re.sub(r"v\d+$", "", item)
            if unversioned:
                variants.add(unversioned)

        return {v for v in variants if v}

    @classmethod
    def _scope_keys(cls, document: RetrievalDocument) -> tuple[str, ...]:
        locator = document.locator if isinstance(document.locator, dict) else {}
        return (
            document.document_id,
            document.source_snapshot_id or "",
            str(locator.get("document_id") or ""),
            str(locator.get("paper_id") or ""),
            str(locator.get("source_id") or ""),
            str(locator.get("snapshot_id") or ""),
            str(locator.get("filename") or ""),
            str(locator.get("file_name") or ""),
            str(locator.get("relative_path") or ""),
        )

    @staticmethod
    def _owner(document: RetrievalDocument) -> str:
        return (document.locator or {}).get("document_id") or document.source_snapshot_id or document.document_id

    @staticmethod
    def _is_active(document: RetrievalDocument, inactive: set[str]) -> bool:
        locator = document.locator or {}
        return not inactive.intersection((document.document_id, document.source_snapshot_id, locator.get("document_id")))

    def resolve_scope(
        self, document_ids: tuple[str, ...] | list[str] | None
    ) -> tuple[RetrievalDocument, ...]:
        """Resolve user-facing document IDs to the indexed chunks they own."""
        if self._refresh_documents is not None:
            with self._index_lock:
                refreshed = self._refresh_documents()
                if refreshed is not None:
                    self.documents = refreshed
                    self.document_by_id = {doc.document_id: doc for doc in refreshed}
                    self.bm25 = BM25Retriever(refreshed) if refreshed else None
                    if self.dense_index is not None:
                        self.dense_index.refresh()
        inactive = self.inactive_document_ids()
        eligible = self.documents
        if inactive:
            eligible = tuple(doc for doc in eligible if self._is_active(doc, inactive))
        if not document_ids:
            return eligible
        candidates = tuple((doc, self._scope_keys(doc)) for doc in self.documents)
        matched_ids: set[str] = set()
        for item in dict.fromkeys(document_ids):
            requested = str(item or "").strip()
            if not requested:
                continue
            exact = tuple(doc for doc, keys in candidates if requested in keys)
            if exact:
                matches = exact
            else:
                variants = self._normalize_id(requested)
                matches = tuple(
                    doc for doc, keys in candidates
                    if any(self._normalize_id(key) & variants for key in keys if key)
                )
            if len({self._owner(doc) for doc in matches}) == 1:
                matched_ids.update(doc.document_id for doc in matches)
        return tuple(doc for doc in eligible if doc.document_id in matched_ids)

    def add_sparse_documents(self, documents: tuple[RetrievalDocument, ...]) -> None:
        with self._index_lock:
            new_documents = tuple(document for document in documents if document.document_id not in self.document_by_id)
            if new_documents:
                self.documents += new_documents
                self.document_by_id.update((document.document_id, document) for document in new_documents)
                self.bm25 = BM25Retriever(self.documents)

    def add_documents(
        self,
        documents: tuple[RetrievalDocument, ...],
        *,
        batch_size: int = 10,
        producer_step_id: str = "step-library-incremental-index",
    ) -> dict[str, Any]:
        """Publish each completed embedding batch so retries can resume by chunk ID."""
        if batch_size <= 0:
            raise ValueError("batch_size must be positive")
        if not documents:
            raise ValueError("documents must not be empty")
        requested_ids = tuple(document.document_id for document in documents)
        if len(set(requested_ids)) != len(requested_ids):
            raise ValueError("document_id values must be unique")
        with self._index_lock:
            if self.dense_index is None or self.embedding is None:
                raise RuntimeError("向量索引服务未配置")
            indexed_ids = self.dense_index.existing_chunk_ids(requested_ids)
            pending = tuple(document for document in documents if document.document_id not in indexed_ids)
            added_count = 0
            update: dict[str, Any] = {"status": "already_indexed"}
            artifacts: list[dict[str, str]] = []
            for start in range(0, len(pending), batch_size):
                batch = pending[start:start + batch_size]
                try:
                    embedded = self.embedding.embed(
                        [document.text for document in batch],
                        producer_step_id=f"{producer_step_id}-{start // batch_size:04d}",
                    )
                    update = self.dense_index.add(batch, tuple(embedded.vectors))
                except (OSError, RuntimeError, ValueError) as error:
                    if not added_count:
                        raise
                    raise PartialIndexError(error, added_count, artifacts) from error
                added_count += len(batch)
                artifacts.append({
                    "request": embedded.request_artifact.artifact_id,
                    "response": embedded.response_artifact.artifact_id,
                })
            self.add_sparse_documents(documents)
            return {**update, "added_count": added_count, "embedding_artifacts": artifacts}

    def remove_documents(self, document_ids: tuple[str, ...]) -> dict[str, Any]:
        """Remove indexed chunks and rebuild the sparse view from the survivors."""
        ids = tuple(dict.fromkeys(str(item) for item in document_ids if str(item)))
        if not ids:
            return {"status": "already_absent", "deleted_count": 0}
        with self._index_lock:
            existing = set(self.document_by_id)
            removed = tuple(item for item in ids if item in existing)
            if not removed:
                return {"status": "already_absent", "deleted_count": 0}
            remaining = tuple(document for document in self.documents if document.document_id not in set(removed))
            result = self.dense_index.delete(removed) if self.dense_index else {"status": "published"}
            self.documents = remaining
            self.document_by_id = {document.document_id: document for document in remaining}
            self.bm25 = BM25Retriever(remaining) if remaining else None
            return {**result, "deleted_count": len(removed)}

    def search(
        self,
        query: str,
        *,
        sparse_k: int = 50,
        dense_k: int = 50,
        fusion_k: int = 30,
        rerank_k: int = 12,
        document_ids: tuple[str, ...] | list[str] | None = None,
    ) -> HybridRetrievalRun:
        if not query.strip():
            raise ValueError("query must not be empty")
        scoped_documents = self.resolve_scope(document_ids)
        if not scoped_documents:
            empty = RetrievalQueryResult(query, RetrievalStrategy.HYBRID, ())
            return HybridRetrievalRun(
                query,
                RetrievalQueryResult(query, RetrievalStrategy.BM25, ()),
                RetrievalQueryResult(query, RetrievalStrategy.DENSE, ()),
                empty,
                empty,
                "scope_empty" if document_ids else "corpus_empty",
                "",
                "",
                None,
                None,
            )
        with self._index_lock:
            scoped_bm25 = self.bm25 if self.bm25 and scoped_documents == self.documents else BM25Retriever(scoped_documents)
            bm25 = scoped_bm25.search(query, top_k=min(sparse_k, len(scoped_documents)))
        dense_where = None
        if document_ids or scoped_documents != self.documents:
            dense_where = self.chunk_scope_where(scoped_documents)
        dense = RetrievalQueryResult(query, RetrievalStrategy.DENSE, ())
        request_ref, response_ref = "", ""
        failure = None
        if self.dense_index is None or self.dense_index.table is None:
            failure = "dense_index_unavailable"
        elif self.embedding is None:
            failure = "embedding_not_configured"
        else:
            try:
                embedded = self.embedding.embed([query], producer_step_id="s1-query-embedding")
                request_ref, response_ref = embedded.request_artifact.artifact_id, embedded.response_artifact.artifact_id
                with self._index_lock:
                    dense = self.dense_index.search(
                        embedded.vectors[0],
                        top_k=min(dense_k, len(scoped_documents)),
                        where=dense_where,
                    )
            except ProviderPortError as exc:
                request_ref, response_ref = exc.request_artifact_ref or "", exc.response_artifact_ref or ""
                failure = exc.code
            except (RuntimeError, ValueError, OSError):
                failure = "dense_index_search_failed"
                logger.exception("Dense text retrieval failed")
        if failure is not None:
            return HybridRetrievalRun(
                query, bm25, dense, bm25, bm25, "degraded_to_bm25",
                request_ref, response_ref, None, None, dense_unavailable_reason=failure,
            )
        with self._index_lock:
            eligible_ids = {doc.document_id for doc in scoped_documents}
            dense = RetrievalQueryResult(
                dense.query, dense.strategy,
                tuple(hit for hit in dense.hits if hit.document_id in eligible_ids and hit.document_id in self.document_by_id),
            )
            hybrid = reciprocal_rank_fusion(bm25, dense, top_k=fusion_k)
            candidates = [self.document_by_id[hit.document_id] for hit in hybrid.hits if hit.document_id in self.document_by_id]
        if not candidates or self.reranker is None:
            return HybridRetrievalRun(
                query,
                bm25,
                dense,
                hybrid,
                hybrid,
                "skipped_no_candidates" if not candidates else "skipped_not_configured",
                request_ref,
                response_ref,
                None,
                None,
            )
        try:
            reranked = self.reranker.rerank(query, [item.text for item in candidates], top_n=min(rerank_k, len(candidates)), producer_step_id="s1-query-rerank")
            final_hits = tuple(
                RetrievalHit(candidates[index].document_id, score, rank, candidates[index].source_snapshot_id, candidates[index].locator)
                for rank, (index, score) in enumerate(zip(reranked.ranked_indices, reranked.scores), 1)
            )
            final = RetrievalQueryResult(query, RetrievalStrategy.HYBRID, final_hits)
            return HybridRetrievalRun(query, bm25, dense, hybrid, final, "reranked", request_ref, response_ref, reranked.request_artifact.artifact_id, reranked.response_artifact.artifact_id)
        except ProviderPortError as exc:
            return HybridRetrievalRun(query, bm25, dense, hybrid, hybrid, "degraded_to_hybrid", request_ref, response_ref, exc.request_artifact_ref, exc.response_artifact_ref, exc.code)

    @staticmethod
    def chunk_scope_where(documents: tuple[RetrievalDocument, ...]) -> str:
        if not documents:
            return "false"
        escaped = ", ".join(json.dumps(document.document_id) for document in documents)
        return f"chunk_id IN ({escaped})"
