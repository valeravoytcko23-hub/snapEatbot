"""Regression tests for security-sensitive output helpers."""

from safe_logging import csv_safe_cell


def test_csv_safe_cell_quotes_and_escapes_quotes():
    assert csv_safe_cell('Sam "The Chef"') == '"Sam ""The Chef"""'


def test_csv_safe_cell_neutralizes_spreadsheet_formulas():
    for value in ("=1+1", "+SUM(A1:A2)", "-1+2", "@SUM(A1:A2)", "  =1+1", "\t=1+1", "\r=1+1"):
        assert csv_safe_cell(value)[1] == "'"


def test_csv_safe_cell_preserves_plain_text():
    assert csv_safe_cell("healthy meal") == '"healthy meal"'
    assert csv_safe_cell(None) == '""'
