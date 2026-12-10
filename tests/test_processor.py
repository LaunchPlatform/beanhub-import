import datetime
import decimal
import functools
import pathlib
import typing

import pydantic
import pytest
import pytz
import yaml
from beanhub_extract.data_types import Transaction
from jinja2.sandbox import SandboxedEnvironment

from beanhub_import import processor
from beanhub_import.data_types import ActionAddTxn
from beanhub_import.data_types import ActionDelTxn
from beanhub_import.data_types import ActionIgnore
from beanhub_import.data_types import Amount
from beanhub_import.data_types import AmountTemplate
from beanhub_import.data_types import DeletedTransaction
from beanhub_import.data_types import DeleteTransactionTemplate
from beanhub_import.data_types import FilterFieldOperation
from beanhub_import.data_types import FilterOperator
from beanhub_import.data_types import FiltersAdapter
from beanhub_import.data_types import GeneratedPosting
from beanhub_import.data_types import GeneratedTransaction
from beanhub_import.data_types import ImportDoc
from beanhub_import.data_types import ImportRule
from beanhub_import.data_types import InputConfig
from beanhub_import.data_types import InputConfigDetails
from beanhub_import.data_types import MetadataItem
from beanhub_import.data_types import MetadataItemTemplate
from beanhub_import.data_types import PostingTemplate
from beanhub_import.data_types import RawFilter
from beanhub_import.data_types import RawFilterFieldOperation
from beanhub_import.data_types import SimpleFileMatch
from beanhub_import.data_types import SimpleTxnMatchRule
from beanhub_import.data_types import StrContainsMatch
from beanhub_import.data_types import StrExactMatch
from beanhub_import.data_types import StrOneOfMatch
from beanhub_import.data_types import StrPrefixMatch
from beanhub_import.data_types import StrRegexMatch
from beanhub_import.data_types import StrSuffixMatch
from beanhub_import.data_types import TransactionTemplate
from beanhub_import.data_types import TxnMatchVars
from beanhub_import.data_types import UnprocessedTransaction
from beanhub_import.processor import _extend_txn_match_rule_cached
from beanhub_import.processor import _get_template
from beanhub_import.processor import eval_filter
from beanhub_import.processor import expand_input_loops
from beanhub_import.processor import extend_import_match_rules
from beanhub_import.processor import extend_txn_match_rule
from beanhub_import.processor import Filter
from beanhub_import.processor import filter_transaction
from beanhub_import.processor import load_module_extractor
from beanhub_import.processor import match_file
from beanhub_import.processor import match_str
from beanhub_import.processor import match_transaction
from beanhub_import.processor import match_transaction_with_vars
from beanhub_import.processor import parse_extractor_uri
from beanhub_import.processor import process_imports
from beanhub_import.processor import process_transaction
from beanhub_import.processor import render_input_config_match
from beanhub_import.processor import RenderedInputConfig
from beanhub_import.processor import validate_extractor_interface
from beanhub_import.processor import walk_dir_files
from beanhub_import.templates import make_environment

ExtendedSimpleTxnMatchRule = extend_txn_match_rule(dict(extra_key0=str))


@pytest.fixture
def template_env() -> SandboxedEnvironment:
    return make_environment()


@pytest.mark.parametrize(
    "field_types, rule_payload",
    [
        (dict(), dict(extractor="foo")),
        (dict(key0=str), dict(extractor="foo", key0=dict(equals="bar"))),
        (
            dict(key0=str, key1=str),
            dict(extractor="foo", key0=dict(equals="bar"), key1=dict(prefix="eggs")),
        ),
    ],
)
def test_extend_txn_match_rule(field_types: dict, rule_payload: dict):
    ExtendedSimpleTxnMatchRule = extend_txn_match_rule(field_types=field_types)
    rule = ExtendedSimpleTxnMatchRule.model_validate(rule_payload)
    assert rule.model_dump(mode="json", exclude_unset=True) == rule_payload


@pytest.mark.parametrize(
    "uri, expected_type, expected_identifier",
    [
        ("mercury", "builtin", "mercury"),
        ("chase_credit_card", "builtin", "chase_credit_card"),
        ("module://my_pkg.CustomExtractor", "module", "my_pkg.CustomExtractor"),
        (
            "module://pkg.subpkg.extractors.MyExtractor",
            "module",
            "pkg.subpkg.extractors.MyExtractor",
        ),
    ],
)
def test_parse_extractor_uri(uri, expected_type, expected_identifier):
    uri_type, identifier = parse_extractor_uri(uri)
    assert uri_type == expected_type
    assert identifier == expected_identifier


class MockModuleExtractor:
    """Mock extractor for testing."""

    DEFAULT_IMPORT_ID = "test-{{ date }}"

    def __init__(self, input_file):
        self.input_file = input_file
        self.filename = getattr(input_file, "name", "test.csv")

    def __call__(self):
        yield Transaction(
            extractor="mock",
            file=self.filename,
            lineno=1,
            desc="Test",
            date=datetime.date(2024, 1, 1),
            amount=decimal.Decimal("100.00"),
            currency="USD",
        )


def test_validate_extractor_interface_not_a_class():
    not_a_class = lambda x: None
    with pytest.raises(ValueError, match="is not a class"):
        validate_extractor_interface(not_a_class, "test.path")


def test_validate_extractor_interface_missing_call():
    class NoCallMethod:
        def __init__(self, f):
            pass

    with pytest.raises(ValueError, match="must be callable"):
        validate_extractor_interface(NoCallMethod, "test.NoCallMethod")


def test_validate_extractor_interface_success():
    validate_extractor_interface(MockModuleExtractor, "test.Mock")


def test_load_module_extractor_success(monkeypatch):
    mock_module = type("module", (), {"CustomExtractor": MockModuleExtractor})
    monkeypatch.setattr("importlib.import_module", lambda x: mock_module)

    extractor_cls = load_module_extractor("pkg.CustomExtractor")
    assert extractor_cls == MockModuleExtractor


def test_load_module_extractor_import_error():
    with pytest.raises(ImportError, match="Failed to import module"):
        load_module_extractor("nonexistent_module.Extractor")


def test_load_module_extractor_attribute_error(monkeypatch):
    mock_module = type("module", (), {})
    monkeypatch.setattr("importlib.import_module", lambda x: mock_module)

    with pytest.raises(AttributeError, match="has no attribute"):
        load_module_extractor("pkg.NonexistentClass")


def test_load_module_extractor_invalid_path():
    with pytest.raises(ValueError, match="Invalid module path"):
        load_module_extractor("NoClassName")


def test_process_imports_with_module_extractor(tmp_path, monkeypatch):
    csv_file = tmp_path / "test.csv"
    csv_file.write_text("date,amount\n2024-01-01,100.00")

    mock_module = type("module", (), {"TestExtractor": MockModuleExtractor})
    monkeypatch.setattr("importlib.import_module", lambda x: mock_module)

    import_doc = ImportDoc(
        inputs=[
            InputConfig(
                match="*.csv",
                config=InputConfigDetails(
                    extractor="module://test_pkg.TestExtractor",
                    default_file="output.bean",
                ),
            )
        ],
        imports=[
            ImportRule(
                match=SimpleTxnMatchRule(extractor="mock"),
                actions=[
                    ActionAddTxn(
                        file="output.bean",
                        txn=TransactionTemplate(
                            postings=[PostingTemplate(account="Assets:Bank")]
                        ),
                    )
                ],
            )
        ],
    )

    results = list(process_imports(import_doc, tmp_path))
    assert len(results) > 0


def test_process_imports_module_extractor_import_failure(tmp_path):
    csv_file = tmp_path / "test.csv"
    csv_file.write_text("test")

    import_doc = ImportDoc(
        inputs=[
            InputConfig(
                match="*.csv",
                config=InputConfigDetails(
                    extractor="module://nonexistent.Extractor",
                ),
            )
        ],
        imports=[],
    )

    with pytest.raises(ValueError, match="Failed to load module extractor"):
        list(process_imports(import_doc, tmp_path))


@pytest.mark.parametrize(
    "files, expected",
    [
        (
            {
                "a": {
                    "b": {
                        "1": "hey",
                        "2": {},
                    },
                    "c": "hi there",
                },
            },
            [
                "a/b/1",
                "a/c",
            ],
        )
    ],
)
def test_walk_dir_files(
    tmp_path: pathlib.Path,
    construct_files: typing.Callable,
    files: dict,
    expected: list[pathlib.Path],
):
    construct_files(tmp_path, files)
    assert frozenset(
        p.relative_to(tmp_path) for p in walk_dir_files(tmp_path)
    ) == frozenset(map(pathlib.Path, expected))


@pytest.mark.parametrize(
    "pattern, path, expected",
    [
        ("/path/to/*/foo*.csv", "/path/to/bar/foo.csv", True),
        ("/path/to/*/foo*.csv", "/path/to/bar/foo-1234.csv", True),
        ("/path/to/*/foo*.csv", "/path/to/eggs/foo-1234.csv", True),
        ("/path/to/*/foo*.csv", "/path/to/eggs/foo.csv", True),
        ("/path/to/*/foo*.csv", "/path/from/eggs/foo.csv", False),
        ("/path/to/*/foo*.csv", "foo.csv", False),
        (StrRegexMatch(regex=r"^/path/to/([0-9]+)"), "/path/to/0", True),
        (StrRegexMatch(regex=r"^/path/to/([0-9]+)"), "/path/to/0123", True),
        (StrRegexMatch(regex=r"^/path/to/([0-9]+)"), "/path/to/a0123", False),
        (StrExactMatch(equals="foo.csv"), "foo.csv", True),
        (StrExactMatch(equals="foo.csv"), "xfoo.csv", False),
    ],
)
def test_match_file(pattern: SimpleFileMatch, path: str, expected: bool):
    assert match_file(pattern, pathlib.PurePosixPath(path)) == expected


