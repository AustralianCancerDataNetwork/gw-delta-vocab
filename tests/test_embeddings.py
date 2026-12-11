"""Profile vector work uses staged storage and the registered model."""

from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import MagicMock

from omop_emb import MetricType

from gw_delta_vocab.composition import embeddings
from gw_delta_vocab.lock import VectorIdentity


def _populate(tmp_path, monkeypatch, writer, plan_ids=(11,), retired=(12,)):
    model = object()
    store = object()
    session_factory = object()
    reader = MagicMock()
    reader.get_registered_models.return_value = [
        SimpleNamespace(model_name="configured", provider_type="ollama", dimensions=256,
                        metric_type=MetricType.COSINE),
        SimpleNamespace(model_name="fallback", provider_type="ollama", dimensions=256,
                        metric_type=MetricType.COSINE),
    ]
    backend = MagicMock()
    constructor = MagicMock(return_value=writer)

    @contextmanager
    def open_config(config):
        assert config == tmp_path / "profile.toml"
        yield SimpleNamespace(embedding_model=model, vector_store=store, cdm_session_factory=session_factory)

    monkeypatch.setattr(embeddings, "open_host_config", open_config)
    monkeypatch.setattr(embeddings, "open_vector_store_reader", lambda _: reader)
    monkeypatch.setattr(embeddings, "open_vector_store_writer", lambda _: backend)
    monkeypatch.setattr(embeddings, "EmbeddingWriterInterface", constructor)

    identity = VectorIdentity("configured", "ollama", 256, "a" * 64, "b" * 64)
    embeddings.populate_embeddings(
        embeddings.EmbeddingPlan(plan_ids, retired, tmp_path / "source.duckdb", identity),
        tmp_path / "profile.toml",
    )
    constructor.assert_called_once_with(backend, MetricType.COSINE, model, cdm_session_factory=session_factory)
    reader.close.assert_called_once()
    backend.close.assert_called_once()
    return backend


def _writer(*batches):
    writer = MagicMock()
    writer.canonical_model_name = "configured"
    writer.get_concepts_requiring_embedding_batched.return_value = list(batches)
    writer.embed_concepts.side_effect = lambda **kwargs: (kwargs["concept_ids"], "vectors")
    written = []
    writer.bulk_upsert_concept_embeddings.side_effect = lambda batches, **_: written.extend(batches)
    writer.count_concepts_requiring_embedding.return_value = 0
    return writer, written


def test_profile_embedding_uses_only_the_selected_concepts_and_registered_model(tmp_path, monkeypatch):
    metadata = SimpleNamespace(concept_name="Layer concept")
    writer, written = _writer({11: metadata})
    backend = _populate(tmp_path, monkeypatch, writer)
    scope = writer.get_concepts_requiring_embedding_batched.call_args.kwargs["concept_filter"]
    assert scope.concept_ids == (11,) and scope.require_standard and scope.require_active
    writer.embed_concepts.assert_called_once_with(
        concept_ids=(11,), concept_texts=("Layer concept",), concept_meta={11: metadata},
    )
    assert written == [((11,), "vectors")]
    backend.delete_embeddings.assert_called_once_with(
        model_name="configured", concept_ids=(12,), defer_index_update=True,
    )


def test_profile_embedding_rebuilds_the_index_once_for_all_batches(tmp_path, monkeypatch):
    rows = [{cid: SimpleNamespace(concept_name=f"Concept {cid}")} for cid in (11, 13, 15)]
    writer, written = _writer(*rows)
    backend = _populate(tmp_path, monkeypatch, writer, plan_ids=(11, 13, 15))
    writer.bulk_upsert_concept_embeddings.assert_called_once()
    assert [ids for ids, _ in written] == [(11,), (13,), (15,)]
    writer.embed_and_upsert_concepts.assert_not_called()
    writer.upsert_concept_embeddings.assert_not_called()
    backend.upsert_embeddings.assert_not_called()


def test_profile_embedding_leaves_the_index_alone_when_nothing_changes(tmp_path, monkeypatch):
    writer, _ = _writer()
    backend = _populate(tmp_path, monkeypatch, writer, retired=())
    writer.bulk_upsert_concept_embeddings.assert_not_called()
    backend.delete_embeddings.assert_not_called()
    backend.sync_index.assert_not_called()
