from unittest.mock import MagicMock, patch

from services.zcash import ZcashService

ADDRESS = "t1Hsc1LR8yKnbbe3twRp88p6vFfC5t7DLbs"


@patch("services.zcash.requests.get")
def test_check_balance_reads_zatoshis_from_the_zecblock_api(mock_get):
    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.json.return_value = {
        "data": {"address": ADDRESS, "balance": "22062322", "balanceZat": "22062322"},
        "meta": {},
    }
    mock_get.return_value = mock_response

    balance = ZcashService().check_balance(ADDRESS)

    called_url = mock_get.call_args[0][0]
    assert called_url.startswith(f"https://api.zecblock.com/v1/addresses/{ADDRESS}")
    assert mock_get.call_args[1]["timeout"]
    assert balance == 0.22062322


@patch("services.zcash.requests.get")
def test_check_balance_returns_none_on_non_200(mock_get):
    mock_response = MagicMock()
    mock_response.status_code = 404
    mock_get.return_value = mock_response

    assert ZcashService().check_balance(ADDRESS) is None