@pytest.mark.parametrize(
    "pattern, value, expected",
    [
        ("^Foo([0-9]+)", "Foo0", (True, {})),
        ("^Foo([0-9]+)", "Foo", (False, {})),
        ("^Foo([0-9]+)", "foo0", (False, {})),
        ("^Foo([0-9]+)", "", (False, {})),
        ("^Foo([0-9]+)", None, (False, {})),
        (
            r"(?P<first_name>\w+) (?P<last_name>\w+)",
            "Malcolm Reynolds",
            (True, {"first_name": "Malcolm", "last_name": "Reynolds"}),
        ),
        (StrPrefixMatch(prefix="Foo"), "Foo", (True, {})),
        (StrPrefixMatch(prefix="Foo"), "Foobar", (True, {})),
        (StrPrefixMatch(prefix="Foo"), "FooBAR", (True, {})),
        (StrPrefixMatch(prefix="Foo"), "xFooBAR", (False, {})),
        (StrPrefixMatch(prefix="Foo"), "", (False, {})),
        (StrPrefixMatch(prefix="Foo"), None, (False, {})),
        (StrSuffixMatch(suffix="Bar"), "Bar", (True, {})),
        (StrSuffixMatch(suffix="Bar"), "fooBar", (True, {})),
        (StrSuffixMatch(suffix="Bar"), "FooBar", (True, {})),
        (StrSuffixMatch(suffix="Bar"), "Foobar", (False, {})),
        (StrSuffixMatch(suffix="Bar"), "FooBarx", (False, {})),
        (StrSuffixMatch(suffix="Bar"), "", (False, {})),
        (StrSuffixMatch(suffix="Bar"), None, (False, {})),
        (StrContainsMatch(contains="Foo"), "Foo", (True, {})),
        (StrContainsMatch(contains="Foo"), "prefix-Foo", (True, {})),
        (StrContainsMatch(contains="Foo"), "Foo-suffix", (True, {})),
        (StrContainsMatch(contains="Foo"), "prefix-Foo-suffix", (True, {})),
        (StrContainsMatch(contains="Foo"), "prefix-Fo-suffix", (False, {})),
        (StrContainsMatch(contains="Foo"), "", (False, {})),
        (StrContainsMatch(contains="Foo"), None, (False, {})),
        (StrOneOfMatch(one_of=["Foo", "Bar"]), "Foo", (True, {})),
        (StrOneOfMatch(one_of=["Foo", "Bar"]), "Bar", (True, {})),
        (StrOneOfMatch(one_of=["Foo", "Bar"]), "Eggs", (False, {})),
        (StrOneOfMatch(one_of=["Foo", "Bar"]), "boo", (False, {})),
        (StrOneOfMatch(one_of=["Foo", "Bar"], ignore_case=True), "bar", (True, {})),
        (
            StrOneOfMatch(one_of=["Foo(.+)", "Bar(.+)"], regex=True),
            "FooBar",
            (True, {}),
        ),
        (StrOneOfMatch(one_of=["Foo(.+)", "Bar(.+)"], regex=True), "Foo", (False, {})),
        (StrOneOfMatch(one_of=["Foo(.+)", "Bar(.+)"], regex=True), "foo", (False, {})),
        (
            StrOneOfMatch(one_of=["Foo(.+)", "Bar(.+)"], regex=True, ignore_case=True),
            "foobar",
            (True, {}),
        ),
        (
            StrOneOfMatch(
                one_of=["Foo(.+)", "Bar(?P<val>.+)", "bar(.+)"],
                regex=True,
                ignore_case=True,
            ),
            "bar1234",
            (True, dict(val="1234")),
        ),
    ],
)
def test_match_str(
    pattern: SimpleFileMatch, value: str | None, expected: typing.Tuple[bool, dict]
):
    assert match_str(pattern, value) == expected


@pytest.mark.parametrize(
    "txn, rule, extra_attrs, expected",
    [
        (
            Transaction(extractor="MOCK_EXTRACTOR"),
            SimpleTxnMatchRule(extractor=StrExactMatch(equals="MOCK_EXTRACTOR")),
            None,
            (True, {}),
        ),
        (
            Transaction(extractor="MOCK_EXTRACTOR"),
            SimpleTxnMatchRule(extractor=StrExactMatch(equals="OTHER_EXTRACTOR")),
            None,
            (False, {}),
        ),
        (
            Transaction(extractor="MOCK_EXTRACTOR", desc="MOCK_DESC"),
            SimpleTxnMatchRule(
                extractor=StrExactMatch(equals="MOCK_EXTRACTOR"),
                desc=StrExactMatch(equals="MOCK_DESC"),
            ),
            None,
            (True, {}),
        ),
        (
            Transaction(extractor="MOCK_EXTRACTOR", desc="MOCK_DESC"),
            SimpleTxnMatchRule(
                extractor=StrExactMatch(equals="MOCK_EXTRACTOR"),
                desc=StrExactMatch(equals="OTHER_DESC"),
            ),
            None,
            (False, {}),
        ),
        pytest.param(
            Transaction(extractor="MOCK_EXTRACTOR", desc="MOCK_DESC"),
            ExtendedSimpleTxnMatchRule(
                extractor=StrExactMatch(equals="MOCK_EXTRACTOR"),
                desc=StrExactMatch(equals="MOCK_DESC"),
                extra_key0=StrExactMatch(equals="MOCK_VAL"),
            ),
            dict(extra_key0="MOCK_VAL"),
            (True, {}),
            id="match-extra-attr",
        ),
        pytest.param(
            Transaction(extractor="MOCK_EXTRACTOR", desc="MOCK_DESC"),
            ExtendedSimpleTxnMatchRule(
                extractor=StrExactMatch(equals="MOCK_EXTRACTOR"),
                desc=StrExactMatch(equals="MOCK_DESC"),
                extra_key0=StrExactMatch(equals="MOCK_VAL"),
            ),
            dict(extra_key0="OTHER_VAL"),
            (False, {}),
            id="match-extra-attr-not-matched",
        ),
        pytest.param(
            Transaction(extractor="MOCK_EXTRACTOR", desc="MOCK_DESC"),
            SimpleTxnMatchRule(
                extractor="MOCK_(?P<name>.+)",
            ),
            None,
            (True, dict(name="EXTRACTOR")),
            id="regex-named-group",
        ),
        pytest.param(
            Transaction(extractor="bar1234", desc="MOCK_DESC"),
            SimpleTxnMatchRule(
                extractor=StrOneOfMatch(
                    one_of=["Foo(.+)", "Bar(?P<val>.+)", "bar(.+)"],
                    regex=True,
                    ignore_case=True,
                ),
            ),
            None,
            (True, dict(val="1234")),
            id="regex-one-of-named-group",
        ),
    ],
)
def test_match_transaction(
    txn: Transaction,
    rule: SimpleTxnMatchRule,
    extra_attrs: dict,
    expected: typing.Tuple[bool, dict],
):
    assert match_transaction(txn, rule, extra_attrs=extra_attrs) == expected


@pytest.mark.parametrize(
    "txn, rules, common_cond, extra_attrs, expected",
    [
        (
            Transaction(extractor="MOCK_EXTRACTOR"),
            [
                TxnMatchVars(
                    cond=SimpleTxnMatchRule(extractor=StrExactMatch(equals="OTHER")),
                ),
                TxnMatchVars(
                    cond=SimpleTxnMatchRule(
                        extractor=StrExactMatch(equals="MOCK_EXTRACTOR")
                    ),
                    vars=dict(foo="bar"),
                ),
            ],
            None,
            None,
            (
                TxnMatchVars(
                    cond=SimpleTxnMatchRule(
                        extractor=StrExactMatch(equals="MOCK_EXTRACTOR")
                    ),
                    vars=dict(foo="bar"),
                ),
                {},
            ),
        ),
        (
            Transaction(extractor="MOCK_EXTRACTOR"),
            [
                TxnMatchVars(
                    cond=SimpleTxnMatchRule(extractor=StrExactMatch(equals="OTHER")),
                    vars=dict(eggs="spam"),
                ),
                TxnMatchVars(
                    cond=SimpleTxnMatchRule(
                        extractor=StrExactMatch(equals="MOCK_EXTRACTOR")
                    ),
                    vars=dict(foo="bar"),
                ),
            ],
            SimpleTxnMatchRule(payee=StrExactMatch(equals="PAYEE")),
            None,
            (None, {}),
        ),
        (
            Transaction(extractor="MOCK_EXTRACTOR", payee="PAYEE"),
            [
                TxnMatchVars(
                    cond=SimpleTxnMatchRule(extractor=StrExactMatch(equals="OTHER")),
                    vars=dict(eggs="spam"),
                ),
                TxnMatchVars(
                    cond=SimpleTxnMatchRule(
                        extractor=StrExactMatch(equals="MOCK_EXTRACTOR")
                    ),
                    vars=dict(foo="bar"),
                ),
            ],
            SimpleTxnMatchRule(payee=StrExactMatch(equals="PAYEE")),
            None,
            (
                TxnMatchVars(
                    cond=SimpleTxnMatchRule(
                        extractor=StrExactMatch(equals="MOCK_EXTRACTOR")
                    ),
                    vars=dict(foo="bar"),
                ),
                {},
            ),
        ),
        (
            Transaction(extractor="MOCK_EXTRACTOR"),
            [
                TxnMatchVars(
                    cond=SimpleTxnMatchRule(extractor=StrExactMatch(equals="OTHER")),
                    vars=dict(eggs="spam"),
                ),
                TxnMatchVars(
                    cond=SimpleTxnMatchRule(extractor=StrExactMatch(equals="NOPE")),
                    vars=dict(foo="bar"),
                ),
            ],
            None,
            None,
            (None, {}),
        ),
        pytest.param(
            Transaction(extractor="MOCK_EXTRACTOR", payee="PAYEE"),
            [
                TxnMatchVars(
                    cond=SimpleTxnMatchRule(extractor=StrExactMatch(equals="OTHER")),
                    vars=dict(eggs="spam"),
                ),
                TxnMatchVars(
                    cond=ExtendedSimpleTxnMatchRule(
                        extra_key0=StrExactMatch(equals="MOCK_VAL")
                    ),
                    vars=dict(foo="bar"),
                ),
            ],
            SimpleTxnMatchRule(payee=StrExactMatch(equals="PAYEE")),
            dict(extra_key0="MOCK_VAL"),
            (
                TxnMatchVars(
                    cond=ExtendedSimpleTxnMatchRule(
                        extra_key0=StrExactMatch(equals="MOCK_VAL")
                    ),
                    vars=dict(foo="bar"),
                ),
                {},
            ),
            id="extra-attrs",
        ),
        pytest.param(
            Transaction(extractor="MOCK_EXTRACTOR", payee="MOCK_PAYEE"),
            [
                TxnMatchVars(
                    cond=SimpleTxnMatchRule(extractor="MOCK_(?P<extractor_name>.+)"),
                    vars=dict(eggs="spam"),
                ),
                TxnMatchVars(
                    cond=SimpleTxnMatchRule(extractor=StrExactMatch(equals="OTHER")),
                    vars=dict(foo="bar"),
                ),
            ],
            SimpleTxnMatchRule(payee="MOCK_(?P<payee_name>.+)"),
            None,
            (
                TxnMatchVars(
                    cond=SimpleTxnMatchRule(extractor="MOCK_(?P<extractor_name>.+)"),
                    vars=dict(eggs="spam"),
                ),
                dict(payee_name="PAYEE", extractor_name="EXTRACTOR"),
            ),
            id="named-group",
        ),
        pytest.param(
            Transaction(extractor="MOCK_EXTRACTOR", payee="MOCK_PAYEE"),
            [
                TxnMatchVars(
                    cond=SimpleTxnMatchRule(extractor="MOCK_(?P<my_val>.+)"),
                    vars=dict(eggs="spam"),
                ),
                TxnMatchVars(
                    cond=SimpleTxnMatchRule(extractor=StrExactMatch(equals="OTHER")),
                    vars=dict(foo="bar"),
                ),
            ],
            SimpleTxnMatchRule(payee="MOCK_(?P<my_val>.+)"),
            None,
            (
                TxnMatchVars(
                    cond=SimpleTxnMatchRule(extractor="MOCK_(?P<my_val>.+)"),
                    vars=dict(eggs="spam"),
                ),
                dict(my_val="EXTRACTOR"),
            ),
            id="named-group-order",
        ),
    ],
)
def test_match_transaction_with_vars(
    txn: Transaction,
    rules: list[TxnMatchVars],
    common_cond: SimpleTxnMatchRule | None,
    extra_attrs: dict,
    expected: typing.Tuple[TxnMatchVars, dict],
):
    assert (
        match_transaction_with_vars(
            txn, rules, common_condition=common_cond, extra_attrs=extra_attrs
        )
        == expected
    )


