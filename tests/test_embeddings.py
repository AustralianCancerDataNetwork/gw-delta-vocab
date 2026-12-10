"""Profile vector work uses staged storage and the registered model."""

from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import MagicMock

from omop_emb import MetricType

from gw_delta_vocab.composition import embeddings
from gw_delta_vocab.lock import VectorIdentity


def test_profile_embedding_uses_only_the_selected_concepts_and_registered_model(tmp_path, monkeypatch):
    model = object()
    store = object()
    session_factory = object()
    writer = MagicMock()
    metadata = SimpleNamespace(concept_name="Layer concept")
    writer.get_concepts_requiring_embedding_batched.return_value = [{11: metadata}]
    writer.count_concepts_requiring_embedding.return_value = 0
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
        embeddings.EmbeddingPlan((11,), (12,), tmp_path / "source.duckdb", identity),
        tmp_path / "profile.toml",
    )
    constructor.assert_called_once_with(backend, MetricType.COSINE, model, cdm_session_factory=session_factory)
    scope = writer.get_concepts_requiring_embedding_batched.call_args.kwargs["concept_filter"]
    assert scope.concept_ids == (11,) and scope.require_standard and scope.require_active
    writer.embed_and_upsert_concepts.assert_called_once_with(
        concept_ids=(11,), concept_texts=("Layer concept",), concept_meta={11: metadata},
    )
    writer.delete_concept_embeddings.assert_called_once_with((12,))
    reader.close.assert_called_once()
    backend.close.assert_called_once()
