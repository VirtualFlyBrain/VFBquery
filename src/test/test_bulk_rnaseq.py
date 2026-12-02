"""Live tests for the bulk RNA-seq (vfb-EPseq-ontology) queries.

A bulk RNA-seq Sample is an instance of its driver's expression pattern class,
is composed primarily of the cell type the driver labels (where the authors name
one) and expresses genes at a level (TPM or CPM, as its Dataset's expression_unit). A Sample lists its genes; a gene, a driver, a
cell type and a Dataset list their Samples.
"""

import unittest

from vfbquery import vfb_queries as vfb
from .scrnaseq_fixtures import (anatomy_with_bulk_samples, bulk_sample_with_expression,
                                dataset_with_bulk_samples, driver_with_bulk_samples,
                                gene_with_bulk_samples)

SAMPLE = ["id", "name", "driver", "cell_type", "tissue", "stage", "sex", "dataset", "tags"]
SAMPLE_LEVEL = ["id", "name", "expression_level", "unit", "driver", "cell_type", "tissue", "stage", "sex",
                "dataset", "tags"]
GENE = ["id", "name", "expression_level", "unit", "function", "tags"]

# Aso 2019 (Bulk RNA-seq data from Aso (2019), 20 Samples): a KC-γ sample sorted by
# MB623C, composed primarily of the γ Kenyon cell type. dpp is expressed in most
# Davis 2020 samples (234 of 242 in the old load).
SAMPLE_ID = "VFBseq_00003524"
DRIVER_ID = "VFBexp_FBtp0125032FBtp0133108"
ANATOMY_ID = "FBbt_00049828"
DATASET_ID = "VFBseq_00003522"
GENE_ID = "FBgn0000490"


class BulkRNAseqQueriesTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.cases = {
            "get_bulk_rnaseq_sample_expression": (bulk_sample_with_expression(SAMPLE_ID), GENE),
            "get_bulk_rnaseq_samples_expressing": (gene_with_bulk_samples(GENE_ID), SAMPLE_LEVEL),
            "get_bulk_rnaseq_samples_of_driver": (driver_with_bulk_samples(DRIVER_ID), SAMPLE),
            "get_anatomy_bulk_rnaseq": (anatomy_with_bulk_samples(ANATOMY_ID), SAMPLE),
            "get_bulk_rnaseq_samples_in_dataset": (dataset_with_bulk_samples(DATASET_ID), SAMPLE),
        }

    def test_formatted_results(self):
        for func, (short_form, columns) in self.cases.items():
            with self.subTest(func=func):
                result = getattr(vfb, func)(short_form, return_dataframe=False)
                self.assertEqual(list(result["headers"]), columns)
                self.assertTrue(result["rows"], f"{func} found nothing for {short_form}")
                self.assertEqual(set(result["rows"][0]), set(columns))
                self.assertEqual(result["count"], len(result["rows"]))

    def test_limit_keeps_the_full_count(self):
        for func, (short_form, _) in self.cases.items():
            with self.subTest(func=func):
                full = getattr(vfb, func)(short_form, return_dataframe=False)
                preview = getattr(vfb, func)(short_form, return_dataframe=False, limit=2)
                self.assertEqual(len(preview["rows"]), min(2, full["count"]))
                self.assertEqual(preview["count"], full["count"])

    def test_dataframe(self):
        for func, (short_form, columns) in self.cases.items():
            with self.subTest(func=func):
                df = getattr(vfb, func)(short_form, return_dataframe=True)
                self.assertFalse(df.empty)
                self.assertTrue(set(columns) <= set(df.columns))

    def test_rows_by_level_and_linked_to_driver(self):
        genes = vfb.get_bulk_rnaseq_sample_expression(
            self.cases["get_bulk_rnaseq_sample_expression"][0], return_dataframe=False, limit=20)
        levels = [r["expression_level"] for r in genes["rows"]]
        self.assertEqual(levels, sorted(levels, reverse=True))
        self.assertTrue(levels[0] > 0)
        self.assertTrue(all(r["unit"] in ("TPM", "CPM") for r in genes["rows"]))
        samples = vfb.get_bulk_rnaseq_samples_expressing(
            self.cases["get_bulk_rnaseq_samples_expressing"][0], return_dataframe=False)
        self.assertTrue(all(r["driver"].startswith("[") for r in samples["rows"]))
        self.assertTrue(all(r["dataset"].startswith("[") for r in samples["rows"]))
        self.assertTrue(all(r["unit"] in ("TPM", "CPM") for r in samples["rows"]))

    def test_cell_type_includes_subclasses(self):
        """The cell type's own Samples are found from a superclass too."""
        anatomy = self.cases["get_anatomy_bulk_rnaseq"][0]
        own = vfb.get_anatomy_bulk_rnaseq(anatomy, return_dataframe=False)["count"]
        self.assertGreater(own, 0, f"no bulk RNA-seq Samples of {anatomy}")
        parents = vfb.vc.nc.commit_list([
            f"MATCH (:Class {{short_form: '{anatomy}'}})-[:SUBCLASSOF]->(p:Class:Cell) "
            f"RETURN p.short_form AS id LIMIT 1"])
        parent = vfb.get_dict_cursor()(parents)[0]["id"]
        self.assertGreaterEqual(vfb.get_anatomy_bulk_rnaseq(parent, return_dataframe=False)["count"], own)

    def test_unknown_sample_is_empty(self):
        result = vfb.get_bulk_rnaseq_sample_expression("VFBseq_does_not_exist", return_dataframe=False)
        self.assertEqual((result["rows"], result["count"]), ([], 0))  # test-lint: allow


class BulkRNAseqSchemaTest(unittest.TestCase):

    def test_schemas(self):
        for to_schema, func, takes in [
                (vfb.BulkRNAseqSampleExpression_to_schema, "get_bulk_rnaseq_sample_expression",
                 ["Individual", "Sample", "Expression_pattern"]),
                (vfb.BulkRNAseqSamplesExpressing_to_schema, "get_bulk_rnaseq_samples_expressing",
                 ["Class", "Gene", "hasBulkRNAseq"]),
                (vfb.BulkRNAseqSamplesOfDriver_to_schema, "get_bulk_rnaseq_samples_of_driver",
                 ["Class", "Expression_pattern", "hasBulkRNAseq"]),
                (vfb.anatBulkRNAseqQuery_to_schema, "get_anatomy_bulk_rnaseq",
                 ["Class", "Anatomy", "hasBulkRNAseq"]),
                (vfb.BulkRNAseqSamplesInDataset_to_schema, "get_bulk_rnaseq_samples_in_dataset",
                 ["DataSet", "hasBulkRNAseq"])]:
            with self.subTest(func=func):
                q = to_schema("X", {"short_form": "VFBseq_1"})
                self.assertEqual(q.function, func)
                self.assertEqual(q.takes["short_form"], {"$and": takes})
                self.assertEqual(q.preview, 5)

    def test_ha_api_dispatches_them(self):
        from vfbquery.ha_api import QUERY_TYPE_MAP as mapping
        for query in ["BulkRNAseqSampleExpression", "BulkRNAseqSamplesExpressing",
                      "BulkRNAseqSamplesOfDriver", "anatBulkRNAseqQuery",
                      "BulkRNAseqSamplesInDataset"]:
            with self.subTest(query=query):
                self.assertTrue(hasattr(vfb, mapping[query]))


if __name__ == "__main__":
    unittest.main()
