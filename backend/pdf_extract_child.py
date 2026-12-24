"""Subprocesso isolado para extração de texto/OCR de um único PDF."""
import argparse
import json
from pathlib import Path

from config import bootstrap_paths

bootstrap_paths()

from pages import extract_pdf_pages


def main():
    parser = argparse.ArgumentParser(description='Extrai páginas de um PDF para o cache local.')
    parser.add_argument('pdf_path', type=Path)
    parser.add_argument('cache_dir', type=Path)
    parser.add_argument('--models', type=Path, default=None)
    args = parser.parse_args()
    pages = extract_pdf_pages(args.pdf_path, args.cache_dir, models_dir=args.models)
    print(json.dumps({'pages': len(pages)}))


if __name__ == '__main__':
    main()