@pytest.mark.parametrize(
    "txn, input_config, import_rules, extra_attrs, expected, expected_result",
    [
        pytest.param(
            Transaction(
                extractor="MOCK_EXTRACTOR",
                file="mock.csv",
                lineno=123,
                desc="MOCK_DESC",
                source_account="Foobar",
                date=datetime.date(2024, 5, 5),
                currency="BTC",
                amount=decimal.Decimal("123.45"),
            ),
            InputConfigDetails(
                prepend_postings=[
                    PostingTemplate(
                        account="Expenses:Food",
                        amount=AmountTemplate(
                            number="{{ -(amount - 5) }}",
                            currency="{{ currency }}",
                        ),
                    ),
                ],
                append_postings=[
                    PostingTemplate(
                        account="Expenses:Fees",
                        amount=AmountTemplate(
                            number="-5",
                            currency="{{ currency }}",
                        ),
                    ),
                ],
            ),
            [
                ImportRule(
                    match=SimpleTxnMatchRule(
                        extractor=StrExactMatch(equals="MOCK_EXTRACTOR")
                    ),
                    actions=[
                        ActionAddTxn(
                            file="{{ extractor }}.bean",
                            txn=TransactionTemplate(
                                postings=[
                                    PostingTemplate(
                                        account="Assets:Bank:{{ source_account }}",
                                        amount=AmountTemplate(
                                            number="{{ amount }}",
                                            currency="{{ currency }}",
                                        ),
                                    ),
                                ]
                            ),
                        )
                    ],
                )
            ],
            None,
            [
                GeneratedTransaction(
                    id="mock.csv:123",
                    sources=["mock.csv"],
                    date="2024-05-05",
                    file="MOCK_EXTRACTOR.bean",
                    flag="*",
                    narration="MOCK_DESC",
                    postings=[
                        GeneratedPosting(
                            account="Expenses:Food",
                            amount=Amount(
                                number="-118.45",
                                currency="BTC",
                            ),
                        ),
                        GeneratedPosting(
                            account="Assets:Bank:Foobar",
                            amount=Amount(
                                number="123.45",
                                currency="BTC",
                            ),
                        ),
                        GeneratedPosting(
                            account="Expenses:Fees",
                            amount=Amount(
                                number="-5",
                                currency="BTC",
                            ),
                        ),
                    ],
                )
            ],
            None,
            id="generic",
        ),
        pytest.param(
            Transaction(
                extractor="MOCK_EXTRACTOR",
                file="mock.csv",
                lineno=123,
                desc="MOCK_DESC",
                source_account="Foobar",
                date=datetime.date(2024, 5, 5),
                currency="BTC",
                amount=decimal.Decimal("123.45"),
            ),
            InputConfigDetails(
                prepend_postings=[
                    PostingTemplate(
                        account="Expenses:Food",
                        amount=AmountTemplate(
                            number="{{ -(amount - 5) }}",
                            currency="{{ currency }}",
                        ),
                    ),
                ],
                append_postings=[
                    PostingTemplate(
                        account="Expenses:Fees",
                        amount=AmountTemplate(
                            number="-5",
                            currency="{{ currency }}",
                        ),
                    ),
                ],
            ),
            [
                ImportRule(
                    match=ExtendedSimpleTxnMatchRule(
                        extra_key0=StrExactMatch(equals="prefixed_btc")
                    ),
                    actions=[
                        ActionAddTxn(
                            file="{{ extractor }}.bean",
                            txn=TransactionTemplate(
                                narration="{{ extra_key0 }}",
                                postings=[
                                    PostingTemplate(
                                        account="Assets:Bank:{{ source_account }}",
                                        amount=AmountTemplate(
                                            number="{{ amount }}",
                                            currency="{{ currency }}",
                                        ),
                                    ),
                                ],
                            ),
                        )
                    ],
                )
            ],
            dict(extra_key0="prefixed_{{ currency | lower }}"),
            [
                GeneratedTransaction(
                    id="mock.csv:123",
                    sources=["mock.csv"],
                    date="2024-05-05",
                    file="MOCK_EXTRACTOR.bean",
                    flag="*",
                    narration="prefixed_btc",
                    postings=[
                        GeneratedPosting(
                            account="Expenses:Food",
                            amount=Amount(
                                number="-118.45",
                                currency="BTC",
                            ),
                        ),
                        GeneratedPosting(
                            account="Assets:Bank:Foobar",
                            amount=Amount(
                                number="123.45",
                                currency="BTC",
                            ),
                        ),
                        GeneratedPosting(
                            account="Expenses:Fees",
                            amount=Amount(
                                number="-5",
                                currency="BTC",
                            ),
                        ),
                    ],
                )
            ],
            None,
            id="extra-attrs",
        ),
        pytest.param(
            Transaction(
                extractor="MOCK_EXTRACTOR",
                file="mock.csv",
                lineno=123,
                desc="MOCK_DESC",
                source_account="Foobar",
                date=datetime.date(2024, 5, 5),
                currency="BTC",
                amount=decimal.Decimal("123.45"),
            ),
            InputConfigDetails(
                prepend_postings=[
                    PostingTemplate(
                        account="Expenses:Food",
                        amount=AmountTemplate(
                            number="{{ -(amount - 5) }}",
                            currency="{{ currency }}",
                        ),
                    ),
                ],
                append_postings=[
                    PostingTemplate(
                        account="Expenses:Fees",
                        amount=AmountTemplate(
                            number="-5",
                            currency="{{ currency }}",
                        ),
                    ),
                ],
            ),
            [
                ImportRule(
                    common_cond=SimpleTxnMatchRule(
                        source_account=StrExactMatch(equals="Foobar")
                    ),
                    match=[
                        TxnMatchVars(
                            cond=SimpleTxnMatchRule(
                                extractor=StrExactMatch(equals="MOCK_EXTRACTOR")
                            ),
                            vars=dict(foo="bar{{ 123 }}"),
                        )
                    ],
                    actions=[
                        ActionAddTxn(
                            file="{{ extractor }}.bean",
                            txn=TransactionTemplate(
                                metadata=[
                                    MetadataItemTemplate(
                                        name="var_value", value="{{ foo }}"
                                    )
                                ],
                                postings=[
                                    PostingTemplate(
                                        account="Assets:Bank:{{ source_account }}",
                                        amount=AmountTemplate(
                                            number="{{ amount }}",
                                            currency="{{ currency }}",
                                        ),
                                    ),
                                ],
                            ),
                        )
                    ],
                )
            ],
            None,
            [
                GeneratedTransaction(
                    id="mock.csv:123",
                    sources=["mock.csv"],
                    date="2024-05-05",
                    file="MOCK_EXTRACTOR.bean",
                    flag="*",
                    narration="MOCK_DESC",
                    metadata=[
                        MetadataItem(name="var_value", value="bar123"),
                    ],
                    postings=[
                        GeneratedPosting(
                            account="Expenses:Food",
                            amount=Amount(
                                number="-118.45",
                                currency="BTC",
                            ),
                        ),
                        GeneratedPosting(
                            account="Assets:Bank:Foobar",
                            amount=Amount(
                                number="123.45",
                                currency="BTC",
                            ),
                        ),
                        GeneratedPosting(
                            account="Expenses:Fees",
                            amount=Amount(
                                number="-5",
                                currency="BTC",
                            ),
                        ),
                    ],
                )
            ],
            None,
            id="match-with-vars",
        ),
        pytest.param(
            Transaction(
                extractor="MOCK_EXTRACTOR",
                file="mock.csv",
                lineno=123,
                desc="MOCK_DESC",
                source_account="Foobar",
                date=datetime.date(2024, 5, 5),
                currency="BTC",
                amount=decimal.Decimal("123.45"),
            ),
            InputConfigDetails(
                default_txn=TransactionTemplate(
                    id="my-{{ file }}:{{ lineno }}",
                    date="2024-01-01",
                    flag="!",
                    narration="my-{{ desc }}",
                    postings=[
                        PostingTemplate(
                            account="Assets:Bank:{{ source_account }}",
                            amount=AmountTemplate(
                                number="{{ amount }}",
                                currency="{{ currency }}",
                            ),
                        ),
                    ],
                ),
            ),
            [
                ImportRule(
                    match=SimpleTxnMatchRule(
                        extractor=StrExactMatch(equals="MOCK_EXTRACTOR")
                    ),
                    actions=[
                        ActionAddTxn(
                            file="{{ extractor }}.bean",
                            txn=TransactionTemplate(),
                        )
                    ],
                )
            ],
            None,
            [
                GeneratedTransaction(
                    id="my-mock.csv:123",
                    sources=["mock.csv"],
                    date="2024-01-01",
                    file="MOCK_EXTRACTOR.bean",
                    flag="!",
                    narration="my-MOCK_DESC",
                    postings=[
                        GeneratedPosting(
                            account="Assets:Bank:Foobar",
                            amount=Amount(
                                number="123.45",
                                currency="BTC",
                            ),
                        ),
                    ],
                )
            ],
            None,
            id="default-values",
        ),
        pytest.param(
            Transaction(
                extractor="MOCK_EXTRACTOR",
                file="mock.csv",
                lineno=123,
                desc="MOCK_DESC",
                source_account="Foobar",
                date=datetime.date(2024, 5, 5),
                currency="BTC",
                amount=decimal.Decimal("123.45"),
            ),
            InputConfigDetails(),
            [
                ImportRule(
                    match=SimpleTxnMatchRule(
                        extractor=StrExactMatch(equals="MOCK_EXTRACTOR")
                    ),
                    actions=[
                        ActionAddTxn(
                            file="{{ extractor }}.bean",
                            txn=TransactionTemplate(
                                payee="{{ omit }}",
                                postings=[
                                    PostingTemplate(
                                        account="Assets:Bank:Foobar",
                                        amount=AmountTemplate(
                                            number="{{ amount }}",
                                            currency="{{ currency }}",
                                        ),
                                    ),
                                ],
                            ),
                        )
                    ],
                )
            ],
            None,
            [
                GeneratedTransaction(
                    id="mock.csv:123",
                    sources=["mock.csv"],
                    date="2024-05-05",
                    file="MOCK_EXTRACTOR.bean",
                    flag="*",
                    narration="MOCK_DESC",
                    postings=[
                        GeneratedPosting(
                            account="Assets:Bank:Foobar",
                            amount=Amount(
                                number="123.45",
                                currency="BTC",
                            ),
                        ),
                    ],
                )
            ],
            None,
            id="omit-token",
        ),
        pytest.param(
            Transaction(
                extractor="MOCK_EXTRACTOR",
                file="mock.csv",
                lineno=123,
                desc="MOCK_DESC",
                source_account="Foobar",
                date=datetime.date(2024, 5, 5),
                currency="BTC",
                amount=decimal.Decimal("123.45"),
            ),
            InputConfigDetails(
                prepend_postings=[
                    PostingTemplate(
                        account="Expenses:Food",
                        amount=AmountTemplate(
                            number="{{ -(amount - 5) }}",
                            currency="{{ currency }}",
                        ),
                    ),
                ],
                append_postings=[
                    PostingTemplate(
                        account="Expenses:Fees",
                        amount=AmountTemplate(
                            number="-5",
                            currency="{{ currency }}",
                        ),
                    ),
                ],
            ),
            [
                ImportRule(
                    match=SimpleTxnMatchRule(
                        extractor=StrExactMatch(equals="OTHER_MOCK_EXTRACTOR")
                    ),
                    actions=[],
                )
            ],
            None,
            [],
            UnprocessedTransaction(
                txn=Transaction(
                    extractor="MOCK_EXTRACTOR",
                    file="mock.csv",
                    lineno=123,
                    desc="MOCK_DESC",
                    source_account="Foobar",
                    date=datetime.date(2024, 5, 5),
                    currency="BTC",
                    amount=decimal.Decimal("123.45"),
                ),
                import_id="mock.csv:123",
                prepending_postings=[
                    GeneratedPosting(
                        account="Expenses:Food",
                        amount=Amount(number="-118.45", currency="BTC"),
                        price=None,
                        cost=None,
                    ),
                ],
                appending_postings=[
                    GeneratedPosting(
                        account="Expenses:Fees",
                        amount=Amount(number="-5", currency="BTC"),
                        price=None,
                        cost=None,
                    ),
                ],
            ),
            id="no-match",
        ),
        pytest.param(
            Transaction(
                extractor="MOCK_EXTRACTOR",
                file="mock.csv",
                lineno=123,
                desc="MOCK_DESC",
                source_account="Foobar",
                date=datetime.date(2024, 5, 5),
                currency="BTC",
                amount=decimal.Decimal("123.45"),
            ),
            InputConfigDetails(),
            [
                ImportRule(
                    match=SimpleTxnMatchRule(
                        extractor=StrExactMatch(equals="MOCK_EXTRACTOR")
                    ),
                    actions=[
                        ActionDelTxn(
                            txn=DeleteTransactionTemplate(
                                id="id-{{ file }}:{{ lineno }}"
                            )
                        )
                    ],
                )
            ],
            None,
            [
                DeletedTransaction(id="id-mock.csv:123"),
            ],
            None,
            id="delete",
        ),
        pytest.param(
            Transaction(
                extractor="MOCK_EXTRACTOR",
                file="mock.csv",
                lineno=123,
                desc="MOCK_DESC",
                source_account="Foobar",
                date=datetime.date(2024, 5, 5),
                currency="BTC",
                amount=decimal.Decimal("123.45"),
            ),
            InputConfigDetails(),
            [
                ImportRule(
                    match=SimpleTxnMatchRule(
                        extractor=StrExactMatch(equals="MOCK_EXTRACTOR")
                    ),
                    actions=[ActionDelTxn()],
                )
            ],
            None,
            [
                DeletedTransaction(id="mock.csv:123"),
            ],
            None,
            id="delete-with-default-template",
        ),
        pytest.param(
            Transaction(
                extractor="MOCK_EXTRACTOR",
                file="mock.csv",
                lineno=123,
                desc="MOCK_DESC",
                source_account="Foobar",
                date=datetime.date(2024, 5, 5),
                currency="BTC",
                amount=decimal.Decimal("123.45"),
            ),
            InputConfigDetails(),
            [
                ImportRule(
                    match=SimpleTxnMatchRule(
                        extractor=StrExactMatch(equals="MOCK_EXTRACTOR")
                    ),
                    actions=[ActionIgnore()],
                )
            ],
            None,
            [],
            None,
            id="ignore",
        ),
        pytest.param(
            Transaction(
                extractor="MOCK_EXTRACTOR",
                file="mock.csv",
                lineno=123,
                desc="MOCK_DESC",
                source_account="Foobar",
                date=datetime.date(2024, 5, 5),
                currency="BTC",
                amount=decimal.Decimal("123.45"),
            ),
            None,
            [
                ImportRule(
                    match=SimpleTxnMatchRule(
                        extractor=StrExactMatch(equals="MOCK_EXTRACTOR")
                    ),
                    actions=[
                        ActionAddTxn(
                            file="{{ extractor }}.bean",
                            txn=TransactionTemplate(
                                postings=[
                                    PostingTemplate(
                                        account="Expenses:Food",
                                        amount=AmountTemplate(
                                            number="{{ -amount }}",
                                            currency="{{ currency }}",
                                        ),
                                    ),
                                    PostingTemplate(
                                        account="Assets:Bank:{{ source_account }}",
                                        amount=AmountTemplate(
                                            number="{{ amount }}",
                                            currency="{{ currency }}",
                                        ),
                                    ),
                                ]
                            ),
                        )
                    ],
                )
            ],
            None,
            [
                GeneratedTransaction(
                    id="mock.csv:123",
                    sources=["mock.csv"],
                    date="2024-05-05",
                    file="MOCK_EXTRACTOR.bean",
                    flag="*",
                    narration="MOCK_DESC",
                    postings=[
                        GeneratedPosting(
                            account="Expenses:Food",
                            amount=Amount(
                                number="-123.45",
                                currency="BTC",
                            ),
                        ),
                        GeneratedPosting(
                            account="Assets:Bank:Foobar",
                            amount=Amount(
                                number="123.45",
                                currency="BTC",
                            ),
                        ),
                    ],
                )
            ],
            None,
            id="no-config-value",
        ),
    ],
)
def test_process_transaction(
    template_env: SandboxedEnvironment,
    input_config: InputConfigDetails | None,
    import_rules: list[ImportRule],
    txn: Transaction,
    extra_attrs: dict,
    expected: list[GeneratedTransaction],
    expected_result: UnprocessedTransaction | None,
):
    result = None

    def get_result():
        nonlocal result
        result = yield from process_transaction(
            template_env=template_env,
            input_config=input_config,
            import_rules=import_rules,
            txn=txn,
            extra_attrs=extra_attrs,
        )

    assert list(get_result()) == expected
    assert result == expected_result


