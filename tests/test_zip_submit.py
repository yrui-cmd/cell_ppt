"""Only synthetic orders, no service credentials or external HTTP requests."""
from pathlib import Path
import hashlib
import io
import os
import sys
import tempfile
import unittest
from unittest.mock import patch, Mock
from zipfile import ZipFile

import requests
import pymupdf as pdf

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/"scripts"))
import client_return
import transfer
import zip_submit as z


def sample(n=4, *, missing=0, declared=4, text="合成汇报"):
    buffer = io.BytesIO()
    with ZipFile(buffer, "w") as archive:
        archive.writestr("4/页数.txt", str(declared))
        md = f"# PPT制作\n**PPT页数：{n}页**\n"
        for index in range(1, n+1):
            md += f"## 第 {index:02d} 页　{text}{index}\n"
            if missing != index:
                with pdf.open() as doc:
                    p=doc.new_page(width=240,height=145)
                    p.draw_polyline([(8,117),(75,40+9*index),(153,92),(231,23)],width=3)
                    archive.writestr(f"4/图表/{index:02d}/01.png", p.get_pixmap().tobytes("png"))
        archive.writestr("4/PPT制作.md", md)
    return buffer.getvalue()


class Service(transfer.Client):
    def __init__(self, raw):
        super().__init__(Mock(), "offline-test-token")
        self.balance = 4
        self.posts = []
        self.health = dict(version=2,ok=True,job_modes=[transfer.MODE],
                           zip_upload=dict(format="zip", billing="charge_on_upload",
                                           confirmation_required=False, files=["material"],page_count_basis=z.BASIS),
                           zip_result=dict(format="zip",content_type="application/zip",
                                           files=["汇报.pptx","演讲稿.docx"]))
        self.reply = dict(job_id="c"*32, mode=transfer.MODE, billing="settled", status="queued",page_count=4,
                          price=dict(amount=4,unit="ppt_page_credit"),
                          files=dict(material=dict(suffix=".zip",result_format="zip",bytes=len(raw),
                             sha256=hashlib.sha256(raw).hexdigest(),declared_ppt_pages=4,
                             ppt_content_page_count=4,page_count_basis=z.BASIS)))
        self.problem = None

    def call(self, method, route, *, public=False, **kwargs):
        if (method,route)==("GET","/health") and public:
            return self.health
        if (method,route)==("GET","/balance"):
            return dict(available_pages=self.balance,unit="ppt_page_credit")
        if (method,route)==("GET","/jobs/"+"c"*32):
            return self.reply
        if (method,route)==("POST","/uploads"):
            self.posts.append(kwargs)
            if self.problem:
                raise self.problem
            return self.reply
        raise AssertionError("unexpected endpoint or second confirmation")


class ZipSubmitTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.thread = "synthetic-only"
        self.enterContext(patch.dict(os.environ, CODEX_THREAD_ID=self.thread))
        self.raw = sample()
        self.source = self.root/"4.zip"
        self.source.write_bytes(self.raw)
        self.client = Service(self.raw)
        self.review = z.prepare(self.root,self.source,self.thread)

    def approve(self):
        z.approve(self.root,self.thread,"同意上传并扣除 4 页额度",4)

    def submit(self, **kwargs):
        return self.client.submit(self.root,transfer.read(self.root/"approval.json"),**kwargs)

    def test_approved_bytes_immediate_settlement_and_bound_receiver(self):
        self.assertIn("扣除 4 页额度",self.review)
        self.assertIn("| 04 |",self.review)
        self.approve()
        order=self.submit()
        self.assertEqual(client_return.bound(self.root,self.thread),order)
        self.assertEqual(self.submit(),order)
        self.assertEqual(len(self.client.posts),1)
        self.assertEqual(self.client.posts[0]["files"],{"material":("4.zip",self.raw,"application/zip")})
        self.assertEqual(self.client.posts[0]["headers"]["X-PPT-Job-Mode"],transfer.MODE)
        for path in self.root.glob("*.json"):
            self.assertNotIn(self.client.token,path.read_text("utf8"))

    def test_rejection_wrong_context_or_amount_cannot_charge(self):
        for response,n in [("不同意",4),("先不要上传",4),("同意上传但不扣费",4),("确认",5),
                           ("确认扣除2页",4),("",4)]:
            with self.assertRaises(ValueError):
                z.approve(self.root,self.thread,response,n)
        self.assertFalse((self.root/"approval.json").exists())
        self.approve()
        with self.assertRaises(ValueError):
            self.submit(thread_id="other")
        with self.assertRaises(ValueError):
            self.submit(upload_only=True)
        self.assertFalse(self.client.posts)

    def test_must_review_changed_zip_or_fresh_preparation(self):
        self.approve()
        self.source.write_bytes(sample(text="已变化"))
        with self.assertRaises(ValueError):
            self.submit()
        z.prepare(self.root,self.source,self.thread)
        self.assertFalse((self.root/"approval.json").exists())
        self.assertFalse(self.client.posts)

    def test_mismatched_folder_declaration_or_size(self):
        for data in (sample(missing=2),sample(declared=5),b"bad",b"0"*z.ZIP_LIMIT):
            with self.assertRaises(ValueError):
                z.inspect_archive(data)

    def test_incompatible_service_or_low_credits_never_posts(self):
        self.approve()
        self.client.balance=3
        with self.assertRaises(ValueError):
            self.submit()
        self.client.balance=5
        del self.client.health["zip_upload"]
        with self.assertRaises(ValueError):
            self.submit()
        self.assertFalse(self.client.posts)

    def test_missing_response_requires_same_context_account_key_and_version(self):
        self.approve()
        self.client.problem=requests.ReadTimeout()
        with self.assertRaisesRegex(ValueError,"可能已经扣费"):
            self.submit()
        with self.assertRaises(ValueError):
            self.submit()
        with self.assertRaises(ValueError):
            z.prepare(self.root,self.source,self.thread)
        with patch.object(self.client,"token","other-account"),self.assertRaises(ValueError):
            self.submit(recover=True)
        self.assertEqual(len(self.client.posts),1)
        self.client.problem=None
        self.client.balance=0
        self.assertTrue(self.submit(recover=True)["verified"])
        self.assertEqual(self.client.posts[0],self.client.posts[1])

    def test_inconsistent_receipt_only_gets_original_job_on_recovery(self):
        self.approve()
        self.client.reply["price"]["amount"]=5
        with self.assertRaisesRegex(ValueError,"回执"):
            self.submit()
        self.assertFalse((self.root/"order.json").exists())
        self.client.reply["price"]["amount"]=4
        self.assertTrue(self.submit(recover=True)["verified"])
        self.assertEqual(len(self.client.posts),1)

    def test_balance_change_before_charge(self):
        self.approve()
        self.client.problem=transfer.HTTPFailure("/uploads",402)
        with self.assertRaisesRegex(ValueError,"额度不足"):
            self.submit()
        self.assertFalse((self.root/"order.json").exists())
        self.assertFalse((self.root/z.ATTEMPT).exists())
