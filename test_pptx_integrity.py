import io
from pathlib import Path
import tempfile
import unittest
from zipfile import ZipFile

from app.core.pptx_integrity import validate_pptx


PRESENTATION_NS = "http://schemas.openxmlformats.org/presentationml/2006/main"
RELATIONSHIP_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PACKAGE_RELATIONSHIP_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
CONTENT_TYPE_NS = "http://schemas.openxmlformats.org/package/2006/content-types"
CHART_NS = "http://schemas.openxmlformats.org/drawingml/2006/chart"
DRAWING_NS = "http://schemas.openxmlformats.org/drawingml/2006/main"
SPREADSHEET_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
DEFAULTS = '<Default Extension="xml" ContentType="application/xml"/><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'


def relationships(*records):
    body = "".join(f'<Relationship Id="{key}" Type="{RELATIONSHIP_NS}/{kind}" Target="{target}"/>'
                   for key, kind, target in records)
    return f'<Relationships xmlns="{PACKAGE_RELATIONSHIP_NS}">{body}</Relationships>'


class PptxIntegrityTests(unittest.TestCase):
    def make_deck(self, root, *, extra_override="", chart_target="../charts/chart1.xml", missing_types=False,
                  missing_master_link=False, missing_sheet=False, bad_encoding=False, negative_extent=False):
        path = Path(root) / "presentation.pptx"
        workbook = io.BytesIO()
        with ZipFile(workbook, "w") as package:
            package.writestr("[Content_Types].xml", f'<Types xmlns="{CONTENT_TYPE_NS}">{DEFAULTS}</Types>')
            package.writestr("_rels/.rels", relationships(("rId1", "officeDocument", "xl/workbook.xml")))
            package.writestr("xl/workbook.xml", f'<workbook xmlns="{SPREADSHEET_NS}" xmlns:r="{RELATIONSHIP_NS}">'
                             '<sheets><sheet name="Sheet1" sheetId="1" r:id="rId1"/></sheets></workbook>')
            package.writestr("xl/_rels/workbook.xml.rels", relationships(("rId1", "worksheet", "worksheets/sheet1.xml")))
            if not missing_sheet:
                package.writestr("xl/worksheets/sheet1.xml", f'<worksheet xmlns="{SPREADSHEET_NS}"/>')
        with ZipFile(path, "w") as package:
            defaults = "" if missing_types else DEFAULTS + '<Default Extension="xlsx" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"/>'
            declaration = '<?xml version="1.0" encoding="bad-encoding"?>' if bad_encoding else ""
            package.writestr("[Content_Types].xml", f'{declaration}<Types xmlns="{CONTENT_TYPE_NS}">{defaults}{extra_override}</Types>')
            package.writestr("_rels/.rels", relationships(("rId1", "officeDocument", "ppt/presentation.xml")))
            package.writestr("ppt/presentation.xml", f'<p:presentation xmlns:p="{PRESENTATION_NS}" xmlns:r="{RELATIONSHIP_NS}">'
                             '<p:sldMasterIdLst><p:sldMasterId r:id="rId2"/></p:sldMasterIdLst>'
                             '<p:sldIdLst><p:sldId r:id="rId1"/></p:sldIdLst><p:sldSz cx="16" cy="9"/></p:presentation>')
            links = [("rId1", "slide", "slides/slide1.xml")]
            if not missing_master_link:
                links.append(("rId2", "slideMaster", "slideMasters/slideMaster1.xml"))
            package.writestr("ppt/slideMasters/slideMaster1.xml", f'<p:sldMaster xmlns:p="{PRESENTATION_NS}"/>')
            package.writestr("ppt/_rels/presentation.xml.rels", relationships(*links))
            height = -1 if negative_extent else 1
            package.writestr("ppt/slides/slide1.xml", f'<p:sld xmlns:p="{PRESENTATION_NS}" xmlns:c="{CHART_NS}" xmlns:r="{RELATIONSHIP_NS}" xmlns:a="{DRAWING_NS}">'
                             f'<c:chart r:id="rId1"/><a:xfrm><a:ext cx="1" cy="{height}"/></a:xfrm></p:sld>')
            package.writestr("ppt/slides/_rels/slide1.xml.rels", relationships(("rId1", "chart", chart_target)))
            package.writestr("ppt/charts/chart1.xml", f'<c:chartSpace xmlns:c="{CHART_NS}" xmlns:r="{RELATIONSHIP_NS}">'
                             '<c:externalData r:id="rId1"/></c:chartSpace>')
            package.writestr("ppt/charts/_rels/chart1.xml.rels", relationships(("rId1", "package", "../embeddings/data.xlsx")))
            package.writestr("ppt/embeddings/data.xlsx", workbook.getvalue())
        return path

    def test_accepts_linked_native_chart_and_workbook(self):
        with tempfile.TemporaryDirectory() as root:
            result = validate_pptx(self.make_deck(root))
        self.assertEqual(result, {"slide_count": 1, "aspect_ratio": "16:9", "native_chart_count": 1,
                                  "embedded_chart_workbook_count": 1})

    def test_reports_missing_content_type_and_relationship_targets(self):
        with tempfile.TemporaryDirectory() as root:
            path = self.make_deck(root, extra_override='<Override PartName="/ppt/slideMasters/slideMaster2.xml" ContentType="application/xml"/>',
                                  chart_target="../charts/missing.xml")
            with self.assertRaises(ValueError) as error:
                validate_pptx(path)
            self.assertIn("[Content_Types].xml", str(error.exception))
            self.assertIn("/ppt/slideMasters/slideMaster2.xml", str(error.exception))
            self.assertIn("ppt/charts/missing.xml", str(error.exception))

    def test_rejects_malformed_manifest_or_unresolved_links_inside_the_pptx_and_workbook(self):
        cases = {"missing_types": "типа содержимого", "missing_master_link": "rId2",
                 "missing_sheet": "xl/worksheets/sheet1.xml", "bad_encoding": "[Content_Types].xml",
                 "negative_extent": "cy=-1"}
        for variant, reason in cases.items():
            with self.subTest(variant=variant), tempfile.TemporaryDirectory() as root:
                with self.assertRaises(ValueError) as error:
                    validate_pptx(self.make_deck(root, **{variant: True}))
                self.assertIn(reason, str(error.exception))


if __name__ == "__main__":
    unittest.main()