@pytest.mark.parametrize(
    "match, values, expected",
    [
        (
            "import-data/connect/{{ foo }}",
            dict(foo="bar.csv"),
            "import-data/connect/bar.csv",
        ),
        (
            "import-data/connect/eggs.csv",
            dict(foo="bar.csv"),
            "import-data/connect/eggs.csv",
        ),
        (
            StrExactMatch(equals="import-data/connect/{{ foo }}"),
            dict(foo="bar.csv"),
            StrExactMatch(equals="import-data/connect/bar.csv"),
        ),
        (
            StrRegexMatch(regex="import-data/connect/{{ foo }}"),
            dict(foo="bar.csv"),
            StrRegexMatch(regex="import-data/connect/bar.csv"),
        ),
    ],
)
def test_render_input_config_match(
    template_env: SandboxedEnvironment,
    match: SimpleFileMatch,
    values: dict,
    expected: SimpleFileMatch,
):
    render_str = lambda value: template_env.from_string(value).render(values)
    assert render_input_config_match(render_str=render_str, match=match) == expected


@pytest.mark.parametrize(
    "inputs, expected",
    [
        pytest.param(
            [
                InputConfig(
                    match="import-data/connect/{{ match_path }}",
                    config=InputConfigDetails(
                        extractor="{{ src_extractor }}",
                        default_file="{{ default_file }}",
                        prepend_postings=[
                            PostingTemplate(
                                account="Expenses:Food",
                                amount=AmountTemplate(
                                    number="{{ -(amount - 5) }}",
                                    currency="{{ currency }}",
                                ),
                            ),
                        ],
                    ),
                    loop=[
                        dict(
                            match_path="bar.csv",
                            src_extractor="mercury",
                            default_file="output.bean",
                        ),
                        dict(
                            match_path="eggs.csv",
                            src_extractor="chase",
                            default_file="eggs.bean",
                        ),
                    ],
                ),
                InputConfig(
                    match="import-data/connect/other.csv",
                    config=InputConfigDetails(
                        prepend_postings=[
                            PostingTemplate(
                                account="Expenses:Other",
                                amount=AmountTemplate(
                                    number="{{ -(amount - 5) }}",
                                    currency="{{ currency }}",
                                ),
                            ),
                        ],
                    ),
                ),
            ],
            [
                RenderedInputConfig(
                    input_config=InputConfig(
                        match="import-data/connect/bar.csv",
                        config=InputConfigDetails(
                            extractor="mercury",
                            default_file="{{ default_file }}",
                            prepend_postings=[
                                PostingTemplate(
                                    account="Expenses:Food",
                                    amount=AmountTemplate(
                                        number="{{ -(amount - 5) }}",
                                        currency="{{ currency }}",
                                    ),
                                ),
                            ],
                        ),
                    ),
                    values=dict(
                        match_path="bar.csv",
                        src_extractor="mercury",
                        default_file="output.bean",
                    ),
                ),
                RenderedInputConfig(
                    input_config=InputConfig(
                        match="import-data/connect/eggs.csv",
                        config=InputConfigDetails(
                            extractor="chase",
                            default_file="{{ default_file }}",
                            prepend_postings=[
                                PostingTemplate(
                                    account="Expenses:Food",
                                    amount=AmountTemplate(
                                        number="{{ -(amount - 5) }}",
                                        currency="{{ currency }}",
                                    ),
                                ),
                            ],
                        ),
                    ),
                    values=dict(
                        match_path="eggs.csv",
                        src_extractor="chase",
                        default_file="eggs.bean",
                    ),
                ),
                RenderedInputConfig(
                    input_config=InputConfig(
                        match="import-data/connect/other.csv",
                        config=InputConfigDetails(
                            prepend_postings=[
                                PostingTemplate(
                                    account="Expenses:Other",
                                    amount=AmountTemplate(
                                        number="{{ -(amount - 5) }}",
                                        currency="{{ currency }}",
                                    ),
                                ),
                            ],
                        ),
                    ),
                ),
            ],
            id="basic",
        ),
        pytest.param(
            [
                InputConfig(
                    match="import-data/connect/{{ match_path }}",
                    config=InputConfigDetails(
                        extractor="{{ src_extractor }}",
                        default_file="{{ default_file }}",
                        prepend_postings=[
                            PostingTemplate(
                                account="Expenses:Food",
                                amount=AmountTemplate(
                                    number="{{ -(amount - 5) }}",
                                    currency="{{ currency }}",
                                ),
                            ),
                        ],
                    ),
                    filter=[
                        RawFilterFieldOperation(
                            field="{{ field }}",
                            op="{{ op }}",
                            value="{{ value }}",
                        ),
                    ],
                    loop=[
                        dict(
                            match_path="bar.csv",
                            src_extractor="mercury",
                            default_file="output.bean",
                            field="date",
                            op=">=",
                            value="2025-01-01",
                        ),
                        dict(
                            match_path="eggs.csv",
                            src_extractor="chase",
                            default_file="eggs.bean",
                            field="lineno",
                            op="!=",
                            value="1234",
                        ),
                    ],
                ),
                InputConfig(
                    match="import-data/connect/other.csv",
                    config=InputConfigDetails(
                        prepend_postings=[
                            PostingTemplate(
                                account="Expenses:Other",
                                amount=AmountTemplate(
                                    number="{{ -(amount - 5) }}",
                                    currency="{{ currency }}",
                                ),
                            ),
                        ],
                    ),
                    filter=[
                        RawFilterFieldOperation(
                            field="mock_field",
                            op=FilterOperator.greater_equal.value,
                            value="mock_value",
                        ),
                    ],
                ),
            ],
            [
                RenderedInputConfig(
                    input_config=InputConfig(
                        match="import-data/connect/bar.csv",
                        config=InputConfigDetails(
                            extractor="mercury",
                            default_file="{{ default_file }}",
                            prepend_postings=[
                                PostingTemplate(
                                    account="Expenses:Food",
                                    amount=AmountTemplate(
                                        number="{{ -(amount - 5) }}",
                                        currency="{{ currency }}",
                                    ),
                                ),
                            ],
                        ),
                    ),
                    filter=[
                        FilterFieldOperation(
                            field="date",
                            op=FilterOperator.greater_equal,
                            value="2025-01-01",
                        ),
                    ],
                    values=dict(
                        match_path="bar.csv",
                        src_extractor="mercury",
                        default_file="output.bean",
                        field="date",
                        op=">=",
                        value="2025-01-01",
                    ),
                ),
                RenderedInputConfig(
                    input_config=InputConfig(
                        match="import-data/connect/eggs.csv",
                        config=InputConfigDetails(
                            extractor="chase",
                            default_file="{{ default_file }}",
                            prepend_postings=[
                                PostingTemplate(
                                    account="Expenses:Food",
                                    amount=AmountTemplate(
                                        number="{{ -(amount - 5) }}",
                                        currency="{{ currency }}",
                                    ),
                                ),
                            ],
                        ),
                    ),
                    filter=[
                        FilterFieldOperation(
                            field="lineno",
                            op=FilterOperator.not_equal,
                            value="1234",
                        ),
                    ],
                    values=dict(
                        match_path="eggs.csv",
                        src_extractor="chase",
                        default_file="eggs.bean",
                        field="lineno",
                        op="!=",
                        value="1234",
                    ),
                ),
                RenderedInputConfig(
                    input_config=InputConfig(
                        match="import-data/connect/other.csv",
                        config=InputConfigDetails(
                            prepend_postings=[
                                PostingTemplate(
                                    account="Expenses:Other",
                                    amount=AmountTemplate(
                                        number="{{ -(amount - 5) }}",
                                        currency="{{ currency }}",
                                    ),
                                ),
                            ],
                        ),
                    ),
                    filter=[
                        FilterFieldOperation(
                            field="mock_field",
                            op=FilterOperator.greater_equal,
                            value="mock_value",
                        ),
                    ],
                ),
            ],
            id="filter",
        ),
        pytest.param(
            [
                InputConfig(
                    match="import-data/connect/{{ match_path }}",
                    config=InputConfigDetails(
                        extractor="{{ src_extractor | default(omit) }}",
                        default_file="{{ default_file }}",
                        prepend_postings=[
                            PostingTemplate(
                                account="Expenses:Food",
                                amount=AmountTemplate(
                                    number="{{ -(amount - 5) }}",
                                    currency="{{ currency }}",
                                ),
                            ),
                        ],
                    ),
                    loop=[
                        dict(
                            match_path="bar.csv",
                            default_file="output.bean",
                        ),
                    ],
                ),
            ],
            [
                RenderedInputConfig(
                    input_config=InputConfig(
                        match="import-data/connect/bar.csv",
                        config=InputConfigDetails(
                            default_file="{{ default_file }}",
                            prepend_postings=[
                                PostingTemplate(
                                    account="Expenses:Food",
                                    amount=AmountTemplate(
                                        number="{{ -(amount - 5) }}",
                                        currency="{{ currency }}",
                                    ),
                                ),
                            ],
                        ),
                    ),
                    values=dict(
                        match_path="bar.csv",
                        default_file="output.bean",
                    ),
                ),
            ],
            id="omit",
        ),
    ],
)
def test_expand_input_loops(
    template_env: SandboxedEnvironment,
    inputs: list[InputConfig],
    expected: list[RenderedInputConfig],
):
    omit_token = "MOCK_OMIT_TOKEN"
    assert (
        list(
            expand_input_loops(
                template_env=template_env, inputs=inputs, omit_token=omit_token
            )
        )
        == expected
    )


