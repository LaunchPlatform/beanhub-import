import ast
import copy
import dataclasses
import datetime
import decimal
import functools
import importlib
import inspect
import itertools
import logging
import operator
import os
import pathlib
import re
import typing
import uuid
import warnings

import jinja2
import pydantic
from beancount_black.formatter import parse_date
from beanhub_extract.data_types import Transaction
from beanhub_extract.extractors import ALL_EXTRACTORS
from beanhub_extract.extractors import detect_extractor
from beanhub_extract.utils import strip_txn_base_path
from jinja2.sandbox import SandboxedEnvironment

from . import constants
from .data_types import ActionType
from .data_types import Amount
from .data_types import DeletedTransaction
from .data_types import Filter
from .data_types import FilterFieldOperation
from .data_types import FilterOperator
from .data_types import FiltersAdapter
from .data_types import GeneratedPosting
from .data_types import GeneratedTransaction
from .data_types import ImportDoc
from .data_types import ImportRule
from .data_types import InputConfig
from .data_types import InputConfigDetails
from .data_types import MetadataItem
from .data_types import PostingTemplate
from .data_types import RawFilter
from .data_types import RawFilterFieldOperation
from .data_types import SimpleFileMatch
from .data_types import SimpleTxnMatchRule
from .data_types import StrContainsMatch
from .data_types import StrExactMatch
from .data_types import StrMatch
from .data_types import StrOneOfMatch
from .data_types import StrPrefixMatch
from .data_types import StrRegexMatch
from .data_types import StrSuffixMatch
from .data_types import TxnMatchVars
from .data_types import UnprocessedTransaction
from .templates import make_environment

FILTER_OPERATOR_MAP: dict[FilterOperator, typing.Callable] = {
    FilterOperator.equal: operator.eq,
    FilterOperator.not_equal: operator.ne,
    FilterOperator.greater: operator.gt,
    FilterOperator.greater_equal: operator.ge,
    FilterOperator.less: operator.lt,
    FilterOperator.less_equal: operator.le,
}


def parse_extractor_uri(uri: str) -> tuple[str, str]:
    """Parse extractor URI and return (type, identifier).

    :param uri: Extractor identifier (e.g., "mercury" or "module://pkg.Extractor")
    :return: Tuple of (type, identifier) where type is "builtin" or "module"
    """
    MODULE_PREFIX = "module://"
    if uri.startswith(MODULE_PREFIX):
        return ("module", uri[len(MODULE_PREFIX) :])
    return ("builtin", uri)


def validate_extractor_interface(extractor_cls: type, module_path: str) -> None:
    """Validate that class implements required extractor interface.

    :param extractor_cls: Class to validate
    :param module_path: Full module path for error messages
    :raises ValueError: If interface requirements not met
    """
    if not inspect.isclass(extractor_cls):
        raise ValueError(
            f"'{module_path}' is not a class (got {type(extractor_cls).__name__})"
        )

    if not hasattr(extractor_cls, "__init__"):
        raise ValueError(f"Extractor class '{module_path}' missing __init__ method")

    # Check if __call__ is defined in the class or its bases (not from object)
    if "__call__" not in dir(extractor_cls) or not callable(
        getattr(extractor_cls, "__call__", None)
    ):
        # More precise check: see if instances would be callable
        has_call = any(
            "__call__" in cls.__dict__ for cls in inspect.getmro(extractor_cls)
        )
        if not has_call:
            raise ValueError(
                f"Extractor class '{module_path}' must be callable (implement __call__)"
            )


def load_module_extractor(module_path: str) -> type:
    """Dynamically load extractor class from module path.

    :param module_path: Fully qualified path like "my_pkg.extractors.CustomExtractor"
    :return: Extractor class
    :raises ImportError: If module cannot be imported
    :raises AttributeError: If class not found in module
    :raises ValueError: If class doesn't implement extractor interface
    """
    parts = module_path.rsplit(".", 1)
    if len(parts) != 2:
        raise ValueError(
            f"Invalid module path '{module_path}'. "
            f"Expected format: 'module.submodule.ClassName'"
        )

    module_name, class_name = parts

    try:
        module = importlib.import_module(module_name)
    except ImportError as e:
        raise ImportError(
            f"Failed to import module '{module_name}' for extractor '{module_path}': {e}"
        ) from e

    if not hasattr(module, class_name):
        raise AttributeError(f"Module '{module_name}' has no attribute '{class_name}'")

    extractor_cls = getattr(module, class_name)
    validate_extractor_interface(extractor_cls, module_path)

    return extractor_cls


