from __future__ import annotations

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from nakama_kun.config import find_env_file


class MemorySettings(BaseSettings):
    """Configuration settings for nakama_kun's memory system."""

    model_config = SettingsConfigDict(
        env_file=find_env_file(),
        env_file_encoding="utf-8",
        extra="ignore",
    )


    memory_enabled: bool = Field(
        default=True, validation_alias="MEMORY_ENABLED"
    )
    memory_db_path: str = Field(
        default="nakama_memory.db", validation_alias="MEMORY_DB_PATH"
    )
    memory_vector_db_path: str = Field(
        default=".nakama_memory_vectors", validation_alias="MEMORY_VECTOR_DB_PATH"
    )
    memory_retention_days: int = Field(
        default=90, ge=0, validation_alias="MEMORY_RETENTION_DAYS"
    )
    """Records older than this many days are deleted from SQLite and the vector store together. 0 keeps them forever."""
    memory_max_records: int = Field(
        default=500, ge=0, validation_alias="MEMORY_MAX_RECORDS"
    )
    """Newest-N cap per record kind and workspace, applied to both stores. 0 means no cap."""
    memory_cache_max_entries: int = Field(
        default=128, ge=1, validation_alias="MEMORY_CACHE_MAX_ENTRIES"
    )
    """Upper bound on the in-process retrieval cache (least recently used entries are evicted)."""
