"""Settings loaded from the stack's [tools.gw_delta_vocab] table."""

from pathlib import Path
from typing import Annotated, ClassVar, Self

from oa_configurator import CDMDatabaseConfig, PackageConfigBase, RefTo, StackConfig
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    field_validator,
    model_validator,
)

from gw_delta_vocab.paths import resolve_stack_directory


class ProfileConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    layers: tuple[str, ...] = ()
    embed_layers: tuple[str, ...] | None = Field(
        default=None,
        description="Layer IDs whose standard concepts compose embeds. Unset: every selected layer. "
        "An empty list: none, and the profile serves the configured vector store unchanged.",
    )

    @field_validator("layers", "embed_layers")
    @classmethod
    def _unique_ids(cls, layers: tuple[str, ...] | None) -> tuple[str, ...] | None:
        if layers is not None and (len(layers) != len(set(layers)) or any(not layer for layer in layers)):
            raise ValueError("Profile layer IDs must be non-empty and unique.")
        return layers

    @model_validator(mode="after")
    def _embed_selected_layers(self) -> Self:
        if self.embed_layers is not None and (unknown := set(self.embed_layers) - set(self.layers)):
            raise ValueError(f"embed_layers names layers the profile does not select: {', '.join(sorted(unknown))}.")
        return self

    @property
    def embedded_layers(self) -> tuple[str, ...]:
        """Selected layer IDs to embed, in profile order."""
        if self.embed_layers is None:
            return self.layers
        return tuple(layer for layer in self.layers if layer in self.embed_layers)


class GwDeltaVocabConfig(PackageConfigBase):
    """Configuration owned by the delta vocabulary plugin."""

    tool_name: ClassVar[str] = "gw_delta_vocab"

    layer_db: Annotated[str | None, RefTo(CDMDatabaseConfig)] = Field(
        default=None,
        description="Plugin-owned database for installed layers. Required for installation.",
    )
    state_schema: str = Field(
        default="gwdv_state",
        pattern=r"^gwdv_[a-z0-9_]+$",
        description="Schema containing the layer registry. Must start with gwdv_, "
        "the prefix that marks schemas owned by this plugin.",
    )
    profiles: dict[str, ProfileConfig] = Field(
        default_factory=lambda: {"default": ProfileConfig()},
        description="Named profiles and their ordered installed-layer IDs.",
    )

    @field_validator("profiles")
    @classmethod
    def _valid_names(cls, profiles: dict[str, ProfileConfig]) -> dict[str, ProfileConfig]:
        import re

        if any(re.fullmatch(r"[a-z][a-z0-9_-]{0,39}", name) is None for name in profiles):
            raise ValueError("Profile names must start with a lowercase letter and use lowercase letters, digits, hyphens or underscores.")
        return profiles

    profiles_dir: str | None = Field(
        default=None,
        description="Profile output directory. Relative paths resolve against the stack config file.",
    )

    serve_config: str | None = Field(
        default=None,
        description="Stack config that compose writes for serving: a copy of this config whose "
        "CDM entry points at the built profile. Must sit beside this config. Unset: compose "
        "builds the profile without swapping.",
    )

    _config_path: Path | None = PrivateAttr(default=None)

    @classmethod
    def validate_candidate(cls, config: StackConfig) -> Self:
        candidate = super().validate_candidate(config)
        candidate._config_path = config.loaded_path
        return candidate

    @property
    def profiles_path(self) -> Path | None:
        return resolve_stack_directory(self.profiles_dir, self._config_path, "profiles_dir")

    @property
    def serve_path(self) -> Path | None:
        return resolve_stack_directory(self.serve_config, self._config_path, "serve_config")