@dataclasses.dataclass(frozen=True)
class RenderedInputConfig:
    input_config: InputConfig
    # filter for transaction
    filter: Filter | None = None
    # values to pass down to be rendered in the import stage
    values: dict | None = None


@functools.lru_cache(maxsize=256)
def _extend_txn_match_rule_cached(
    field_names: tuple[str, ...],
) -> typing.Type[SimpleTxnMatchRule]:
    extra_fields = {
        key: typing.Annotated[StrMatch | None, pydantic.Field(None)]
        for key in field_names
    }
    return pydantic.create_model(
        "ExtendedSimpleTxnMatchRule",
        **extra_fields,
        __base__=SimpleTxnMatchRule,
    )


def extend_txn_match_rule(
    field_types: dict[str, typing.Type],
) -> typing.Type[SimpleTxnMatchRule]:
    """Extend SimpleTxnMatchRule model with extra_attrs fields

    :param field_types: mapping from key to value type
    :return: Extended SimpleTxnMatchRule
    """
    for key, field_type in field_types.items():
        if field_type is not str:
            # we only support StrMatch for all the fields right now.
            # in the future, we may want to support number or matching rules with other types
            raise ValueError(
                f"Extra field {key} has value type {field_type} is not currently supported for matching"
            )
    return _extend_txn_match_rule_cached(tuple(sorted(field_types)))


def walk_dir_files(
    target_dir: pathlib.Path,
) -> typing.Generator[pathlib.Path, None, None]:
    for root, dirs, files in os.walk(target_dir):
        for file in files:
            yield pathlib.Path(root) / file


def match_file(
    pattern: SimpleFileMatch, filepath: pathlib.Path | pathlib.PurePath
) -> bool:
    if isinstance(pattern, str):
        return filepath.match(pattern)
    if isinstance(pattern, StrRegexMatch):
        return re.match(pattern.regex, str(filepath)) is not None
    elif isinstance(pattern, StrExactMatch):
        return str(filepath) == pattern.equals
    else:
        raise ValueError(f"Unexpected file match type {type(pattern)}")


def match_str(pattern: StrMatch, value: str | None) -> typing.Tuple[bool, dict | None]:
    if value is None:
        return False, {}
    if isinstance(pattern, str):
        match = re.match(pattern, value)
        if match is None:
            return False, {}
        return True, match.groupdict()
    elif isinstance(pattern, StrExactMatch):
        return value == pattern.equals, {}
    elif isinstance(pattern, StrPrefixMatch):
        return value.startswith(pattern.prefix), {}
    elif isinstance(pattern, StrSuffixMatch):
        return value.endswith(pattern.suffix), {}
    elif isinstance(pattern, StrContainsMatch):
        return pattern.contains in value, {}
    elif isinstance(pattern, StrOneOfMatch):
        if not pattern.regex:
            if not pattern.ignore_case:
                return value in pattern.one_of, {}
            else:
                return value.lower() in frozenset(
                    item.lower() for item in pattern.one_of
                ), {}
        else:
            for item in pattern.one_of:
                match = re.match(
                    item, value, flags=re.IGNORECASE if pattern.ignore_case else 0
                )
                if match is not None:
                    return True, match.groupdict()
            return False, {}
    else:
        raise ValueError(f"Unexpected str match type {type(pattern)}")


def match_transaction(
    txn: Transaction,
    rule: SimpleTxnMatchRule,
    extra_attrs: dict | None = None,
) -> typing.Tuple[bool, dict]:
    def get_value(key: str):
        nonlocal txn
        if extra_attrs is not None and key in extra_attrs:
            return extra_attrs[key]
        return getattr(txn, key, None)

    match_vars = {}
    items = (
        itertools.chain(rule.__dict__.items(), rule.model_extra.items())
        if rule.model_extra
        else rule.__dict__.items()
    )
    for key, pattern in items:
        if pattern is None:
            continue
        matched, named_group = match_str(pattern, get_value(key))
        if not matched:
            return False, {}
        match_vars |= named_group
    return True, match_vars


