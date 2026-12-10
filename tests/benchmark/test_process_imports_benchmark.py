import pathlib

import pytest
from pytest_benchmark.fixture import BenchmarkFixture

from beanhub_import.data_types import GeneratedTransaction
from beanhub_import.data_types import ImportDoc
from beanhub_import.processor import ImportProcessResult
from beanhub_import.processor import process_imports


@pytest.mark.benchmark
def test_process_imports_large_csv(
    benchmark: BenchmarkFixture,
    large_import_dir: pathlib.Path,
    large_import_doc: ImportDoc,
    benchmark_num_txns: int,
) -> None:
    def run_import() -> list[ImportProcessResult]:
        return list(
            process_imports(
                import_doc=large_import_doc,
                input_dir=large_import_dir,
            )
        )

    results = benchmark.pedantic(run_import, rounds=1, iterations=1)
    assert len(results) == benchmark_num_txns


@pytest.mark.benchmark
def test_process_imports_extra_attrs_vars_cond(
    benchmark: BenchmarkFixture,
    large_import_dir: pathlib.Path,
    large_import_doc_with_extra_attrs: ImportDoc,
    benchmark_num_txns: int,
):
    def run_import() -> list[ImportProcessResult]:
        return list(
            process_imports(
                import_doc=large_import_doc_with_extra_attrs,
                input_dir=large_import_dir,
            )
        )

    results = benchmark.pedantic(run_import, rounds=1, iterations=1)
    assert len(results) == benchmark_num_txns
    assert all(isinstance(r, GeneratedTransaction) for r in results)
    vars_rule_count = sum(
        1 for r in results if r.postings[1].account.startswith("Expenses:Category")
    )
    fallback_count = sum(
        1 for r in results if r.postings[1].account == "Expenses:Uncategorized"
    )
    assert vars_rule_count > 0
    assert fallback_count > 0
    assert vars_rule_count + fallback_count == benchmark_num_txns
