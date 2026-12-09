"""Groundworkers plugin that installs OMOP delta vocabularies as layers."""

from gw_delta_vocab.config import GwDeltaVocabConfig
from gw_delta_vocab.plugin import plugin

__all__ = ["GwDeltaVocabConfig", "plugin"]