def match_transaction_with_vars(
    txn: Transaction,
    rules: list[TxnMatchVars],
    common_condition: SimpleTxnMatchRule | None = None,
    extra_attrs: dict | None = None,
) -> typing.Tuple[TxnMatchVars | None, dict]:
    if not rules:
        return None, {}
    common_named_group = {}
    if common_condition is not None:
        common_match, common_named_group = match_transaction(
            txn, common_condition, extra_attrs=extra_attrs
        )
        if not common_match:
            return None, {}
    for rule in rules:
        cond_match, cond_named_group = match_transaction(
            txn, rule.cond, extra_attrs=extra_attrs
        )
        if cond_match:
            return rule, common_named_group | cond_named_group
    return None, {}


def _get_template(
    template_env: SandboxedEnvironment,
    source: str,
    template_cache: dict[str, jinja2.Template],
) -> jinja2.Template:
    template = template_cache.get(source)
    if template is None or template.environment is not template_env:
        template = template_env.from_string(source)
        template_cache[source] = template
    return template


def first_non_none(*values):
    return next((value for value in values if value is not None), None)


def process_transaction(
    template_env: SandboxedEnvironment,
    import_rules: list[ImportRule],
    txn: Transaction,
    input_config: InputConfigDetails | None,
    omit_token: str | None = None,
    default_import_id: str | None = None,
    input_vars: dict | None = None,
    extra_attrs: dict | None = None,
) -> typing.Generator[
    GeneratedTransaction | DeletedTransaction, None, UnprocessedTransaction | None
]:
    return (
        yield from _process_transaction(
            template_env=template_env,
            import_rules=import_rules,
            txn=txn,
            input_config=input_config,
            omit_token=omit_token,
            default_import_id=default_import_id,
            input_vars=input_vars,
            extra_attrs=extra_attrs,
        )
    )


