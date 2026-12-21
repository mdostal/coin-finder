import requests
from . import REQUEST_TIMEOUT_SECONDS, WalletService

class ZcashService(WalletService):
    def check_balance(self, address):
        try:
            # ZecBlock API; limit=1 keeps the embedded transaction list short.
            url = f"https://api.zecblock.com/v1/addresses/{address}?limit=1"
            response = requests.get(url, timeout=REQUEST_TIMEOUT_SECONDS)
            if response.status_code != 200:
                return None
            data = response.json()
            # balanceZat is a decimal string in zatoshis (1 ZEC = 1e8 zatoshis)
            return int(data.get("data", {}).get("balanceZat", "0")) / 1e8
        except Exception as e:
            print(f"Error checking Zcash balance: {e}")
            return None