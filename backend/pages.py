"""Extração por página com cache associado ao conteúdo do PDF."""
import os
import sys
import re
import json
from pathlib import Path
from concurrent.futures import ProcessPoolExecutor
from catalog import Catalog
from config import bootstrap_paths, get_settings
from library import checksum

_CFG = bootstrap_paths()
DATA = _CFG.data_dir
os.environ['OMP_THREAD_LIMIT']='1'
import pypdfium2 as pdf
api=None


def _extract_single_page(source, number, out, models_dir=None):
    global api
    doc=pdf.PdfDocument(source)
    page=doc[number]
    try:
        layer=page.get_textpage()
        text=layer.get_text_bounded()
        mode='texto'
        if len(re.findall('[A-Za-z]',text))<60:
            import tesserocr
            tess_dir = str(models_dir if models_dir is not None else get_settings().models_dir)
            if api is None:
                api=tesserocr.PyTessBaseAPI(path=tess_dir,lang='eng',psm=tesserocr.PSM.AUTO)
            scale=min(3.2,3400/max(page.get_size()))
            image=page.render(scale=scale,grayscale=True).to_pil()
            api.SetImage(image)
            api.SetSourceResolution(round(72*scale))
            text=api.GetUTF8Text()
            mode='OCR'
        elif number>0:
            # Os PDFs com camada de texto deste lote têm duas colunas.
            w,h=page.get_size()
            left=layer.get_text_bounded(0,0,w/2,h)
            right=layer.get_text_bounded(w/2,0,w,h)
            if len(left)>200 and len(right)>200 and abs(len(left)+len(right)-len(text))<len(text)*.1:
                text=left+'\n\n'+right
        tmp=out.with_suffix('.tmp')
        tmp.write_text(json.dumps([mode,text],ensure_ascii=False),encoding='utf-8')
        tmp.replace(out)
        return mode, text
    finally:
        page.close()
        doc.close()


def read_page(job):
    source,number,out=job
    mode, text = _extract_single_page(source, number, out)
    return out.name,mode,len(text)


def extract_pdf_pages(pdf_path, cache_dir, models_dir=None):
    """Extrai todas as páginas de um PDF usando cache por SHA-256."""
    src = Path(pdf_path)
    cache = Path(cache_dir)
    cache.mkdir(parents=True, exist_ok=True)
    doc = pdf.PdfDocument(src)
    try:
        count = len(doc)
    finally:
        doc.close()
    pages = []
    for i in range(count):
        out = cache / f'{i+1:04}.json'
        if out.exists():
            mode, text = json.loads(out.read_text(encoding='utf-8'))
        else:
            mode, text = _extract_single_page(src, i, out, models_dir=models_dir)
        pages.append((i + 1, mode, text))
    return pages


def jobs(c):
    for name,kind,n,_,keys in c.rows():
        if kind!='document':
            continue
        item,_=c.find(name)
        digest=checksum(c.read_version(item,n))
        src=c.objects/digest
        cache=c.root/'pages'/digest
        cache.mkdir(exist_ok=True,parents=True)
        doc=pdf.PdfDocument(src)
        count=len(doc)
        doc.close()
        yield name,[(src,i,cache/f'{i+1:04}.json') for i in range(count)]


def extract(c):
    with ProcessPoolExecutor(max_workers=2) as pool:
        for name,group in jobs(c):
            pending=[j for j in group if not j[2].exists()]
            print(name,len(pending),'páginas pendentes',flush=True)
            for result in pool.map(read_page,pending):
                print(*result,flush=True)


if __name__=='__main__':
    c=Catalog(DATA)
    try:
        extract(c)
    finally:
        c.db.close()