def _process_transaction(
    template_env: SandboxedEnvironment,
    import_rules: list[ImportRule],
    txn: Transaction,
    input_config: InputConfigDetails | None,
    omit_token: str | None = None,
    default_import_id: str | None = None,
    input_vars: dict | None = None,
    extra_attrs: dict | None = None,
    rules_extended: bool = False,
    template_cache: dict[str, jinja2.Template] | None = None,
) -> typing.Generator[
    GeneratedTransaction | DeletedTransaction, None, UnprocessedTransaction | None
]:
    logger = logging.getLogger(__name__)
    if template_cache is None:
        template_cache = {}
    txn_ctx = dataclasses.asdict(txn)
    if omit_token is None:
        omit_token = uuid.uuid4().hex
    txn_ctx["omit"] = omit_token
    default_txn = None
    prepend_postings = None
    appending_postings = None
    append_postings = None
    default_file = None
    if input_config is not None:
        default_txn = input_config.default_txn
        prepend_postings = input_config.prepend_postings
        appending_postings = input_config.appending_postings
        append_postings = input_config.append_postings
        default_file = input_config.default_file
    processed = False
    matched_vars: dict | None = None
    rendered_extra_attrs: dict | None = None

    def render_str(value: str | None) -> str | None:
        nonlocal matched_vars
        if value is None:
            return None
        template_ctx = txn_ctx
        if rendered_extra_attrs is not None:
            template_ctx |= rendered_extra_attrs
        if input_vars is not None:
            template_ctx |= input_vars
        if matched_vars is not None:
            template_ctx |= matched_vars
        result_value = _get_template(template_env, value, template_cache).render(
            **template_ctx
        )
        if omit_token is not None and result_value == omit_token:
            return None
        return result_value

    def process_links_or_tags(links_or_tags: list[str] | None) -> list[str] | None:
        if links_or_tags is None:
            return
        result = list(filter(lambda x: x, [render_str(item) for item in links_or_tags]))
        if not result:
            return
        return result

    if extra_attrs is not None:
        rendered_extra_attrs = render_extra_attrs(
            render_str=render_str, extra_attrs=extra_attrs
        )

    for import_rule in import_rules:
        if not rules_extended:
            import_rule = extend_import_match_rules(
                extra_attrs=extra_attrs, import_rule=import_rule
            )
        matched_vars = None
        if isinstance(import_rule.match, list):
            matched, name_group = match_transaction_with_vars(
                txn,
                import_rule.match,
                common_condition=import_rule.common_cond,
                extra_attrs=rendered_extra_attrs,
            )
            if matched is None:
                continue
            matched_vars = {
                key: _get_template(template_env, value, template_cache).render(
                    **(txn_ctx | name_group)
                )
                if isinstance(value, str)
                else value
                for key, value in (matched.vars or {}).items()
            } | name_group
        else:
            matched, name_group = match_transaction(
                txn, import_rule.match, extra_attrs=rendered_extra_attrs
            )
            if not matched:
                continue
            matched_vars = name_group
        for action in import_rule.actions:
            if action.type == ActionType.ignore:
                logger.debug("Ignored transaction %s:%s", txn.file, txn.lineno)
                return None

            txn_id = first_non_none(
                getattr(action.txn, "id") if action.txn is not None else None,
                getattr(default_txn, "id") if default_txn is not None else None,
                default_import_id,
                constants.DEFAULT_TXN_TEMPLATE["id"],
            )
            if action.type == ActionType.del_txn:
                yield DeletedTransaction(id=render_str(txn_id))
                processed = True
                continue
            if action.type != ActionType.add_txn:
                # we only support add txn for now
                raise ValueError(f"Unsupported action type {action.type}")

            template_values = {
                key: first_non_none(
                    getattr(action.txn, key),
                    getattr(default_txn, key) if default_txn is not None else None,
                    constants.DEFAULT_TXN_TEMPLATE.get(key),
                )
                for key in ("date", "flag", "narration", "payee")
            }
            template_values["id"] = txn_id

            posting_templates: list[PostingTemplate] = []
            if prepend_postings is not None:
                posting_templates.extend(prepend_postings)
            if action.txn.postings is not None:
                posting_templates.extend(action.txn.postings)
            elif default_txn is not None and default_txn.postings is not None:
                posting_templates.extend(default_txn.postings)
            if appending_postings is not None:
                warnings.warn(
                    'The "appending_postings" field is deprecated, please use "append_postings" instead',
                    DeprecationWarning,
                )
                posting_templates.extend(appending_postings)
            elif append_postings is not None:
                posting_templates.extend(append_postings)

            generated_tags = process_links_or_tags(action.txn.tags)
            generated_links = process_links_or_tags(action.txn.links)

            generated_metadata = []
            if action.txn.metadata is not None:
                for item in action.txn.metadata:
                    name = render_str(item.name)
                    value = render_str(item.value)
                    if not name or not value:
                        continue
                    generated_metadata.append(MetadataItem(name=name, value=value))
            if not generated_metadata:
                generated_metadata = None

            generated_postings = generate_postings(posting_templates, render_str)
            output_file = first_non_none(action.file, default_file)
            if output_file is None:
                logger.error(
                    "Output file not defined when generating transaction with rule %s",
                    import_rule,
                )
                raise ValueError(
                    f"Output file not defined when generating transaction with rule {import_rule}"
                )

            processed = True
            yield GeneratedTransaction(
                # We don't add line number here because sources it is going to be added as `import-src` metadata field.
                # Otherwise, the provided CSV's lineno may change every time we run import if the date order is desc and
                # there are new transactions added since then.
                sources=[txn.file],
                file=render_str(output_file),
                tags=generated_tags,
                links=generated_links,
                metadata=generated_metadata,
                postings=generated_postings,
                **{key: render_str(value) for key, value in template_values.items()},
            )
            # TODO: make it possible to generate multiple transaction by changing rule config if there's
            #       a valid use case
        break
    logger.debug(
        "No match found for transaction %s at %s:%s", txn, txn.file, txn.lineno
    )
    if not processed:
        txn_id = first_non_none(
            getattr(default_txn, "id") if default_txn is not None else None,
            default_import_id,
            constants.DEFAULT_TXN_TEMPLATE["id"],
        )
        prepending_postings = None
        if prepend_postings is not None:
            prepending_postings = generate_postings(prepend_postings, render_str)
        appending_postings = None
        if append_postings is not None:
            appending_postings = generate_postings(append_postings, render_str)
        return UnprocessedTransaction(
            txn=txn,
            import_id=render_str(txn_id),
            output_file=render_str(default_file),
            prepending_postings=prepending_postings,
            appending_postings=appending_postings,
        )