@pytest.mark.parametrize(
    "values, raw_filter, expected",
    [
        pytest.param(
            dict(field="mock_field", op=">=", value="mock_value"),
            [
                RawFilterFieldOperation(
                    field="{{ field }}",
                    op="{{ op }}",
                    value="{{ value }}",
                ),
                RawFilterFieldOperation(
                    field="{{ field }}_2",
                    op="==",
                    value="{{ value }}_2",
                ),
            ],
            [
                FilterFieldOperation(
                    field="mock_field",
                    op=FilterOperator.greater_equal,
                    value="mock_value",
                ),
                FilterFieldOperation(
                    field="mock_field_2",
                    op=FilterOperator.equal,
                    value="mock_value_2",
                ),
            ],
            id="list",
        ),
        pytest.param(
            dict(
                filter=FiltersAdapter.dump_python(
                    [
                        FilterFieldOperation(
                            field="mock_field",
                            op=FilterOperator.greater_equal,
                            value="mock_value",
                        ),
                        FilterFieldOperation(
                            field="mock_field_2",
                            op=FilterOperator.equal,
                            value="mock_value_2",
                        ),
                    ],
                    mode="json",
                )
            ),
            "{{ filter }}",
            [
                FilterFieldOperation(
                    field="mock_field",
                    op=FilterOperator.greater_equal,
                    value="mock_value",
                ),
                FilterFieldOperation(
                    field="mock_field_2",
                    op=FilterOperator.equal,
                    value="mock_value_2",
                ),
            ],
            id="render-str-eval",
        ),
        pytest.param(
            dict(),
            "{{ omit }}",
            None,
            id="omit",
        ),
    ],
)
def test_eval_filter(
    template_env: SandboxedEnvironment,
    values: dict,
    raw_filter: RawFilter,
    expected: list[Filter] | None,
):
    omit_token = "MOCK_OMIT_TOKEN"
    render_str = lambda value: template_env.from_string(value).render(
        dict(omit=omit_token) | values
    )
    assert (
        eval_filter(render_str=render_str, omit_token=omit_token, raw_filter=raw_filter)
        == expected
    )


@pytest.mark.parametrize(
    "operation, txns, expected",
    [
        pytest.param(
            FilterFieldOperation(
                field="date", op=FilterOperator.greater_equal, value="2025-01-01"
            ),
            [
                Transaction(extractor="mercury", date=datetime.date(2025, 1, 1)),
                Transaction(extractor="mercury", date=datetime.date(2024, 12, 31)),
            ],
            [True, False],
            id="date-field",
        ),
        pytest.param(
            FilterFieldOperation(
                field="timestamp",
                op=FilterOperator.greater_equal,
                value="2025-01-01T12:16:00",
            ),
            [
                Transaction(
                    extractor="mercury", timestamp=datetime.datetime(2025, 1, 1, 12, 15)
                ),
                Transaction(
                    extractor="mercury", timestamp=datetime.datetime(2025, 1, 1, 12, 16)
                ),
            ],
            [False, True],
            id="datetime-field",
        ),
        pytest.param(
            FilterFieldOperation(
                field="lineno", op=FilterOperator.greater_equal, value="1234"
            ),
            [
                Transaction(extractor="mercury", lineno=1233),
                Transaction(extractor="mercury", lineno=1234),
                Transaction(extractor="mercury", lineno=1235),
            ],
            [False, True, True],
            id="int-field",
        ),
        pytest.param(
            FilterFieldOperation(
                field="extractor", op=FilterOperator.equal, value="chase"
            ),
            [
                Transaction(extractor="mercury", lineno=1233),
                Transaction(extractor="mercury", lineno=1235),
                Transaction(extractor="chase", lineno=5),
            ],
            [False, False, True],
            id="int-field",
        ),
        pytest.param(
            FilterFieldOperation(
                field="amount", op=FilterOperator.less_equal, value="12.33"
            ),
            [
                Transaction(extractor="mercury", amount=decimal.Decimal("12.34")),
                Transaction(extractor="mercury", amount=decimal.Decimal("12.33")),
            ],
            [False, True],
            id="decimal-field",
        ),
    ],
)
def test_filter_transaction(
    operation: FilterFieldOperation, txns: list[Transaction], expected: list[bool]
):
    results = list(map(functools.partial(filter_transaction, operation), txns))
    assert results == expected


