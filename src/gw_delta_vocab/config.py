"""Settings loaded from the stack's [tools.gw_delta_vocab] table."""

from pathlib import Path
from typing import Annotated, ClassVar, Self

from oa_configurator import CDMDatabaseConfig, PackageConfigBase, RefTo, StackConfig
from pydantic import Field, PrivateAttr

from gw_delta_vocab.paths import resolve_descriptors_dir, resolve_stack_directory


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
    descriptors_dir: str | None = Field(
        default=None,
        description="Descriptor directory. Relative paths resolve against the stack config file.",
    )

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
    def descriptors_path(self) -> Path | None:
        """Resolve the directory while retaining the configured spelling."""
        return resolve_descriptors_dir(self.descriptors_dir, self._config_path)

    @property
    def profiles_path(self) -> Path | None:
        return resolve_stack_directory(self.profiles_dir, self._config_path, "profiles_dir")

    @property
    def serve_path(self) -> Path | None:
        return resolve_stack_directory(self.serve_config, self._config_path, "serve_config")