def generate_postings(
    posting_templates: list[PostingTemplate], render_str: typing.Callable
) -> list[GeneratedPosting]:
    generated_postings = []
    for posting_template in posting_templates:
        amount = None
        if posting_template.amount is not None:
            amount = Amount(
                number=render_str(posting_template.amount.number),
                currency=render_str(posting_template.amount.currency),
            )
        price = None
        if posting_template.price is not None:
            price = Amount(
                number=render_str(posting_template.price.number),
                currency=render_str(posting_template.price.currency),
            )
        cost = None
        if posting_template.cost is not None:
            cost = render_str(posting_template.cost)
        generated_postings.append(
            GeneratedPosting(
                account=render_str(posting_template.account),
                amount=amount,
                price=price,
                cost=cost,
            )
        )
    return generated_postings


def render_input_config_match(
    render_str: typing.Callable, match: SimpleFileMatch
) -> SimpleFileMatch:
    if isinstance(match, str):
        return render_str(match)
    elif isinstance(match, StrExactMatch):
        return StrExactMatch(equals=render_str(match.equals))
    elif isinstance(match, StrRegexMatch):
        return StrRegexMatch(regex=render_str(match.regex))
    else:
        raise ValueError(f"Unexpected match type {type(match)}")


def render_extra_attrs(render_str: typing.Callable, extra_attrs: dict) -> dict:
    result = {}
    for key, value in extra_attrs.items():
        if isinstance(value, str):
            value = render_str(value)
        elif isinstance(value, dict):
            value = render_extra_attrs(render_str=render_str, extra_attrs=value)
        result[key] = value
    return result


def expand_input_loops(
    template_env: SandboxedEnvironment,
    inputs: list[InputConfig],
    omit_token: str,
) -> typing.Generator[RenderedInputConfig, None, None]:
    for input_config in inputs:
        evaluated_filter = None

        if input_config.loop is not None:
            if not input_config.loop:
                raise ValueError("Loop content cannot be empty")
            loop = input_config.loop
        else:
            loop = [None]

        for values in loop:
            render_str = lambda value: template_env.from_string(value).render(
                **(dict(omit=omit_token) | (values if values is not None else {}))
            )
            if input_config.filter is not None:
                evaluated_filter = eval_filter(
                    render_str=render_str,
                    omit_token=omit_token,
                    raw_filter=input_config.filter,
                )
            rendered_match = render_input_config_match(
                render_str=render_str,
                match=input_config.match,
            )
            config = input_config.config
            if config is not None and config.extractor is not None:
                config = copy.deepcopy(config)
                config.extractor = render_str(config.extractor)
                if config.extractor == omit_token or not config.extractor:
                    config.extractor = None
            yield RenderedInputConfig(
                input_config=InputConfig(
                    match=rendered_match,
                    config=config,
                    extra_attrs=input_config.extra_attrs,
                ),
                filter=evaluated_filter,
                values=values,
            )


def render_raw_filter_operation(
    render_str: typing.Callable, omit_token: str, operation: RawFilterFieldOperation
) -> FilterFieldOperation:
    obj = operation.model_dump()
    return FilterFieldOperation(
        **dict(
            filter(
                lambda item: item[1] != omit_token,
                ((key, render_str(value)) for key, value in obj.items()),
            )
        )
    )


def eval_filter(
    render_str: typing.Callable, omit_token: str, raw_filter: RawFilter
) -> list[Filter] | None:
    if isinstance(raw_filter, str):
        filter_value = render_str(raw_filter)
        if filter_value == omit_token:
            return None
        return FiltersAdapter.validate_python(ast.literal_eval(filter_value))
    elif isinstance(raw_filter, list):
        return list(
            map(
                functools.partial(render_raw_filter_operation, render_str, omit_token),
                raw_filter,
            )
        )
    else:
        raise ValueError(f"Unexpected filter type {type(raw_filter)}")


def filter_transaction(operation: FilterFieldOperation, txn: Transaction) -> bool:
    lhs = getattr(txn, operation.field)
    if isinstance(lhs, datetime.datetime):
        rhs = datetime.datetime.fromisoformat(operation.value)
    elif isinstance(lhs, datetime.date):
        rhs = parse_date(operation.value)
    elif isinstance(lhs, decimal.Decimal):
        rhs = decimal.Decimal(operation.value)
    elif isinstance(lhs, str):
        rhs = operation.value
    elif isinstance(lhs, int):
        rhs = int(operation.value)
    else:
        raise ValueError(
            f"Unexpected field value type {type(lhs)} for field {operation.field}"
        )
    func = FILTER_OPERATOR_MAP[operation.op]
    return func(lhs, rhs)


