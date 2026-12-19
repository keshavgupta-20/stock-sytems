"""V5 finds the statement of profit and loss in the wordings real reports use."""
from stocksectors import validate

PAGE = "statement of profit and loss revenue from operations 100 {pbt} 10 tax 3"


def test_profit_before_tax_spellings():
    for pbt in ("profit before tax", "profit/(loss) before tax", "profit(loss) before tax",
                "profit / loss before exceptional items", "(loss)/profit before tax"):
        assert validate.has_pnl([PAGE.format(pbt=pbt) + " earnings per share 2.1"], []), pbt


def test_statement_running_onto_the_next_page():
    page = PAGE.format(pbt="profit(loss) before tax")
    assert validate.has_pnl(["cover", page, "earnings/(loss) per share basic 2.19"], [])
    assert not validate.has_pnl([page, "notes to accounts"], [])
