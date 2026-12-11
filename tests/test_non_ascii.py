import datetime

from beanhub_import.data_types import GeneratedPosting
from beanhub_import.data_types import GeneratedTransaction
from beanhub_import.data_types import MetadataItem
from beanhub_import.data_types import TransactionStatement
from beanhub_import.post_processor import gen_txn_statement
from beanhub_import.post_processor import txn_to_text

PAYEE = 'Café "🍖"'
NARRATION = "Lunch 🥗 & coffee ☕"


def test_txn_to_text_keeps_non_ascii_characters():
    text = txn_to_text(
        GeneratedTransaction(
            file="main.bean",
            id="MOCK_ID",
            sources=["import-data/café.csv"],
            date="2025-01-20",
            flag="*",
            payee=PAYEE,
            narration=NARRATION,
            metadata=[MetadataItem(name="note", value="🏠")],
            postings=[GeneratedPosting(account="Assets:Cash")],
        )
    )
    assert '"Café \\"🍖\\""' in text
    assert '"Lunch 🥗 & coffee ☕"' in text
    assert 'note: "🏠"' in text
    assert 'import-src: "import-data/café.csv"' in text
    assert "\\u" not in text


def test_gen_txn_statement_keeps_non_ascii_characters():
    tree = gen_txn_statement(
        TransactionStatement(
            date=datetime.date(2025, 1, 20),
            flag="*",
            payee=PAYEE,
            narration=NARRATION,
            hashtags=[],
            links=[],
        )
    )
    strings = [
        token.value
        for token in tree.scan_values(
            lambda v: getattr(v, "type", None) == "ESCAPED_STRING"
        )
    ]
    assert strings == ['"Café \\"🍖\\""', '"Lunch 🥗 & coffee ☕"']


def test_txn_to_text_round_trips_through_parser():
    from beancount_parser.parser import make_parser

    from beanhub_import.post_processor import extract_txn_statement
    from beanhub_import.post_processor import to_parser_entry

    text = txn_to_text(
        GeneratedTransaction(
            file="main.bean",
            id="MOCK_ID",
            date="2025-01-20",
            flag="*",
            payee=PAYEE,
            narration=NARRATION,
            postings=[GeneratedPosting(account="Assets:Cash")],
        )
    )
    entry = to_parser_entry(make_parser(), text)
    statement = extract_txn_statement(entry.statement)
    assert (statement.payee, statement.narration) == (PAYEE, NARRATION)
