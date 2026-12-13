import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from eda_agent import catalog_identity

CODE = "C900123"
SHORT = "ALT-40"
FULL = SHORT + "-PACKAGE"
DOCUMENT = f"https://datasheet.lcsc.com/datasheet/pdf/{'1' * 32}.pdf?productCode={CODE}"
PRODUCT = {"@type": "Product", "sku": CODE, "mpn": SHORT}


def page(product=PRODUCT, docs=(DOCUMENT,)):
    return ('<script type="application/ld+json">' + json.dumps(product) + "</script>"
            + " ".join(f'<a href="{url}">PDF</a>' for url in docs)).encode()


class CatalogIdentityTests(unittest.TestCase):
    def test_same_exact_sku_mpn_and_document_are_jointly_required(self):
        ok = catalog_identity.product_witness(page(), CODE, SHORT, DOCUMENT + "#page=4")
        self.assertEqual(ok["supplier_mpn"], SHORT)
        for raw, doc in (
            (page({**PRODUCT, "sku": "C900124"}), DOCUMENT),
            (page({**PRODUCT, "mpn": "ALT-41"}), DOCUMENT),
            (page(PRODUCT, ()), DOCUMENT),
            (page(PRODUCT, (DOCUMENT, DOCUMENT.replace("1" * 32, "2" * 32))), DOCUMENT),
            (page(), DOCUMENT.replace("1" * 32, "3" * 32)),
            (page([PRODUCT, PRODUCT]), DOCUMENT),
        ):
            with self.subTest(raw=raw, doc=doc):
                self.assertIsNone(catalog_identity.product_witness(raw, CODE, SHORT, doc))

    def test_user_lock_known_other_model_and_non_extension_are_not_reconciled(self):
        part = SimpleNamespace(lcsc_part=CODE, mpn=SHORT, datasheet_url=DOCUMENT, refs=["J50"])
        imported = SimpleNamespace(code=CODE, mpn=FULL)
        with patch.object(catalog_identity, "urlopen") as get:
            self.assertIsNone(catalog_identity.corroborate(part, imported, "Use ALT-40 only", {}))
            self.assertIsNone(catalog_identity.corroborate(part, imported, "", {"C800456": {"mpn": SHORT}}))
            self.assertIsNone(catalog_identity.corroborate(part, SimpleNamespace(code=CODE, mpn="ALT-41"), "", {}))
            self.assertIsNone(catalog_identity.corroborate(part, SimpleNamespace(code="C854729", mpn=FULL), "", {}))
            get.assert_not_called()

    def test_same_sku_alias_retains_exact_cad_identity_and_reference_scope(self):
        p = SimpleNamespace(lcsc_part=CODE, mpn=SHORT, datasheet_url=DOCUMENT, refs=["J50"])
        d = SimpleNamespace(code=CODE, mpn=FULL)
        with patch.object(catalog_identity, "urlopen") as get:
            response = get.return_value.__enter__.return_value
            response.url = f"https://www.lcsc.com/product-detail/{CODE}.html"
            response.read.return_value = page()
            witness = catalog_identity.corroborate(p, d, "", {})
        self.assertEqual([witness[k] for k in ("lcsc_part", "supplier_mpn", "cad_mpn", "refs")],
                         [CODE, SHORT, FULL, ["J50"]])
