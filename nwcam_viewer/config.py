"""設定ファイル (config.toml) のロード。"""
from __future__ import annotations

import tomllib
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    data_roots: list[str] = Field(default_factory=list)
    cache_dir: str = "./cache"
    thumb_max_side: int = 480
    thumb_quality: int = 70
    tz_display: str = "Asia/Tokyo"
    active_gap_threshold: int = 30


def load_settings(path: str | Path = "config.toml") -> tuple[Settings, Path]:
    """config.toml をロードして Settings と「設定ファイルのあるディレクトリ」を返す。

    data_roots / cache_dir に相対パスが入っているケースを、呼び出し側が
    設定ファイル基準で resolve できるよう、ディレクトリも併せて返す。
    """
    p = Path(path).resolve()
    with p.open("rb") as f:
        data = tomllib.load(f)
    return Settings(**data), p.parent