@pytest.mark.parametrize(
    "folder, expected",
    [
        (
            "simple-mercury",
            [
                UnprocessedTransaction(
                    txn=Transaction(
                        extractor="mercury",
                        file="mercury.csv",
                        lineno=1,
                        reversed_lineno=-4,
                        date=datetime.date(2024, 4, 17),
                        post_date=None,
                        timestamp=datetime.datetime(
                            2024, 4, 17, 21, 30, 40, tzinfo=pytz.UTC
                        ),
                        timezone="UTC",
                        desc="GUSTO",
                        bank_desc="GUSTO; FEE 111111; Launch Platform LLC",
                        amount=decimal.Decimal("-46.00"),
                        currency="",
                        category="",
                        status="Sent",
                        source_account="Mercury Checking xx12",
                        note="",
                        reference="",
                        gl_code="",
                        name_on_card="",
                        last_four_digits="",
                        extra=None,
                    ),
                    import_id="mercury.csv:-4",
                    prepending_postings=[
                        GeneratedPosting(
                            account="Assets:Bank:US:Mercury",
                            amount=Amount(number="-46.00", currency="USD"),
                            price=None,
                            cost=None,
                        ),
                    ],
                ),
                GeneratedTransaction(
                    file="output.bean",
                    sources=["mercury.csv"],
                    id="mercury.csv:-3",
                    date="2024-04-16",
                    flag="*",
                    narration="Amazon Web Services",
                    payee=None,
                    tags=["MyTag"],
                    links=["MyLink"],
                    metadata=[MetadataItem(name="meta-name", value="meta-value")],
                    postings=[
                        GeneratedPosting(
                            account="Assets:Bank:US:Mercury",
                            amount=Amount(
                                number="-353.63",
                                currency="USD",
                            ),
                        ),
                        GeneratedPosting(
                            account="Expenses:FooBar",
                            amount=Amount(number="353.63", currency="USD"),
                        ),
                    ],
                ),
                UnprocessedTransaction(
                    txn=Transaction(
                        extractor="mercury",
                        file="mercury.csv",
                        lineno=3,
                        reversed_lineno=-2,
                        date=datetime.date(2024, 4, 16),
                        post_date=None,
                        timestamp=datetime.datetime(
                            2024, 4, 16, 3, 24, 57, tzinfo=pytz.UTC
                        ),
                        timezone="UTC",
                        desc="Adobe",
                        bank_desc="ADOBE  *ADOBE",
                        amount=decimal.Decimal("-54.99"),
                        currency="USD",
                        category="Software",
                        status="Sent",
                        type=None,
                        source_account="Mercury Credit",
                        dest_account=None,
                        note="",
                        reference="",
                        payee=None,
                        gl_code="",
                        name_on_card="Fang-Pen Lin",
                        last_four_digits="5678",
                        extra=None,
                    ),
                    import_id="mercury.csv:-2",
                    prepending_postings=[
                        GeneratedPosting(
                            account="Assets:Bank:US:Mercury",
                            amount=Amount(number="-54.99", currency="USD"),
                            price=None,
                            cost=None,
                        ),
                    ],
                ),
                UnprocessedTransaction(
                    txn=Transaction(
                        extractor="mercury",
                        file="mercury.csv",
                        lineno=4,
                        reversed_lineno=-1,
                        date=datetime.date(2024, 4, 15),
                        timestamp=datetime.datetime(
                            2024, 4, 15, 14, 35, 37, tzinfo=pytz.UTC
                        ),
                        timezone="UTC",
                        desc="Jane Doe",
                        bank_desc="Send Money transaction initiated on Mercury",
                        amount=decimal.Decimal("-1500.00"),
                        currency="",
                        category="",
                        status="Sent",
                        source_account="Mercury Checking xx1234",
                        note="",
                        reference="Profit distribution",
                        gl_code="",
                        name_on_card="",
                        last_four_digits="",
                        extra=None,
                    ),
                    prepending_postings=[
                        GeneratedPosting(
                            account="Assets:Bank:US:Mercury",
                            amount=Amount(number="-1500.00", currency="USD"),
                            price=None,
                            cost=None,
                        ),
                    ],
                    import_id="mercury.csv:-1",
                ),
            ],
        ),
        (
            "auto-detect",
            [
                GeneratedTransaction(
                    file="output.bean",
                    id="mercury.csv:-1",
                    sources=["mercury.csv"],
                    date="2024-04-15",
                    flag="*",
                    narration="Jane Doe",
                    postings=[
                        GeneratedPosting(
                            account="Assets:Bank:US:Mercury",
                            amount=Amount(number="-1500.00", currency="USD"),
                        ),
                        GeneratedPosting(
                            account="Expenses",
                            amount=Amount(number="1500.00", currency="USD"),
                        ),
                    ],
                ),
            ],
        ),
        (
            "input-without-config",
            [
                GeneratedTransaction(
                    file="output.bean",
                    id="mercury.csv:-1",
                    sources=["mercury.csv"],
                    date="2024-04-15",
                    flag="*",
                    narration="Jane Doe",
                    postings=[
                        GeneratedPosting(
                            account="Assets:Bank:US:Mercury",
                            amount=Amount(number="-1500.00", currency="USD"),
                        ),
                        GeneratedPosting(
                            account="Expenses",
                            amount=Amount(number="1500.00", currency="USD"),
                        ),
                    ],
                ),
            ],
        ),
        (
            "input-loop",
            [
                UnprocessedTransaction(
                    import_id="chase/2024.csv:-3",
                    txn=Transaction(
                        extractor="chase_credit_card",
                        file=str(pathlib.Path("chase") / "2024.csv"),
                        lineno=1,
                        reversed_lineno=-3,
                        date=datetime.date(2024, 4, 3),
                        post_date=datetime.date(2024, 4, 5),
                        desc="APPLE.COM/BILL",
                        amount=decimal.Decimal("-1.23"),
                        category="Shopping",
                        type="Sale",
                        note="",
                    ),
                    prepending_postings=[
                        GeneratedPosting(
                            account="Assets:Bank:US:Chase",
                            amount=Amount(number="-1.23", currency="USD"),
                        )
                    ],
                ),
                GeneratedTransaction(
                    file="output.bean",
                    id="chase/2024.csv:-2",
                    sources=[str(pathlib.Path("chase") / "2024.csv")],
                    date="2024-04-02",
                    flag="*",
                    narration="Amazon web services",
                    postings=[
                        GeneratedPosting(
                            account="Assets:Bank:US:Chase",
                            amount=Amount(number="-6.54", currency="USD"),
                        ),
                        GeneratedPosting(
                            account="Expenses:AWS",
                            amount=Amount(number="6.54", currency="USD"),
                        ),
                    ],
                ),
                UnprocessedTransaction(
                    import_id="chase/2024.csv:-1",
                    txn=Transaction(
                        extractor="chase_credit_card",
                        file=str(pathlib.Path("chase") / "2024.csv"),
                        lineno=3,
                        reversed_lineno=-1,
                        date=datetime.date(2024, 4, 1),
                        post_date=datetime.date(2024, 4, 2),
                        desc="GITHUB  INC.",
                        amount=decimal.Decimal("-4.00"),
                        category="Professional Services",
                        type="Sale",
                        note="",
                    ),
                    prepending_postings=[
                        GeneratedPosting(
                            account="Assets:Bank:US:Chase",
                            amount=Amount(number="-4.00", currency="USD"),
                        )
                    ],
                ),
                UnprocessedTransaction(
                    import_id="mercury/2024.csv:-2",
                    txn=Transaction(
                        extractor="mercury",
                        file=str(pathlib.Path("mercury") / "2024.csv"),
                        lineno=1,
                        reversed_lineno=-2,
                        date=datetime.date(2024, 4, 17),
                        timestamp=datetime.datetime(
                            2024, 4, 17, 21, 30, 40, tzinfo=pytz.UTC
                        ),
                        timezone="UTC",
                        desc="GUSTO",
                        bank_desc="GUSTO; FEE 111111; Launch Platform LLC",
                        amount=decimal.Decimal("-46.00"),
                        currency="",
                        category="",
                        status="Sent",
                        source_account="Mercury Checking xx12",
                        note="",
                        reference="",
                        gl_code="",
                        name_on_card="",
                        last_four_digits="",
                    ),
                    prepending_postings=[
                        GeneratedPosting(
                            account="Assets:Bank:US:Mercury",
                            amount=Amount(number="-46.00", currency="USD"),
                        )
                    ],
                ),
                GeneratedTransaction(
                    file="mercury-output.bean",
                    id="mercury/2024.csv:-1",
                    sources=[str(pathlib.Path("mercury") / "2024.csv")],
                    date="2024-04-16",
                    flag="*",
                    narration="Amazon Web Services",
                    postings=[
                        GeneratedPosting(
                            account="Assets:Bank:US:Mercury",
                            amount=Amount(number="-353.63", currency="USD"),
                        ),
                        GeneratedPosting(
                            account="Expenses:AWS",
                            amount=Amount(number="353.63", currency="USD"),
                        ),
                    ],
                ),
            ],
        ),
        (
            "input-loop-filter",
            [
                UnprocessedTransaction(
                    import_id="chase/2024.csv:-3",
                    txn=Transaction(
                        extractor="chase_credit_card",
                        file=str(pathlib.Path("chase") / "2024.csv"),
                        lineno=1,
                        reversed_lineno=-3,
                        date=datetime.date(2024, 4, 3),
                        post_date=datetime.date(2024, 4, 5),
                        desc="APPLE.COM/BILL",
                        amount=decimal.Decimal("-1.23"),
                        category="Shopping",
                        type="Sale",
                        note="",
                    ),
                    prepending_postings=[
                        GeneratedPosting(
                            account="Assets:Bank:US:Chase",
                            amount=Amount(number="-1.23", currency="USD"),
                        )
                    ],
                ),
                GeneratedTransaction(
                    file="output.bean",
                    id="chase/2024.csv:-2",
                    sources=[str(pathlib.Path("chase") / "2024.csv")],
                    date="2024-04-02",
                    flag="*",
                    narration="Amazon web services",
                    postings=[
                        GeneratedPosting(
                            account="Assets:Bank:US:Chase",
                            amount=Amount(number="-6.54", currency="USD"),
                        ),
                        GeneratedPosting(
                            account="Expenses:AWS",
                            amount=Amount(number="6.54", currency="USD"),
                        ),
                    ],
                ),
                UnprocessedTransaction(
                    import_id="chase/2024.csv:-1",
                    txn=Transaction(
                        extractor="chase_credit_card",
                        file=str(pathlib.Path("chase") / "2024.csv"),
                        lineno=3,
                        reversed_lineno=-1,
                        date=datetime.date(2024, 4, 1),
                        post_date=datetime.date(2024, 4, 2),
                        desc="GITHUB  INC.",
                        amount=decimal.Decimal("-4.00"),
                        category="Professional Services",
                        type="Sale",
                        note="",
                    ),
                    prepending_postings=[
                        GeneratedPosting(
                            account="Assets:Bank:US:Chase",
                            amount=Amount(number="-4.00", currency="USD"),
                        )
                    ],
                ),
                GeneratedTransaction(
                    file="mercury-output.bean",
                    id="mercury/2024.csv:-2",
                    sources=[str(pathlib.Path("mercury") / "2024.csv")],
                    date="2024-04-16",
                    flag="*",
                    narration="Amazon Web Services",
                    postings=[
                        GeneratedPosting(
                            account="Assets:Bank:US:Mercury",
                            amount=Amount(number="-353.63", currency="USD"),
                        ),
                        GeneratedPosting(
                            account="Expenses:AWS",
                            amount=Amount(number="353.63", currency="USD"),
                        ),
                    ],
                ),
            ],
        ),
        (
            "input-filter",
            [
                GeneratedTransaction(
                    file="output.bean",
                    id="mercury.csv:-2",
                    sources=["mercury.csv"],
                    date="2024-04-16",
                    flag="*",
                    narration="Amazon Web Services",
                    postings=[
                        GeneratedPosting(
                            account="Assets:NonBank:US:Mercury",
                            amount=Amount(number="-353.63", currency="USD"),
                        ),
                        GeneratedPosting(
                            account="Expenses:AWS",
                            amount=Amount(number="353.63", currency="USD"),
                        ),
                    ],
                ),
            ],
        ),
        (
            "extra-attrs",
            [
                UnprocessedTransaction(
                    import_id="chase/2024.csv:-3",
                    txn=Transaction(
                        extractor="chase_credit_card",
                        file=str(pathlib.Path("chase") / "2024.csv"),
                        lineno=1,
                        reversed_lineno=-3,
                        date=datetime.date(2024, 4, 3),
                        post_date=datetime.date(2024, 4, 5),
                        desc="APPLE.COM/BILL",
                        amount=decimal.Decimal("-1.23"),
                        category="Shopping",
                        type="Sale",
                        note="",
                    ),
                    prepending_postings=[
                        GeneratedPosting(
                            account="Assets:Bank:US:Chase",
                            amount=Amount(number="-1.23", currency="USD"),
                        )
                    ],
                ),
                GeneratedTransaction(
                    file="output.bean",
                    id="chase/2024.csv:-2",
                    sources=[str(pathlib.Path("chase") / "2024.csv")],
                    date="2024-04-02",
                    flag="*",
                    narration="Amazon web services",
                    metadata=[MetadataItem(name="match-type", value="credit_card")],
                    postings=[
                        GeneratedPosting(
                            account="Assets:Bank:US:Chase",
                            amount=Amount(number="-6.54", currency="USD"),
                        ),
                        GeneratedPosting(
                            account="Expenses:AWS",
                            amount=Amount(number="6.54", currency="USD"),
                        ),
                    ],
                ),
                UnprocessedTransaction(
                    import_id="chase/2024.csv:-1",
                    txn=Transaction(
                        extractor="chase_credit_card",
                        file=str(pathlib.Path("chase") / "2024.csv"),
                        lineno=3,
                        reversed_lineno=-1,
                        date=datetime.date(2024, 4, 1),
                        post_date=datetime.date(2024, 4, 2),
                        desc="GITHUB  INC.",
                        amount=decimal.Decimal("-4.00"),
                        category="Professional Services",
                        type="Sale",
                        note="",
                    ),
                    prepending_postings=[
                        GeneratedPosting(
                            account="Assets:Bank:US:Chase",
                            amount=Amount(number="-4.00", currency="USD"),
                        )
                    ],
                ),
                UnprocessedTransaction(
                    import_id="mercury/2024.csv:-2",
                    txn=Transaction(
                        extractor="mercury",
                        file=str(pathlib.Path("mercury") / "2024.csv"),
                        lineno=1,
                        reversed_lineno=-2,
                        date=datetime.date(2024, 4, 17),
                        timestamp=datetime.datetime(
                            2024, 4, 17, 21, 30, 40, tzinfo=pytz.UTC
                        ),
                        timezone="UTC",
                        desc="GUSTO",
                        bank_desc="GUSTO; FEE 111111; Launch Platform LLC",
                        amount=decimal.Decimal("-46.00"),
                        currency="",
                        category="",
                        status="Sent",
                        source_account="Mercury Checking xx12",
                        note="",
                        reference="",
                        gl_code="",
                        name_on_card="",
                        last_four_digits="",
                    ),
                    prepending_postings=[
                        GeneratedPosting(
                            account="Assets:Bank:US:Mercury",
                            amount=Amount(number="-46.00", currency="USD"),
                        )
                    ],
                ),
                UnprocessedTransaction(
                    import_id="mercury/2024.csv:-1",
                    txn=Transaction(
                        extractor="mercury",
                        file=str(pathlib.Path("mercury") / "2024.csv"),
                        lineno=2,
                        reversed_lineno=-1,
                        date=datetime.date(2024, 4, 16),
                        timestamp=datetime.datetime(
                            2024, 4, 16, 3, 25, 55, tzinfo=pytz.UTC
                        ),
                        timezone="UTC",
                        desc="Amazon Web Services",
                        bank_desc="Amazon web services",
                        amount=decimal.Decimal("-353.63"),
                        currency="USD",
                        category="Software",
                        status="Sent",
                        source_account="Mercury Credit",
                        note="",
                        reference="",
                        gl_code="",
                        name_on_card="Fang-Pen Lin",
                        last_four_digits="5678",
                    ),
                    prepending_postings=[
                        GeneratedPosting(
                            account="Assets:Bank:US:Mercury",
                            amount=Amount(number="-353.63", currency="USD"),
                        ),
                    ],
                ),
                GeneratedTransaction(
                    file="output.bean",
                    id="other/2024.csv:-1",
                    sources=[str(pathlib.Path("other") / "2024.csv")],
                    date="2024-04-02",
                    flag="*",
                    narration="BeanHub",
                    postings=[
                        GeneratedPosting(
                            account="Assets:Bank:US:Other",
                            amount=Amount(number="-6.54", currency="USD"),
                        ),
                        GeneratedPosting(
                            account="Expenses:AWS",
                            amount=Amount(number="6.54", currency="USD"),
                        ),
                    ],
                ),
            ],
        ),
        (
            "regex-name-group",
            [
                UnprocessedTransaction(
                    import_id="mercury.csv:-4",
                    txn=Transaction(
                        extractor="mercury",
                        file="mercury.csv",
                        lineno=1,
                        reversed_lineno=-4,
                        date=datetime.date(2024, 4, 17),
                        timestamp=datetime.datetime(
                            2024, 4, 17, 21, 30, 40, tzinfo=pytz.UTC
                        ),
                        timezone="UTC",
                        desc="GUSTO",
                        bank_desc="GUSTO; FEE 111111; Launch Platform LLC",
                        amount=decimal.Decimal("-46.00"),
                        currency="",
                        category="",
                        status="Sent",
                        source_account="Mercury Checking xx12",
                        note="",
                        reference="",
                        gl_code="",
                        name_on_card="",
                        last_four_digits="",
                    ),
                    prepending_postings=[
                        GeneratedPosting(
                            account="Assets:Bank:US:Mercury",
                            amount=Amount(number="-46.00", currency="USD"),
                        )
                    ],
                ),
                GeneratedTransaction(
                    file="output.bean",
                    id="mercury.csv:-3",
                    sources=["mercury.csv"],
                    date="2024-04-16",
                    flag="*",
                    narration="Web Services in file mercury",
                    postings=[
                        GeneratedPosting(
                            account="Assets:Bank:US:Mercury",
                            amount=Amount(number="-353.63", currency="USD"),
                        ),
                        GeneratedPosting(
                            account="Expenses:AWS",
                            amount=Amount(number="353.63", currency="USD"),
                        ),
                    ],
                ),
                UnprocessedTransaction(
                    import_id="mercury.csv:-2",
                    txn=Transaction(
                        extractor="mercury",
                        file="mercury.csv",
                        lineno=3,
                        reversed_lineno=-2,
                        date=datetime.date(2024, 4, 16),
                        timestamp=datetime.datetime(
                            2024, 4, 16, 3, 24, 57, tzinfo=pytz.UTC
                        ),
                        timezone="UTC",
                        desc="Adobe",
                        bank_desc="ADOBE  *ADOBE",
                        amount=decimal.Decimal("-54.99"),
                        currency="USD",
                        category="Software",
                        status="Sent",
                        source_account="Mercury Credit",
                        note="",
                        reference="",
                        gl_code="",
                        name_on_card="Fang-Pen Lin",
                        last_four_digits="5678",
                    ),
                    prepending_postings=[
                        GeneratedPosting(
                            account="Assets:Bank:US:Mercury",
                            amount=Amount(number="-54.99", currency="USD"),
                        ),
                    ],
                ),
                UnprocessedTransaction(
                    import_id="mercury.csv:-1",
                    txn=Transaction(
                        extractor="mercury",
                        file="mercury.csv",
                        lineno=4,
                        reversed_lineno=-1,
                        date=datetime.date(2024, 4, 15),
                        timestamp=datetime.datetime(
                            2024, 4, 15, 14, 35, 37, tzinfo=pytz.UTC
                        ),
                        timezone="UTC",
                        desc="Jane Doe",
                        bank_desc="Send Money transaction initiated on Mercury",
                        amount=decimal.Decimal("-1500.00"),
                        currency="",
                        category="",
                        status="Sent",
                        source_account="Mercury Checking xx1234",
                        note="",
                        reference="Profit distribution",
                        gl_code="",
                        name_on_card="",
                        last_four_digits="",
                    ),
                    prepending_postings=[
                        GeneratedPosting(
                            account="Assets:Bank:US:Mercury",
                            amount=Amount(number="-1500.00", currency="USD"),
                        ),
                    ],
                ),
            ],
        ),
    ],
)
def test_process_imports(
    fixtures_folder: pathlib.Path, folder: str, expected: list[GeneratedTransaction]
):
    folder_path = fixtures_folder / "processor" / folder
    with open(folder_path / "import.yaml", "rt") as fo:
        payload = yaml.safe_load(fo)
    doc = ImportDoc.model_validate(payload)
    assert list(process_imports(import_doc=doc, input_dir=folder_path)) == expected


