"""Configuração de diretórios e dependências locais sem caminhos fixos do computador atual."""
from dataclasses import dataclass
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    models_dir: Path
    deps_dir: Path
    ocr_dir: Path


def _env_path(name, default):
    value = os.environ.get(name, '').strip()
    return Path(value).expanduser().resolve() if value else default


def get_settings(data_dir=None, models_dir=None):
    default_data = _env_path('REPERTORIO_DATA_DIR', ROOT / 'data')
    resolved_data = Path(data_dir).expanduser().resolve() if data_dir is not None else default_data
    default_models = _env_path('REPERTORIO_MODELS_DIR', default_data)
    resolved_models = Path(models_dir).expanduser().resolve() if models_dir is not None else default_models
    deps_dir = _env_path('REPERTORIO_DEPS_DIR', ROOT / 'data' / 'runtime')
    ocr_dir = _env_path('REPERTORIO_OCR_DIR', ROOT / 'data' / 'ocr')
    return Settings(
        data_dir=resolved_data,
        models_dir=resolved_models,
        deps_dir=deps_dir,
        ocr_dir=ocr_dir,
    )


def bootstrap_paths(settings=None):
    """Acrescenta diretórios locais de pacotes ao final de sys.path (fallback após a .venv)."""
    cfg = settings or get_settings()
    for folder in (cfg.deps_dir, cfg.ocr_dir):
        if folder.is_dir():
            text = str(folder)
            if text not in sys.path:
                sys.path.append(text)
    return cfg
