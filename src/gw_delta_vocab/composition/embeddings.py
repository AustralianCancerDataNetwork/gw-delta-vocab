"""Stage a profile-owned embedding store using the host's registered model."""

import hashlib
from collections.abc import Sequence
from contextlib import closing
from dataclasses import dataclass
from itertools import batched
from pathlib import Path

from groundworkers.plugins import GroundworkersError
from omop_alchemy.cdm.query import ConceptFilter
from omop_emb import EmbeddingWriterInterface, MetricType
from omop_emb.backends import open_vector_store_reader, open_vector_store_writer
from omop_llm.providers import canonical_model_name

from gw_delta_vocab.adapters.host import open_host_config
from gw_delta_vocab.adapters.layer_db import duckdb_file
from gw_delta_vocab.composition.bootstrap import DuckDBBootstrap, check_no_wal
from gw_delta_vocab.files import cached_sha256
from gw_delta_vocab.lock import VectorIdentity


@dataclass(frozen=True)
class EmbeddingPlan:
    concepts: tuple[int, ...]
    retired: tuple[int, ...]
    source: Path | None = None
    identity: VectorIdentity | None = None


def plan_embeddings(app, concepts: Sequence[int], retired: Sequence[int]) -> EmbeddingPlan:
    """Find a supported local vector source and record inputs to the profile hash."""
    ids = tuple(sorted(concepts))
    retirements = tuple(sorted(retired))
    model, store = app.embedding_model, app.vector_store
    if (not ids and not retirements) or model is None or store is None:
        return EmbeddingPlan(ids, retirements)
    source = duckdb_file(store.database.connection.url)
    if source is None:
        return EmbeddingPlan(ids, retirements)
    check_no_wal(source)
    if not source.is_file():
        raise GroundworkersError("NOT_FOUND", "The configured vector store does not exist.", target=store.name)
    identity = VectorIdentity(
        model=canonical_model_name(model.provider.provider, model.model),
        provider=model.provider.provider, dimensions=model.embedding_dim,
        document_prefix_sha256=hashlib.sha256((model.document_prefix or "").encode()).hexdigest(),
        store_sha256=cached_sha256(source),
    )
    return EmbeddingPlan(ids, retirements, source, identity)


def prepare_embeddings(plan: EmbeddingPlan, destination: Path) -> None:
    """Copy and verify the source vector database before opening a profile writer."""
    if plan.source is not None and plan.identity is not None:
        DuckDBBootstrap().prepare(plan.source, destination, plan.identity.store_sha256)


def populate_embeddings(plan: EmbeddingPlan, config: Path) -> None:
    """Write vector batches for selected layer IDs and remove retired candidates."""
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
            for concepts in batched(plan.concepts, 1000):
                scope = ConceptFilter(concept_ids=concepts, require_standard=True, require_active=True)
                for batch in writer.get_concepts_requiring_embedding_batched(concept_filter=scope, batch_size=32):
                    writer.embed_and_upsert_concepts(
                        concept_ids=tuple(batch),
                        concept_texts=tuple(row.concept_name for row in batch.values()),
                        concept_meta=batch,
                    )
                if writer.count_concepts_requiring_embedding(concept_filter=scope):
                    raise GroundworkersError("QUERY_ERROR", "Some profile concepts are missing vectors.", target="embeddings")
            if plan.retired:
                writer.delete_concept_embeddings(plan.retired)
