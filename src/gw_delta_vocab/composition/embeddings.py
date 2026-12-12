"""Stage a profile-owned embedding store using the host's registered model."""

import hashlib
from collections.abc import Iterator, Sequence
from contextlib import closing
from dataclasses import dataclass
from itertools import batched, chain
from pathlib import Path

from groundworkers.plugins import GroundworkersError
from numpy.typing import NDArray
from omop_alchemy.cdm.query import ConceptFilter
from omop_emb import ConceptEmbeddingRecord, EmbeddingWriterInterface, MetricType
from omop_emb.backends import open_vector_store_reader, open_vector_store_writer
from omop_llm.providers import canonical_model_name

from gw_delta_vocab.adapters.host import open_host_config
from gw_delta_vocab.adapters.layer_db import duckdb_file
from gw_delta_vocab.composition.bootstrap import DuckDBBootstrap, check_no_wal
from gw_delta_vocab.files import cached_sha256
from gw_delta_vocab.lock import VectorIdentity

EmbeddedBatch = tuple[Sequence[ConceptEmbeddingRecord], NDArray]
_SCOPE_SIZE = 1000
_BATCH_SIZE = 256


@dataclass(frozen=True)
class EmbeddingPlan:
    """Vector work for one profile.

    ``concepts`` come from the embedded ``layers``; ``remove_ids`` excludes
    retired host concepts and concepts supplied only by unembedded layers.
    ``unembedded`` counts the standard concepts of selected layers left out of
    the profile vector store.
    Without an ``identity`` the profile serves the configured store unchanged.
    """

    concepts: tuple[int, ...]
    remove_ids: tuple[int, ...]
    source: Path | None = None
    identity: VectorIdentity | None = None
    layers: tuple[str, ...] = ()
    unembedded: int = 0


def plan_embeddings(app, concepts: Sequence[int], remove_ids: Sequence[int]) -> EmbeddingPlan:
    """Find a supported local vector source and record inputs to the profile hash."""
    ids = tuple(sorted(set(concepts)))
    removals = tuple(sorted(set(remove_ids)))
    model, store = app.embedding_model, app.vector_store
    if (not ids and not removals) or model is None or store is None:
        return EmbeddingPlan(ids, removals)
    source = duckdb_file(store.database.connection.url)
    if source is None:
        return EmbeddingPlan(ids, removals)
    check_no_wal(source)
    if not source.is_file():
        raise GroundworkersError("NOT_FOUND", "The configured vector store does not exist.", target=store.name)
    identity = VectorIdentity(
        model=canonical_model_name(model.provider.provider, model.model),
        provider=model.provider.provider, dimensions=model.embedding_dim,
        document_prefix_sha256=hashlib.sha256((model.document_prefix or "").encode()).hexdigest(),
        store_sha256=cached_sha256(source),
    )
    return EmbeddingPlan(ids, removals, source, identity)


def prepare_embeddings(plan: EmbeddingPlan, destination: Path) -> None:
    """Copy and verify the source vector database before opening a profile writer."""
    if plan.source is not None and plan.identity is not None:
        DuckDBBootstrap().prepare(plan.source, destination, plan.identity.store_sha256)


def populate_embeddings(plan: EmbeddingPlan, config: Path) -> None:
    """Write selected layer vectors and remove excluded concept IDs.

    Writes defer index maintenance and the store rebuilds its index once at the
    end: DuckDB VSS rebuilds the whole HNSW index after every undeferred write.
    """
    if plan.identity is None:
        return
    with open_host_config(config) as app:
        if app.vector_store is None or app.embedding_model is None:
            raise GroundworkersError("INVALID_INPUT", "The profile has no model or vector store.", target="embeddings")
        with closing(open_vector_store_reader(app.vector_store)) as reader:
            found = [
                row for row in reader.get_registered_models()
                if row.model_name == plan.identity.model and row.provider_type == plan.identity.provider
            ]
        if len(found) != 1:
            raise GroundworkersError(
                "NOT_FOUND", "The configured model must already be registered in the vector store.",
                target=plan.identity.model,
            )
        record, = found
        if plan.identity.dimensions is not None and plan.identity.dimensions != record.dimensions:
            raise GroundworkersError(
                "INVALID_INPUT", "Configured model dimensions do not match the vector store registry.",
                target=record.model_name,
            )
        with closing(open_vector_store_writer(app.vector_store)) as backend:
            writer = EmbeddingWriterInterface(
                backend, record.metric_type or MetricType.COSINE, app.embedding_model,
                cdm_session_factory=app.cdm_session_factory,
            )
            batches = _embedded_batches(writer, plan.concepts)
            first = next(batches, None)
            if first is None and not plan.remove_ids:
                return
            if plan.remove_ids:
                backend.delete_embeddings(
                    model_name=writer.canonical_model_name, concept_ids=plan.remove_ids, defer_index_update=True,
                )
            writer.bulk_upsert_concept_embeddings(
                chain(() if first is None else (first,), batches), disable_progress=True,
            )
            for concepts in batched(plan.concepts, _SCOPE_SIZE):
                if writer.count_concepts_requiring_embedding(concept_filter=_scope(concepts)):
                    raise GroundworkersError("QUERY_ERROR", "Some profile concepts are missing vectors.", target="embeddings")


def _scope(concepts: Sequence[int]) -> ConceptFilter:
    return ConceptFilter(concept_ids=tuple(concepts), require_standard=True, require_active=True)


def _embedded_batches(writer: EmbeddingWriterInterface, concepts: Sequence[int]) -> Iterator[EmbeddedBatch]:
    """Embed concepts that lack a current vector, one bounded scope at a time."""
    for scope in batched(concepts, _SCOPE_SIZE):
        for batch in writer.get_concepts_requiring_embedding_batched(concept_filter=_scope(scope), batch_size=_BATCH_SIZE):
            yield writer.embed_concepts(
                concept_ids=tuple(batch),
                concept_texts=tuple(row.concept_name for row in batch.values()),
                concept_meta=batch,
            )