def test_extend_import_match_rules_with_common_cond_shallow_copy(
    template_env: SandboxedEnvironment,
):
    original_rule = ImportRule(
        name="credit-card-vars",
        common_cond=SimpleTxnMatchRule(account_type={"equals": "credit_card"}),
        match=[
            TxnMatchVars(
                cond=SimpleTxnMatchRule(
                    institution={"equals": "chase"},
                    desc=r"^Coffee.*",
                ),
                vars={"expense": "Expenses:Coffee"},
            ),
        ],
        actions=[
            ActionAddTxn(
                file="output.bean",
                txn=TransactionTemplate(
                    narration="{{ desc }}",
                    postings=[
                        PostingTemplate(
                            account="{{ expense }}",
                            amount=AmountTemplate(
                                number="{{ amount }}", currency="USD"
                            ),
                        ),
                    ],
                ),
            )
        ],
    )
    extended = extend_import_match_rules(
        extra_attrs={"account_type": "credit_card", "institution": "chase"},
        import_rule=original_rule,
    )

    # Caller's original rule's match and common_cond models stay untouched,
    # while actions and vars are shallow-copied (shared references).
    assert original_rule.common_cond.account_type == {"equals": "credit_card"}
    assert original_rule.match[0].cond.institution == {"equals": "chase"}
    assert extended.common_cond.account_type == StrExactMatch(equals="credit_card")
    assert extended.match[0].cond.institution == StrExactMatch(equals="chase")
    assert extended.actions is original_rule.actions
    assert extended.match[0].vars is original_rule.match[0].vars

    txn = Transaction(
        extractor="chase_credit_card",
        file="chase.csv",
        lineno=1,
        date=datetime.date(2024, 4, 1),
        desc="Coffee Shop",
        amount=decimal.Decimal("-5.00"),
        currency="USD",
    )
    generated = list(
        process_transaction(
            template_env=template_env,
            import_rules=[original_rule],
            txn=txn,
            input_config=None,
            extra_attrs={"account_type": "credit_card", "institution": "chase"},
        )
    )
    assert len(generated) == 1
    assert generated[0].postings[0].account == "Expenses:Coffee"


def test_process_imports_extra_attrs_extends_once_per_file(
    tmp_path: pathlib.Path,
    mocker,
):
    csv_path = tmp_path / "chase" / "2024.csv"
    csv_path.parent.mkdir(parents=True)
    num_rows = 25
    with csv_path.open("wt", encoding="utf-8") as fo:
        fo.write("Transaction Date,Post Date,Description,Category,Type,Amount,Memo\n")
        for idx in range(num_rows):
            desc = "Coffee Shop" if idx % 5 == 0 else f"Vendor {idx}"
            fo.write(f"04/03/2024,04/05/2024,{desc},Shopping,Sale,-10.00,\n")

    rules = [
        ImportRule(
            name=f"vars-rule-{rule_idx}",
            common_cond=SimpleTxnMatchRule(account_type={"equals": "credit_card"}),
            match=[
                TxnMatchVars(
                    cond=SimpleTxnMatchRule(
                        institution={"equals": "chase"},
                        desc=rf"^NOMATCH_{rule_idx}_{cond_idx}",
                    ),
                    vars={"expense": f"Expenses:Cat{rule_idx}"},
                )
                for cond_idx in range(3)
            ],
            actions=[
                ActionAddTxn(
                    file="out.bean",
                    txn=TransactionTemplate(
                        narration="{{ desc }}",
                        postings=[PostingTemplate(account="{{ expense }}")],
                    ),
                )
            ],
        )
        for rule_idx in range(10)
    ]
    rules.append(
        ImportRule(
            name="coffee-rule",
            common_cond=SimpleTxnMatchRule(account_type={"equals": "credit_card"}),
            match=[
                TxnMatchVars(
                    cond=SimpleTxnMatchRule(
                        institution={"equals": "chase"},
                        desc=r"^Coffee.*",
                    ),
                    vars={"expense": "Expenses:Coffee"},
                )
            ],
            actions=[
                ActionAddTxn(
                    file="out.bean",
                    txn=TransactionTemplate(
                        narration="{{ desc }}",
                        postings=[PostingTemplate(account="{{ expense }}")],
                    ),
                )
            ],
        )
    )
    rules.append(
        ImportRule(
            name="fallback",
            match=SimpleTxnMatchRule(institution={"equals": "chase"}),
            actions=[
                ActionAddTxn(
                    file="out.bean",
                    txn=TransactionTemplate(
                        narration="{{ desc }}",
                        postings=[PostingTemplate(account="Expenses:Uncategorized")],
                    ),
                )
            ],
        )
    )
    doc = ImportDoc(
        inputs=[
            InputConfig(
                match="chase/*.csv",
                config=InputConfigDetails(
                    extractor="chase_credit_card",
                    default_file="out.bean",
                ),
                extra_attrs={
                    "institution": "chase",
                    "account_type": "credit_card",
                },
            )
        ],
        imports=rules,
    )

    _extend_txn_match_rule_cached.cache_clear()
    create_model_spy = mocker.spy(pydantic, "create_model")
    extend_rules_spy = mocker.spy(processor, "extend_import_match_rules")

    results = list(process_imports(import_doc=doc, input_dir=tmp_path))

    assert len(results) == num_rows
    coffee_count = sum(1 for r in results if r.postings[0].account == "Expenses:Coffee")
    fallback_count = sum(
        1 for r in results if r.postings[0].account == "Expenses:Uncategorized"
    )
    assert coffee_count == 5
    assert fallback_count == num_rows - 5
    # Model creation must be O(1) per unique extra_attrs schema, not O(txns * rules)
    assert create_model_spy.call_count == 1
    # Rules must be extended once per file, not once per transaction
    assert extend_rules_spy.call_count == len(rules)


def test_match_transaction_with_vars_short_circuits_common_condition(mocker):
    txn = Transaction(
        extractor="chase_credit_card",
        file="chase.csv",
        lineno=1,
        date=datetime.date(2024, 4, 1),
        desc="Grocery Store",
        amount=decimal.Decimal("-25.00"),
        currency="USD",
    )
    rules = [
        TxnMatchVars(
            cond=SimpleTxnMatchRule(desc=rf"^Rule {idx}$"),
            vars={"cat": f"Cat{idx}"},
        )
        for idx in range(10)
    ]
    common_cond = SimpleTxnMatchRule(extractor=StrExactMatch(equals="mercury"))

    spy = mocker.spy(processor, "match_transaction")

    matched, named_groups = match_transaction_with_vars(
        txn=txn,
        rules=rules,
        common_condition=common_cond,
    )
    assert matched is None
    assert named_groups == {}
    assert spy.call_count == 1


