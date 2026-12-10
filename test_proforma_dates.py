from pathlib import Path
import unittest
from unittest.mock import patch

from server import (
    build_proforma_contact_suggestions,
    extract_proforma_dates,
    extract_xlsx_proforma_dates,
    parse_proforma_date,
)


class ProformaDateTests(unittest.TestCase):
    def test_extracts_oldest_labeled_issue_dates_and_ignores_expiry(self):
        text = "\n".join([
            "Fecha de vencimiento: 01/01/2020",
            "Fecha validez: 02/02/2021",
            "Fecha de emisión: 20/05/2019",
            "Fecha: 12 de marzo de 2018",
        ])

        self.assertEqual(
            extract_proforma_dates(text),
            ["2018-03-12", "2019-05-20"],
        )

    def test_reads_a_date_on_the_line_after_its_label(self):
        self.assertEqual(extract_proforma_dates("Fecha de proforma:\n2019-05-20"), ["2019-05-20"])

    def test_ignores_unlabeled_or_invalid_dates(self):
        self.assertEqual(extract_proforma_dates("Válida hasta: 31/12/2019"), [])
        self.assertEqual(parse_proforma_date("31/02/2019"), "")

    def test_extracts_an_excel_date_serial_only_next_to_a_date_label(self):
        self.assertEqual(
            extract_xlsx_proforma_dates({"A": "Fecha de emisión", "B": "43500"}),
            {"2019-02-04"},
        )
        self.assertEqual(
            extract_xlsx_proforma_dates({"A": "Fecha de emisión", "B": "43500.5"}),
            {"2019-02-04"},
        )
        self.assertEqual(extract_xlsx_proforma_dates({"A": "Total", "B": "43500"}), set())


class ProformaSuggestionTests(unittest.TestCase):
    @patch("server.parse_pdf_client_contacts", return_value=(set(), set(), {"2019-05-20"}))
    @patch("server.build_catalog")
    @patch("server.COMPANY_ROOT", Path("/"))
    def test_nested_proforma_is_assigned_to_the_top_level_client(self, build_catalog, _parse_pdf):
        build_catalog.return_value = {
            "documents": [{
                "path": "ADMINISTRATIVO/CLIENTES/ADETRANSCORP/Proformas/2019.pdf",
            }],
        }

        result = build_proforma_contact_suggestions()

        self.assertEqual(result["contacts"], [{
            "sourcePath": "ADMINISTRATIVO/CLIENTES/ADETRANSCORP",
            "folder": "ADETRANSCORP",
            "emails": [],
            "phones": [],
            "dates": ["2019-05-20"],
            "sources": ["2019.pdf"],
        }])


if __name__ == "__main__":
    unittest.main()
