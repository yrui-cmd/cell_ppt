"""Offline size, integrity and alignment checks for the client archive."""
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
import random
import hashlib
from zipfile import ZipFile

import pymupdf as pdf

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
import build_zip as pack


class ZipLimitTest(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.tmp = Path(work.name)
        self.root = self.tmp / '1'
        self.out = self.tmp / 'result.zip'
        self.folder = self.root/'图表'/'01'
        for folder in (self.folder,self.root/'模板',self.root/'原始材料'):
            folder.mkdir(parents=True)
        (self.root/'页数.txt').write_text('1',encoding='utf8')
        data = random.Random(10).randbytes(3*362*231)
        self.sample = pdf.Pixmap(pdf.csRGB,362,231,data,0).tobytes('png')
        self.src = self.folder/'01.png'
        self.src.write_bytes(self.sample)
        (self.root/'PPT制作.md').write_text('标题\n[图1](<图表/01/01.png>)', encoding='utf8')

    def test_small_unchanged(self):
        pack._build_limited_archive(self.root, self.out)
        with ZipFile(self.out) as z:
            self.assertEqual(z.read('1/图表/01/01.png'), self.sample)
            self.assertIsNone(z.testzip())

    def test_resized_copy_only(self):
        with patch.object(pack, 'ZIP_LIMIT', 130000):
            pack._build_limited_archive(self.root,self.out)
            self.assertLess(self.out.stat().st_size,130000)
        with ZipFile(self.out) as z:
            self.assertEqual(z.read('1/PPT制作.md'),(self.root/'PPT制作.md').read_bytes().replace(b'.png>',b'.jpg>'))
            im=pdf.Pixmap(z.read('1/图表/01/01.jpg'))
            self.assertEqual((im.width,im.height),(362,231))
        self.assertEqual(self.src.read_bytes(),self.sample)

    def test_boundary(self):
        self.assertEqual(pack.ZIP_LIMIT,10_000_000)
        for offset in (-1,0,1):
            with self.out.open('wb') as target:
                target.truncate(10_000_000+offset)
            if offset<0:
                self.assertEqual(pack.check_zip_size(self.out),9_999_999)
            else:
                with self.assertRaises(ValueError):
                    pack.check_zip_size(self.out)

    def test_oversize_not_published(self):
        tpl=self.root/'模板'/'指定.pptx'
        original=random.Random(7).randbytes(10000)
        tpl.write_bytes(original)
        with patch.object(pack,'ZIP_LIMIT',5000):
            with self.assertRaises(ValueError):
                pack._build_limited_archive(self.root,self.out)
        self.assertEqual(tpl.read_bytes(),original)

    def test_pdf_preserves_text(self):
        path=self.root/'原始材料'/'论文.pdf'
        with pdf.open() as d:
            for i in (1,2):
                pg=d.new_page()
                pg.insert_text((50,60),'page '+str(i))
                pg.insert_image(pdf.Rect(50,80,150,160),stream=self.sample)
            d.save(path)
        original=path.read_bytes()
        result=pack._pdf_copy(path,100,74)
        self.assertIsNotNone(result)
        self.assertEqual(path.read_bytes(),original)
        with pdf.open(stream=result,filetype='pdf') as d:
            self.assertEqual([p.get_text().strip() for p in d],['page 1','page 2'])

    def test_excerpt_keeps_relevant_source_and_speech(self):
        original=self.root/'原始材料'/'资料.pdf'
        with pdf.open() as doc:
            for i in (1,2,3):
                page=doc.new_page()
                page.insert_text((80,80),'fact '+str(i))
                if i==2:
                    page.insert_image(pdf.Rect(50,100,310,320),stream=self.sample)
            doc.save(original)
        raw=original.read_bytes()
        plan={original.name:dict(sha256=hashlib.sha256(raw).hexdigest(),keep_pages=[1,3],key_pages=[1])}
        pack._build_limited_archive(self.root,self.out,plan)
        with ZipFile(self.out) as z:
            self.assertEqual(z.read('1/原始材料/资料.pdf'),raw)
        with patch.object(pack,'ZIP_LIMIT',290000):
            pack._build_limited_archive(self.root,self.out,plan)
        with ZipFile(self.out) as z:
            with pdf.open(stream=z.read('1/原始材料/资料.pdf'),filetype='pdf') as d:
                self.assertEqual([p.get_text().strip() for p in d],['fact 1','fact 3'])
            self.assertIn('1、3',z.read('1/PPT制作.md').decode())
            self.assertIn('标题',z.read('1/PPT制作.md').decode())
            self.assertEqual(z.read('1/图表/01/01.png'),self.sample)
        self.assertEqual(original.read_bytes(),raw)
        self.assertEqual(self.src.read_bytes(),self.sample)

    def test_source_plan_invalid_hash_rejected(self):
        path=self.root/'原始材料'/'test.pdf'
        path.write_bytes(b'original')
        with self.assertRaisesRegex(ValueError,'变化'):
            pack._compact_sources(self.root,{'test.pdf':dict(sha256='wrong',keep_pages=[1])},'selected')
        self.assertEqual(path.read_bytes(),b'original')

    def test_omit_only_marked_duplicate_in_staging(self):
        path=self.root/'原始材料'/'duplicate.bin'
        data=random.Random(28).randbytes(320000)
        path.write_bytes(data)
        md=self.root/'PPT制作.md'
        md.write_text('- [duplicate.bin](<原始材料/duplicate.bin>)\\n'+md.read_text('utf8'),encoding='utf8')
        plan={path.name:dict(sha256=hashlib.sha256(data).hexdigest(),unused=True,source_note='见第 1 页原图')}
        with patch.object(pack,'ZIP_LIMIT',300000):
            pack._build_limited_archive(self.root,self.out,plan)
        with ZipFile(self.out) as z:
            self.assertNotIn('1/原始材料/duplicate.bin',z.namelist())
            self.assertIn('见第 1 页原图',z.read('1/PPT制作.md').decode())
            self.assertEqual(z.read('1/图表/01/01.png'),self.sample)
        self.assertEqual(path.read_bytes(),data)

    def test_missing_link_rejected(self):
        (self.root/'PPT制作.md').write_text('标题\n[图1](<图表/01/02.png>)',encoding='utf8')
        with self.assertRaises(ValueError):
            pack._build_limited_archive(self.root,self.out)

if __name__=='__main__':
    unittest.main()