def test_match_transaction_deterministic_capture_group_and_short_circuit_order():
    txn = Transaction(
        extractor="mercury",
        file="mercury.csv",
        lineno=1,
        date=datetime.date(2024, 1, 1),
        payee="PAYEE_VAL",
        desc="DESC_VAL",
        amount=decimal.Decimal("-10.00"),
        currency="USD",
    )
    # In SimpleTxnMatchRule, desc is declared before payee, so payee must always win
    overlap_rule = SimpleTxnMatchRule(payee=r"(?P<val>.+)", desc=r"(?P<val>.+)")
    matched, named_groups = match_transaction(txn=txn, rule=overlap_rule)
    assert matched is True
    assert named_groups == {"val": "PAYEE_VAL"}

    # extractor is declared first and must short-circuit before date (non-str on Transaction)
    date_rule = SimpleTxnMatchRule(extractor="chase_credit_card", date="2024-.*")
    assert match_transaction(txn=txn, rule=date_rule) == (False, {})

    # extractor must also short-circuit before unextended model_extra fields
    extra_rule = SimpleTxnMatchRule(
        extractor="chase_credit_card", lineno={"equals": "1"}
    )
    assert match_transaction(txn=txn, rule=extra_rule) == (False, {})


def test_match_transaction_subclass_defaults_model_construct_and_attr_shadowing():
    txn = Transaction(
        extractor="mercury",
        file="mercury.csv",
        lineno=1,
        date=datetime.date(2024, 1, 1),
        desc="Test",
        amount=decimal.Decimal("-10.00"),
        currency="USD",
    )

    class SubRule(SimpleTxnMatchRule):
        extractor: str | None = "NO_MATCH"

    assert match_transaction(txn=txn, rule=SubRule()) == (False, {})

    constructed = SimpleTxnMatchRule.model_construct(
        _fields_set=set(), extractor="NO_MATCH"
    )
    assert match_transaction(txn=txn, rule=constructed) == (False, {})

    # Field name colliding with a BaseModel property must not be shadowed by getattr
    _extend_txn_match_rule_cached.cache_clear()
    with pytest.warns(UserWarning, match="shadows an attribute"):
        ExtendedRule = extend_txn_match_rule({"model_extra": str})
    shadow_rule = ExtendedRule.model_validate({"model_extra": {"equals": "expected"}})
    assert match_transaction(
        txn=txn, rule=shadow_rule, extra_attrs={"model_extra": "expected"}
    ) == (True, {})
    assert match_transaction(
        txn=txn, rule=shadow_rule, extra_attrs={"model_extra": "other"}
    ) == (False, {})


def test_extend_import_match_rules_explicit_none_fields():
    txn = Transaction(
        extractor="chase_credit_card",
        file="chase.csv",
        lineno=1,
        date=datetime.date(2024, 4, 1),
        desc="Coffee Shop",
        payee="Coffee Shop",
        amount=decimal.Decimal("-5.00"),
        currency="USD",
    )
    action = ActionAddTxn(
        file="out.bean",
        txn=TransactionTemplate(
            narration="{{ desc }}",
            postings=[PostingTemplate(account="Expenses:Coffee")],
        ),
    )

    # Explicit None on extra_attrs fields in common_cond and match (list[TxnMatchVars])
    vars_rule = ImportRule(
        name="nullable-extra-vars",
        common_cond=SimpleTxnMatchRule(account_type=None),
        match=[
            TxnMatchVars(
                cond=SimpleTxnMatchRule(institution=None, desc=r"^Coffee.*"),
                vars={"expense": "Expenses:Coffee"},
            )
        ],
        actions=[action],
    )
    extended_vars = extend_import_match_rules(
        extra_attrs={"account_type": "credit_card", "institution": "chase"},
        import_rule=vars_rule,
    )
    assert extended_vars.common_cond.account_type is None
    assert extended_vars.match[0].cond.institution is None
    matched, _ = match_transaction_with_vars(
        txn=txn,
        rules=extended_vars.match,
        common_condition=extended_vars.common_cond,
        extra_attrs={"account_type": "credit_card", "institution": "chase"},
    )
    assert matched is not None

    # Explicit None on single match rule and overriding a built-in nullable field (payee)
    single_rule = ImportRule(
        name="nullable-builtin-override",
        match=SimpleTxnMatchRule(payee=None, institution=None, desc=r"^Coffee.*"),
        actions=[action],
    )
    extended_single = extend_import_match_rules(
        extra_attrs={"payee": "Override", "institution": "chase"},
        import_rule=single_rule,
    )
    assert extended_single.match.payee is None
    assert extended_single.match.institution is None
    assert match_transaction(
        txn=txn,
        rule=extended_single.match,
        extra_attrs={"payee": "Override", "institution": "chase"},
    ) == (True, {})


def test_extend_txn_match_rule_validation_and_bounded_cache():
    with pytest.raises(
        ValueError,
        match=r"Extra field count has value type <class 'int'> is not currently supported for matching",
    ):
        extend_txn_match_rule({"count": int})

    # Unhashable value must raise ValueError (validated before lru_cache lookup), not TypeError
    with pytest.raises(
        ValueError,
        match=r"Extra field bad has value type \[\] is not currently supported for matching",
    ):
        extend_txn_match_rule({"bad": []})

    assert _extend_txn_match_rule_cached.cache_info().maxsize == 256


def test_process_imports_multi_file_reuses_model_and_skips_empty_extra_attrs(
    tmp_path: pathlib.Path,
    mocker,
):
    for subdir in ("chase", "none_extra", "empty_extra"):
        (tmp_path / subdir).mkdir(parents=True)

    header = "Transaction Date,Post Date,Description,Category,Type,Amount,Memo\n"
    row = "04/03/2024,04/05/2024,Coffee Shop,Shopping,Sale,-10.00,\n"
    for idx in range(3):
        (tmp_path / "chase" / f"2024-0{idx + 1}.csv").write_text(
            header + row * 2, encoding="utf-8"
        )
    (tmp_path / "none_extra" / "a.csv").write_text(header + row, encoding="utf-8")
    (tmp_path / "empty_extra" / "b.csv").write_text(header + row, encoding="utf-8")

    rule = ImportRule(
        name="catch-all",
        match=SimpleTxnMatchRule(desc=r"^Coffee.*"),
        actions=[
            ActionAddTxn(
                file="out.bean",
                txn=TransactionTemplate(
                    narration="{{ desc }}",
                    postings=[PostingTemplate(account="Expenses:Coffee")],
                ),
            )
        ],
    )

    # Direct short-circuit on None and {}
    assert extend_import_match_rules(extra_attrs=None, import_rule=rule) is rule
    assert extend_import_match_rules(extra_attrs={}, import_rule=rule) is rule

    # Multi-file with identical extra_attrs schema reuses the cached dynamic model
    multi_doc = ImportDoc(
        inputs=[
            InputConfig(
                match="chase/*.csv",
                config=InputConfigDetails(
                    extractor="chase_credit_card",
                    default_file="out.bean",
                ),
                extra_attrs={"institution": "chase", "account_type": "credit_card"},
            )
        ],
        imports=[rule],
    )
    _extend_txn_match_rule_cached.cache_clear()
    create_model_spy = mocker.spy(pydantic, "create_model")
    extend_rules_spy = mocker.spy(processor, "extend_import_match_rules")

    multi_results = list(process_imports(import_doc=multi_doc, input_dir=tmp_path))
    assert len(multi_results) == 6
    assert create_model_spy.call_count == 1
    assert extend_rules_spy.call_count == 3

    # Files with extra_attrs=None or extra_attrs={} skip extend_import_match_rules completely
    empty_doc = ImportDoc(
        inputs=[
            InputConfig(
                match="none_extra/*.csv",
                config=InputConfigDetails(
                    extractor="chase_credit_card",
                    default_file="out.bean",
                ),
                extra_attrs=None,
            ),
            InputConfig(
                match="empty_extra/*.csv",
                config=InputConfigDetails(
                    extractor="chase_credit_card",
                    default_file="out.bean",
                ),
                extra_attrs={},
            ),
        ],
        imports=[rule],
    )
    extend_rules_spy.reset_mock()
    empty_results = list(process_imports(import_doc=empty_doc, input_dir=tmp_path))
    assert len(empty_results) == 2
    assert extend_rules_spy.call_count == 0


def test_process_imports_caches_jinja_templates_and_get_template_env_guard(
    tmp_path: pathlib.Path,
    mocker,
):
    csv_dir = tmp_path / "chase"
    csv_dir.mkdir(parents=True)
    num_rows = 20
    header = "Transaction Date,Post Date,Description,Category,Type,Amount,Memo\n"
    rows = "".join(
        f"04/03/2024,04/05/2024,Coffee Shop {idx},Shopping,Sale,-{idx + 1}.00,\n"
        for idx in range(num_rows)
    )
    (csv_dir / "2024.csv").write_text(header + rows, encoding="utf-8")

    doc = ImportDoc(
        inputs=[
            InputConfig(
                match="chase/*.csv",
                config=InputConfigDetails(
                    extractor="chase_credit_card",
                    default_file="out.bean",
                ),
            )
        ],
        imports=[
            ImportRule(
                name="coffee-vars",
                match=[
                    TxnMatchVars(
                        cond=SimpleTxnMatchRule(desc=r"^Coffee Shop (?P<num>\d+)$"),
                        vars={
                            "expense_account": "Expenses:Coffee:{{ currency | default('USD', true) }}"
                        },
                    )
                ],
                actions=[
                    ActionAddTxn(
                        file="out.bean",
                        txn=TransactionTemplate(
                            narration="{{ desc }}",
                            postings=[
                                PostingTemplate(
                                    account="{{ expense_account }}",
                                    amount=AmountTemplate(
                                        number="{{ amount }}",
                                        currency="{{ currency | default('USD', true) }}",
                                    ),
                                )
                            ],
                        ),
                    )
                ],
            )
        ],
    )

    from_string_calls: list[str] = []
    real_make_env = processor.make_environment

    def make_spied_env():
        env = real_make_env()
        orig_from_string = env.from_string

        def tracked_from_string(source, *args, **kwargs):
            from_string_calls.append(source)
            return orig_from_string(source, *args, **kwargs)

        mocker.patch.object(env, "from_string", side_effect=tracked_from_string)
        return env

    mocker.patch.object(processor, "make_environment", side_effect=make_spied_env)

    results = list(process_imports(import_doc=doc, input_dir=tmp_path))
    assert len(results) == num_rows
    assert all(r.postings[0].account == "Expenses:Coffee:USD" for r in results)
    # Every template string (including matched.vars) is compiled only once across all 20 txns
    assert len(from_string_calls) == len(set(from_string_calls))
    assert "Expenses:Coffee:{{ currency | default('USD', true) }}" in from_string_calls

    # _get_template must recompile when called with a different template_env
    env1 = make_environment()
    env1.globals["label"] = "env1"
    env1.filters["tag"] = lambda s: f"one:{s}"

    env2 = make_environment()
    env2.globals["label"] = "env2"
    env2.filters["tag"] = lambda s: f"two:{s}"

    cache = {}
    tpl1 = _get_template(env1, "{{ label | tag }}", cache)
    assert tpl1.render() == "one:env1"
    assert tpl1.environment is env1

    tpl2 = _get_template(env2, "{{ label | tag }}", cache)
    assert tpl2.render() == "two:env2"
    assert tpl2.environment is env2
    assert tpl2 is not tpl1


def test_match_transaction_with_vars_empty_rules_skips_common_condition(mocker):
    txn = Transaction(
        extractor="chase_credit_card",
        file="chase.csv",
        lineno=1,
        date=datetime.date(2024, 4, 1),
        desc="Grocery Store",
        amount=decimal.Decimal("-25.00"),
        currency="USD",
    )
    common_cond = SimpleTxnMatchRule(extra_k={"equals": "mercury"})
    spy = mocker.spy(processor, "match_transaction")

    matched, named_groups = match_transaction_with_vars(
        txn=txn,
        rules=[],
        common_condition=common_cond,
    )
    assert matched is None
    assert named_groups == {}
    assert spy.call_count == 0
