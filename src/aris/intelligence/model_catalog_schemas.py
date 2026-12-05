"""A provider catalogue helps choose a model; it does not authorize inference or saving."""

from dataclasses import dataclass, field
from uuid import UUID

from pydantic import Field, SecretStr

from aris.intelligence.model_schemas import ModelConnection, ModelContract


class ReadModelCatalog(ModelContract):
    connection_id: UUID
    expected_version: int = Field(ge=1, strict=True)


class ModelCatalogEntry(ModelContract):
    id: str = Field(min_length=1, max_length=256, pattern=r"^[^\s\x00-\x1f]+$")
    label: str = Field(min_length=1, max_length=256)


class ProviderModelCatalog(ModelContract):
    models: tuple[ModelCatalogEntry, ...] = Field(max_length=128)
    truncated: bool = Field(default=False, strict=True)


class ModelCatalogView(ProviderModelCatalog):
    connection_id: UUID
    connection_version: int = Field(ge=1, strict=True)


@dataclass(frozen=True)
class CatalogConnection:
    id: UUID
    owner_id: UUID
    actor_id: UUID
    version: int
    credential_id: UUID
    configuration: ModelConnection = field(repr=False)
    credential: SecretStr = field(repr=False)
