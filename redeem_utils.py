import os
import time
import requests
import json
from web3 import Web3
from dotenv import load_dotenv

# --- KONSTANTS FOR POLYMARKET (POLYGON) ---
CTF_EXCHANGE_ADDRESS = "0x4D97DCd97eC945f40cF65F87097ACe5EA0476045"
COLLATERAL_TOKEN = "0x2791Bca1f2de4661ED88A30C99A7a9449Aa84174" # USDC

# Минимальный ABI для Gnosis Safe
GNOSIS_SAFE_ABI = [
    {
        "inputs": [
            {"internalType": "address", "name": "to", "type": "address"},
            {"internalType": "uint256", "name": "value", "type": "uint256"},
            {"internalType": "bytes", "name": "data", "type": "bytes"},
            {"internalType": "enum Enum.Operation", "name": "operation", "type": "uint8"},
            {"internalType": "uint256", "name": "safeTxGas", "type": "uint256"},
            {"internalType": "uint256", "name": "baseGas", "type": "uint256"},
            {"internalType": "uint256", "name": "gasPrice", "type": "uint256"},
            {"internalType": "address", "name": "gasToken", "type": "address"},
            {"internalType": "address", "name": "refundReceiver", "type": "address"},
            {"internalType": "bytes", "name": "signatures", "type": "bytes"}
        ],
        "name": "execTransaction",
        "outputs": [{"internalType": "bool", "name": "success", "type": "bool"}],
        "stateMutability": "payable",
        "type": "function"
    },
    {"inputs": [], "name": "nonce", "outputs": [{"internalType": "uint256", "name": "", "type": "uint256"}], "stateMutability": "view", "type": "function"}
]

# Минимальный ABI для CTF
CTF_ABI = [
    {
        "constant": False,
        "inputs": [
            {"name": "collateralToken", "type": "address"},
            {"name": "parentCollectionId", "type": "bytes32"},
            {"name": "conditionId", "type": "bytes32"},
            {"name": "indexSets", "type": "uint256[]"}
        ],
        "name": "redeemPositions",
        "outputs": [],
        "payable": False,
        "stateMutability": "nonpayable",
        "type": "function"
    }
]

class PolymarketRedeemer:
    def __init__(self, private_key, proxy_address, rpc_url="https://polygon-rpc.com"):
        self.w3 = Web3(Web3.HTTPProvider(rpc_url))
        self.account = self.w3.eth.account.from_key(private_key)
        self.proxy_address = Web3.to_checksum_address(proxy_address)
        self.ctf_address = Web3.to_checksum_address(CTF_EXCHANGE_ADDRESS)
        
        self.proxy_contract = self.w3.eth.contract(address=self.proxy_address, abi=GNOSIS_SAFE_ABI)
        self.ctf_contract = self.w3.eth.contract(address=self.ctf_address, abi=CTF_ABI)

    def get_redeemable_positions(self):
        url = "https://data-api.polymarket.com/positions"
        params = {"user": self.proxy_address, "size": 50}
        try:
            resp = requests.get(url, params=params, timeout=10)
            resp.raise_for_status()
            data = resp.json()
            
            redeemable = []
            for pos in data:
                if pos.get('redeemable') is True and float(pos.get('size', 0)) > 0.1:
                    redeemable.append(pos)
            return redeemable
        except Exception as e:
            print(f"[REDEEM API ERROR] {e}")
            return []

    def build_redeem_tx(self, condition_id, index_sets):
        parent_collection_id = b'\x00' * 32
        idx_sets_int = [int(x) for x in index_sets]

        contract_function = self.ctf_contract.functions.redeemPositions(
            Web3.to_checksum_address(COLLATERAL_TOKEN),
            parent_collection_id,
            condition_id,
            idx_sets_int
        )
        return contract_function._encode_transaction_data()

    def execute_proxy_tx(self, target_to, data, manual_nonce=None):
        try:
            r = int(self.account.address, 16)
            s = 0
            v = 1
            signatures = f"0x{r:064x}{s:064x}{v:02x}"
            
            if manual_nonce is not None:
                current_nonce = manual_nonce
            else:
                current_nonce = self.w3.eth.get_transaction_count(self.account.address)

            tx = self.proxy_contract.functions.execTransaction(
                target_to, 0, data, 0, 300000, 0, 0,
                "0x0000000000000000000000000000000000000000",
                "0x0000000000000000000000000000000000000000",
                bytes.fromhex(signatures[2:])
            ).build_transaction({
                'from': self.account.address,
                'gas': 400000, 
                'gasPrice': int(self.w3.eth.gas_price * 1.5),
                'nonce': current_nonce,
                'chainId': 137
            })
            
            signed_tx = self.w3.eth.account.sign_transaction(tx, self.account.key)
            tx_hash = self.w3.eth.send_raw_transaction(signed_tx.raw_transaction)
            return tx_hash.hex()
            
        except Exception as e:
            print(f"[PROXY TX ERROR] {e}")
            return None

    # --- ВОТ ЭТОТ МЕТОД ВЫ ЗАБЫЛИ ---
    def redeem_all(self):
        positions = self.get_redeemable_positions()
        if not positions:
            # print("[REDEEM] No positions to claim.")
            return

        print(f"[REDEEM] API reports {len(positions)} positions. Processing...")
        
        # Получаем nonce один раз перед циклом
        current_nonce = self.w3.eth.get_transaction_count(self.account.address)
        
        for pos in positions:
            title = pos.get('title', 'Unknown Market')
            size = float(pos.get('size', 0))
            
            # Логика indexSets
            index_sets = pos.get('indexSets')
            if not index_sets:
                if 'outcomeIndex' in pos:
                    calculated_set = 1 << int(pos['outcomeIndex'])
                    index_sets = [calculated_set]
                else:
                    print(f" -> Skipping {title}: No indexSets")
                    continue

            print(f" -> Claiming: {title} (Size: {size})")
            
            condition_id = pos['conditionId']
            redeem_data = self.build_redeem_tx(condition_id, index_sets)
            
            # Передаем manual_nonce
            tx_hash = self.execute_proxy_tx(self.ctf_address, redeem_data, manual_nonce=current_nonce)
            
            if tx_hash:
                print(f"    TX Sent: {tx_hash} (Nonce: {current_nonce})")
                current_nonce += 1 # Инкремент
                time.sleep(0.5) 
            else:
                print("    TX Failed")
                # Обновляем nonce из сети на всякий случай
                current_nonce = self.w3.eth.get_transaction_count(self.account.address)

if __name__ == "__main__":
    load_dotenv("binkeys.env")
    pk = os.getenv("POLYGON_PRIVATE_KEY")
    proxy = os.getenv("POLYGON_PROXY_ADDRESS")
    if pk and proxy:
        r = PolymarketRedeemer(pk, proxy)
        r.redeem_all()