ImportProcessResult = typing.Union[
    GeneratedTransaction, DeletedTransaction, UnprocessedTransaction
]


@dataclasses.dataclass(frozen=True)
class ImportFile:
    filepath: pathlib.Path
    input_dir: pathlib.Path
    rendered_input_config: RenderedInputConfig
    import_rules: tuple[ImportRule, ...]
    omit_token: str
    context: dict | None


def _resolve_extractor_cls(
    filepath: pathlib.Path,
    input_dir: pathlib.Path,
    input_config: InputConfig,
) -> tuple[type | None, str | None]:
    logger = logging.getLogger(__name__)
    rel_filepath = filepath.relative_to(input_dir)
    extractor_name = (
        input_config.config.extractor if input_config.config is not None else None
    )
    if extractor_name is None:
        with filepath.open("rb") as fo:
            extractor_cls = detect_extractor(fo)
        if extractor_cls is None:
            raise ValueError(
                f"Extractor not specified for {rel_filepath} and the extractor type cannot be automatically detected"
            )
        return extractor_cls, extractor_name

    uri_type, identifier = parse_extractor_uri(extractor_name)
    if uri_type == "module":
        try:
            extractor_cls = load_module_extractor(identifier)
        except (ImportError, AttributeError, ValueError) as e:
            logger.error(
                "Failed to load module extractor '%s' for file %s: %s",
                extractor_name,
                rel_filepath,
                e,
            )
            raise ValueError(
                f"Failed to load module extractor '{extractor_name}' for {rel_filepath}: {e}"
            ) from e
        return extractor_cls, extractor_name

    extractor_cls = ALL_EXTRACTORS.get(identifier)
    if extractor_cls is None:
        return None, extractor_name
    return extractor_cls, extractor_name


def _collect_process_transaction_results(
    txn_generator: typing.Generator[
        GeneratedTransaction | DeletedTransaction, None, UnprocessedTransaction | None
    ],
) -> list[ImportProcessResult]:
    results: list[ImportProcessResult] = []
    while True:
        try:
            results.append(next(txn_generator))
        except StopIteration as exc:
            unprocessed_txn = exc.value
            if unprocessed_txn is not None:
                results.append(unprocessed_txn)
            break
    return results


def process_import_file(import_file: ImportFile) -> list[ImportProcessResult]:
    logger = logging.getLogger(__name__)
    template_env = make_environment()
    if import_file.context is not None:
        template_env.globals.update(import_file.context)
    template_cache: dict[str, jinja2.Template] = {}

    input_config = import_file.rendered_input_config.input_config
    rel_filepath = import_file.filepath.relative_to(import_file.input_dir)
    extractor_cls, extractor_name = _resolve_extractor_cls(
        filepath=import_file.filepath,
        input_dir=import_file.input_dir,
        input_config=input_config,
    )
    logger.debug("Processing file %s with extractor %s", rel_filepath, extractor_name)
    results: list[ImportProcessResult] = []
    extended_import_rules: list[ImportRule] | None = None
    with import_file.filepath.open("rt") as fo:
        extractor = extractor_cls(fo)
        for transaction in extractor():
            txn = strip_txn_base_path(import_file.input_dir, transaction)
            if import_file.rendered_input_config.filter is not None:
                keep = True
                for input_filter in import_file.rendered_input_config.filter:
                    if not filter_transaction(operation=input_filter, txn=txn):
                        keep = False
                        logger.debug(
                            "Txn %s does not meet filter %s, skip",
                            txn,
                            input_filter,
                        )
                        break
                if not keep:
                    continue
            if extended_import_rules is None:
                if input_config.extra_attrs:
                    extended_import_rules = [
                        extend_import_match_rules(
                            extra_attrs=input_config.extra_attrs,
                            import_rule=import_rule,
                        )
                        for import_rule in import_file.import_rules
                    ]
                else:
                    extended_import_rules = list(import_file.import_rules)
            txn_generator = _process_transaction(
                template_env=template_env,
                input_config=input_config.config,
                import_rules=extended_import_rules,
                omit_token=import_file.omit_token,
                default_import_id=getattr(extractor, "DEFAULT_IMPORT_ID", None),
                txn=txn,
                input_vars=import_file.rendered_input_config.values,
                extra_attrs=input_config.extra_attrs,
                rules_extended=True,
                template_cache=template_cache,
            )
            results.extend(_collect_process_transaction_results(txn_generator))
    return results


def _iter_import_files(
    filepaths: list[pathlib.Path],
    input_dir: pathlib.Path,
    expanded_input_configs: list[RenderedInputConfig],
    import_rules: list[ImportRule],
    omit_token: str,
    context: dict | None,
) -> typing.Generator[ImportFile, None, None]:
    logger = logging.getLogger(__name__)
    for filepath in filepaths:
        for rendered_input_config in expanded_input_configs:
            input_config = rendered_input_config.input_config
            if not match_file(input_config.match, filepath):
                continue
            extractor_cls, extractor_name = _resolve_extractor_cls(
                filepath=filepath,
                input_dir=input_dir,
                input_config=input_config,
            )
            if extractor_cls is None:
                rel_filepath = filepath.relative_to(input_dir)
                logger.warning(
                    "Extractor %s not found for file %s, skip",
                    extractor_name,
                    rel_filepath,
                )
                continue
            yield ImportFile(
                filepath=filepath,
                input_dir=input_dir,
                rendered_input_config=rendered_input_config,
                import_rules=tuple(import_rules),
                omit_token=omit_token,
                context=context,
            )
            break


def collect_import_files(
    import_doc: ImportDoc,
    input_dir: pathlib.Path,
) -> list[ImportFile]:
    """Collect input files to process from an import directory.

    :param import_doc: Import configuration document
    :param input_dir: Directory containing input files to process
    """
    template_env = make_environment()
    omit_token = uuid.uuid4().hex
    if import_doc.context is not None:
        template_env.globals.update(import_doc.context)
    expanded_input_configs = list(
        expand_input_loops(
            template_env=template_env, inputs=import_doc.inputs, omit_token=omit_token
        ),
    )
    # sort filepaths for deterministic behavior across platforms
    filepaths = sorted(walk_dir_files(input_dir))
    return list(
        _iter_import_files(
            filepaths=filepaths,
            input_dir=input_dir,
            expanded_input_configs=expanded_input_configs,
            import_rules=import_doc.imports,
            omit_token=omit_token,
            context=import_doc.context,
        )
    )


def extend_import_match_rules(
    extra_attrs: dict | None, import_rule: ImportRule
) -> ImportRule:
    """Return a shallow copy of ``import_rule`` with ``match`` and ``common_cond``
    re-validated against ``SimpleTxnMatchRule`` extended with ``extra_attrs``.

    ``actions`` and ``TxnMatchVars.vars`` references are shared with ``import_rule``.
    When ``extra_attrs`` is ``None`` or empty, returns ``import_rule`` unchanged.
    """
    if not extra_attrs:
        return import_rule
    ExtendedSimpleTxnMatchRule = extend_txn_match_rule(
        {key: type(value) for key, value in extra_attrs.items()}
    )
    updates: dict[str, typing.Any] = {}
    if import_rule.common_cond is not None:
        updates["common_cond"] = ExtendedSimpleTxnMatchRule.model_validate(
            import_rule.common_cond.model_dump(exclude_unset=True)
        )
    if isinstance(import_rule.match, list):
        updates["match"] = [
            match_rule.model_copy(
                update={
                    "cond": ExtendedSimpleTxnMatchRule.model_validate(
                        match_rule.cond.model_dump(exclude_unset=True)
                    )
                }
            )
            for match_rule in import_rule.match
        ]
    else:
        updates["match"] = ExtendedSimpleTxnMatchRule.model_validate(
            import_rule.match.model_dump(exclude_unset=True)
        )
    return import_rule.model_copy(update=updates)


def process_imports(
    import_doc: ImportDoc,
    input_dir: pathlib.Path,
) -> typing.Generator[
    GeneratedTransaction | DeletedTransaction | Transaction, None, None
]:
    """Process import rules against extracted transactions from input files.

    :param import_doc: Import configuration document
    :param input_dir: Directory containing input files to process
    """
    import_files = collect_import_files(import_doc=import_doc, input_dir=input_dir)
    for import_file in import_files:
        yield from process_import_file(import_file)
