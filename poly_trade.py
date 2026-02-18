import time
import pickle
import pandas as pd
import numpy as np
import warnings
import os
import glob
import requests
import csv
import sys
import json
import math
import traceback
from collections import deque
from datetime import datetime, timedelta
from concurrent.futures import ThreadPoolExecutor
from binance.client import Client
from dotenv import load_dotenv
from eth_account import Account
from web3 import Web3  
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

# --- IMPORTS FOR TRADING ---
from py_clob_client.client import ClobClient
from py_clob_client.clob_types import OrderArgs, OrderType
from py_clob_client.order_builder.constants import BUY, SELL

try:
    from redeem_utils import PolymarketRedeemer
    REDEEM_AVAILABLE = True
except ImportError:
    REDEEM_AVAILABLE = False
    print("[WARN] redeem_utils.py not found. Auto-redeem disabled.")

# ==============================================================================
# 0. SYSTEM SETUP & CONFIG
# ==============================================================================
try:
    if sys.stdout: sys.stdout.reconfigure(encoding='utf-8')
except AttributeError: pass

warnings.filterwarnings("ignore")
load_dotenv("binkeys.env", override=True)

API_KEY = os.getenv("BINANCE_API_KEY")
API_SECRET = os.getenv("BINANCE_SECRET_KEY")
POLY_PRIVATE_KEY = os.getenv("POLYGON_PRIVATE_KEY")
POLY_PROXY_ADDRESS = os.getenv("POLYGON_PROXY_ADDRESS") 

SYMBOL = "BTCUSDT"
ETH_SYMBOL = "ETHUSDT" 
TIMEFRAME = Client.KLINE_INTERVAL_15MINUTE
MODEL_PATH_PATTERN = "production_model_FULL.pkl"

FAST_TEST_MODE = False
PAPER_TRADE_FILE = "paper_trades_log.csv"

# --- MONEY MANAGEMENT ---
KELLY_FRACTION = 0.75
BANKROLL = 200 
MIN_SHARES_SIZE = 5 
REQUIRED_EDGE = 0.02

# --- LIMIT ORDER SETTINGS ---
LIMIT_ORDER_TIMEOUT = 60  
REAL_TRADING_ENABLED = False

# --- OPTIMIZED NETWORK SESSION ---
def create_optimized_session():
    s = requests.Session()
    adapter = HTTPAdapter(
        pool_connections=10, 
        pool_maxsize=20,
        max_retries=Retry(total=3, backoff_factor=0.1, status_forcelist=[500, 502, 503, 504])
    )
    s.mount('https://', adapter)
    s.mount('http://', adapter)
    return s

http_session = create_optimized_session()

def log(msg):
    """Выводит сообщение с таймстампом"""
    timestamp = datetime.now().strftime("%H:%M:%S")
    print(f"[{timestamp}] {msg}", flush=True)

# ==============================================================================
# 1. CIRCUIT BREAKER
# ==============================================================================
class CircuitBreaker:
    def __init__(self, window=50, off_thresh=0.51, on_thresh=0.53):
        self.window = window
        self.off_thresh = off_thresh
        self.on_thresh = on_thresh
        self.outcomes = deque(maxlen=window)
        self.is_active = True
        self.current_acc = 0.55

    def update(self, is_win: bool):
        val = 1 if is_win else 0
        self.outcomes.append(val)
        
        if len(self.outcomes) >= 10:
            self.current_acc = sum(self.outcomes) / len(self.outcomes)
            if self.is_active:
                if self.current_acc < self.off_thresh:
                    log(f"⛔ [CB] CRITICAL STOP: Accuracy {self.current_acc:.2%} < {self.off_thresh:.0%}. SWITCHING TO PAPER.")
                    self.is_active = False
            else:
                if self.current_acc > self.on_thresh:
                    log(f"✅ [CB] RECOVERY: Accuracy {self.current_acc:.2%} > {self.on_thresh:.0%}. RESUMING.")
                    self.is_active = True
        
    def can_trade(self):
        return self.is_active

    def get_status(self):
        status = "🟢 ACTIVE" if self.is_active else "🔴 PAUSED"
        return f"{status} (Acc: {self.current_acc:.1%})"

# ==============================================================================
# 2. FEATURE ENGINEERING (БЕЗ ИЗМЕНЕНИЙ - СКРЫВАЮ ДЛЯ КРАТКОСТИ)
# ==============================================================================
def create_stationary_target(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()
    if "log_returns" not in df.columns:
         df["log_returns"] = np.log(df["Close"] / df["Close"].shift(1))
    return df

def create_stationary_price_features(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()
    df["returns_momentum"] = df["log_returns"] - df["log_returns"].shift(1)
    df["returns_squared"] = df["log_returns"] ** 2
    df["returns_abs"] = df["log_returns"].abs()
    df["high_low_returns"] = np.log(df["High"] / df["Low"])
    return df

def create_stationary_ma(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()
    df["returns_sma10"] = df["log_returns"].rolling(window=10).mean()
    df["returns_sma50"] = df["log_returns"].rolling(window=50).mean()
    df["returns_ema10"] = df["log_returns"].ewm(span=10, adjust=False).mean()
    df["returns_ema50"] = df["log_returns"].ewm(span=50, adjust=False).mean()
    df["returns_vol10"] = df["log_returns"].rolling(window=10).std()
    df["returns_vol50"] = df["log_returns"].rolling(window=50).std()
    df["returns_kurt_50"] = df["log_returns"].rolling(window=50).kurt()
    return df

def create_stationary_lag_features(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()
    for lag in [1, 2, 3, 4]:
        df[f"returns_lag{lag}"] = df["log_returns"].shift(lag)
    
    df["returns_sma10_lag1"] = df["returns_sma10"].shift(1)
    df["returns_sma50_lag1"] = df["returns_sma50"].shift(1)
    df["returns_ema10_lag1"] = df["returns_ema10"].shift(1)
    df["returns_ema50_lag1"] = df["returns_ema50"].shift(1)
    df["returns_vol10_lag1"] = df["returns_vol10"].shift(1)
    df["returns_vol50_lag1"] = df["returns_vol50"].shift(1)
    
    for l in [1, 2, 3]:
        df[f"vol10_lag{l}"] = df["returns_vol10"].shift(l)

    df["returns_vs_sma10"] = df["log_returns"] - df["returns_sma10"]
    df["returns_vs_sma50"] = df["log_returns"] - df["returns_sma50"]
    df["returns_vs_ema10"] = df["log_returns"] - df["returns_ema10"]
    df["returns_vs_ema50"] = df["log_returns"] - df["returns_ema50"]
    return df

def create_stationary_oscillators(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()
    delta = df["log_returns"].diff()
    gain = (delta.where(delta > 0, 0)).rolling(window=14).mean()
    loss = (-delta.where(delta < 0, 0)).rolling(window=14).mean()
    rs = gain / (loss + 1e-9)
    df["RSI_returns_14"] = 100 - (100 / (1 + rs))
    
    df["returns_momentum_12"] = df["log_returns"] - df["log_returns"].shift(12)
    ema12 = df["log_returns"].ewm(span=12, adjust=False).mean()
    ema26 = df["log_returns"].ewm(span=26, adjust=False).mean()
    df["MACD_returns"] = ema12 - ema26
    df["MACD_returns_Signal"] = df["MACD_returns"].ewm(span=9, adjust=False).mean()
    
    sma10 = df["log_returns"].rolling(10).mean()
    std10 = df["log_returns"].rolling(10).std()
    df["returns_zscore"] = (df["log_returns"] - sma10) / (std10 + 1e-9)
    
    if 'Quote asset volume' in df.columns:
        vwap_proxy = df['Quote asset volume'] / (df['Volume'] + 1e-9)
        df['price_vs_vwap'] = np.log(df['Close'] / (vwap_proxy + 1e-9))
    
    return df

def create_stationary_volume_features(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()
    df["volume_ma_20"] = df["Volume"].rolling(window=20).mean()
    df["volume_ratio"] = df["Volume"] / (df["volume_ma_20"] + 1e-9)
    df["volume_returns_corr"] = df["Volume"].rolling(5).corr(df["log_returns"].abs())
    
    if "Number of trades" in df.columns:
        trades_ma_20 = df["Number of trades"].rolling(window=20).mean()
        df["trades_ratio"] = df["Number of trades"] / (trades_ma_20 + 1e-9)
    
    if "Taker buy base" in df.columns:
        taker_buy = df["Taker buy base"]
        volume = df["Volume"]
        df["imbalance_ratio"] = (2 * taker_buy - volume) / (volume + 1e-9)
    
    return df

def create_ultimate_features(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()
    
    if 'fundingRate' in df.columns:
        df['funding_ma_8'] = df['fundingRate'].rolling(8).mean()
        df['funding_high'] = (df['fundingRate'] > 0.0001).astype(int)
        df['funding_low'] = (df['fundingRate'] < -0.0001).astype(int)
        df['funding_diff'] = df['fundingRate'].diff()
    else:
        df['funding_ma_8'] = 0; df['funding_high'] = 0; df['funding_low'] = 0; df['funding_diff'] = 0

    if 'eth_close' in df.columns:
        df['eth_returns'] = np.log(df['eth_close'] / df['eth_close'].shift(1))
        if 'log_returns' not in df.columns:
             df["log_returns"] = np.log(df["Close"] / df["Close"].shift(1))
             
        df['btc_returns'] = df['log_returns']
        df['eth_btc_spread'] = df['eth_returns'] - df['btc_returns']
        df['eth_btc_corr'] = df['btc_returns'].rolling(12).corr(df['eth_returns'])
        df['eth_lead_pump'] = np.where((df['eth_returns'] > 0.002) & (df['btc_returns'] < 0.001), 1, 0)
    
    return df

def calculate_all_features_inference(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()

    numeric_cols = [
        'Open', 'High', 'Low', 'Close', 'Volume', 
        'Quote asset volume', 'Number of trades', 
        'Taker buy base', 'Taker buy quote',
        'eth_close', 'eth_vol', 'fundingRate'
    ]
    for col in numeric_cols:
        if col in df.columns: df[col] = df[col].astype(float)
    
    df["log_returns"] = np.log(df["Close"] / df["Close"].shift(1))
    
    df = create_stationary_price_features(df)
    df = create_stationary_ma(df)
    df = create_stationary_lag_features(df)
    df = create_stationary_oscillators(df)
    df = create_stationary_volume_features(df)
    df = create_ultimate_features(df)
    
    return df

# ==============================================================================
# 3. MODEL CLASSES
# ==============================================================================
class SimpleEnsemble:
    def __init__(self, cat_model, lgb_model, weight_cat=0.5, weight_lgb=0.5):
        self.cat_model = cat_model 
        self.lgb_model = lgb_model 
        self.weight_cat = weight_cat
        self.weight_lgb = weight_lgb

    def predict_proba(self, X):
        X_lgb = X.copy()
        X_lgb.columns = ["".join (c if c.isalnum() else "_" for c in str(x)) for x in X_lgb.columns]
        p1 = self.cat_model.predict_proba(X)[:, 1]
        p2 = self.lgb_model.predict_proba(X_lgb)[:, 1]
        return self.weight_cat * p1 + self.weight_lgb * p2

class CustomUnpickler(pickle.Unpickler):
    def find_class(self, module, name):
        if name == 'SimpleEnsemble': return SimpleEnsemble 
        return super().find_class(module, name)

# ==============================================================================
# 4. POLYMARKET CLIENT (UPDATED WITH ORDER BOOK)
# ==============================================================================
class PolymarketClient:
    def __init__(self, private_key=None, proxy_address=None):
        self.gamma_url = "https://gamma-api.polymarket.com"
        self.clob_url = "https://clob.polymarket.com"
        self.clob_client = None
        
        if proxy_address:
            try: self.proxy_address = Web3.to_checksum_address(proxy_address.strip().strip("'").strip('"'))
            except Exception: self.proxy_address = None
        else: self.proxy_address = None

        if private_key:
            try:
                sig_type = 2 if self.proxy_address else 0
                self.clob_client = ClobClient(
                    host=self.clob_url, key=private_key, chain_id=137,
                    funder=self.proxy_address, signature_type=sig_type
                )
                creds = self.clob_client.create_or_derive_api_creds()
                self.clob_client.set_api_creds(creds)
                log(f"[POLY AUTH] Initialized. Proxy: {self.proxy_address}")
            except Exception as e:
                log(f"[POLY AUTH ERROR] Failed: {e}")

    def _generate_current_slug(self):
        now = time.time()
        interval = 900
        current_window_start = math.floor(now / interval) * interval
        seconds_passed = now - current_window_start
        if seconds_passed < 780: target_start = current_window_start
        else: target_start = current_window_start + interval
        slug = f"btc-updown-15m-{int(target_start)}"
        return slug, int(target_start)

    def get_closest_btc_market(self):
        slug, _ = self._generate_current_slug()
        try:
            url = f"{self.gamma_url}/events"
            params = {"slug": slug}
            response = http_session.get(url, params=params, timeout=3)
            response.raise_for_status()
            events = response.json()
            if not events: return None
            event = events[0]
            markets = event.get('markets', [])
            if not markets: return None
            market = markets[0] 
            if market.get('closed'): return None
            
            clob_ids = market.get('clobTokenIds', [])
            if isinstance(clob_ids, str): clob_ids = json.loads(clob_ids)
            if len(clob_ids) != 2: return None
            
            outcomes = market.get('outcomes', [])
            if isinstance(outcomes, str): outcomes = json.loads(outcomes)
            
            token_up = clob_ids[0]
            token_down = clob_ids[1]
            if outcomes and str(outcomes[0]).lower() in ["down", "no", "lower"]:
                token_up = clob_ids[1]
                token_down = clob_ids[0]
            return {"id": market['id'], "title": event['title'], "token_up": token_up, "token_down": token_down}
        except Exception: return None

    def get_market_outcome(self, market_id):
        try:
            url = f"{self.gamma_url}/markets/{market_id}"
            r = http_session.get(url, timeout=5)
            r.raise_for_status()
            data = r.json()
            prices = json.loads(data.get('outcomePrices', '["0.5", "0.5"]'))
            prices = [float(p) for p in prices]
            if prices[0] > 0.95: return "UP"
            if prices[1] > 0.95: return "DOWN"
            return None
        except Exception: return None

    def get_orderbook(self, token_id):
        """Получает стакан для токена [page:1]"""
        try:
            url = f"{self.clob_url}/book"
            params = {"token_id": token_id}
            r = http_session.get(url, params=params, timeout=2)
            r.raise_for_status()
            data = r.json()
            
            # --- ИСПРАВЛЕНИЕ ЗДЕСЬ ---
            
            # Биды сортируем по УБЫВАНИЮ (Best Bid = Максимальная цена = первый в списке)
            bids = sorted(
                [(float(b['price']), float(b['size'])) for b in data.get('bids', [])], 
                key=lambda x: x[0], 
                reverse=True 
            )
            
            # Аски сортируем по ВОЗРАСТАНИЮ (Best Ask = Минимальная цена = первый в списке)
            asks = sorted(
                [(float(a['price']), float(a['size'])) for a in data.get('asks', [])], 
                key=lambda x: x[0]
            )
            
            return {'bids': bids, 'asks': asks}
        except Exception as e:
            return {'bids': [], 'asks': []}

    def place_limit_order(self, token_id, limit_price, size_shares, side=BUY):
        """Размещает GTC лимитку [web:8]"""
        if not self.clob_client: return None
        try:
            price_rounded = float(f"{limit_price:.2f}") 
            order_args = OrderArgs(
                price=price_rounded, size=size_shares, side=side, token_id=token_id
            )
            signed_order = self.clob_client.create_order(order_args)
            resp = self.clob_client.post_order(signed_order, OrderType.GTC)
            return resp
        except Exception as e:
            log(f"[LIMIT ORDER FAILED] {e}")
            return None
        
    def check_order_status(self, order_id):
        """Проверяет, сколько налилось в ордер [web:10]"""
        if not self.clob_client: return 0.0
        try:
            order = self.clob_client.get_order(order_id)
            # size_matched - это количество купленных акций
            return float(order.get('size_matched', 0.0))
        except Exception:
            return 0.0
        
    def cancel_order(self, order_id):
        """Отменяет ордер [web:9]"""
        if not self.clob_client: return False
        try:
            resp = self.clob_client.cancel(order_id)
            return resp.get('canceled', []) != []
        except Exception:
            return False

# ==============================================================================
# 5. INFERENCE MODEL WRAPPER
# ==============================================================================
class BTCInferenceModel:
    def __init__(self, model_path_pattern):
        files = glob.glob(model_path_pattern)
        if not files: raise FileNotFoundError(f"No model: {model_path_pattern}")
        latest = max(files, key=os.path.getctime)
        log(f"[INFO] Loading model: {latest}")
        
        with open(latest, 'rb') as f:
            try: data = CustomUnpickler(f).load()
            except AttributeError: f.seek(0); data = pickle.load(f)
        
        if isinstance(data, dict) and 'bundles' in data:
            latest_b = data['bundles'][-1]
            self.ens = latest_b['ensemble']
            self.cols = latest_b['feature_cols']
        else:
            self.bundle = data.get('bundle', data)
            self.ens = self.bundle['ensemble'] if isinstance(self.bundle, dict) else self.bundle
            self.cols = self.bundle.get('feature_cols') if isinstance(self.bundle, dict) else getattr(self.ens, 'feature_cols', None)
            
        self.cat = self.ens.cat_model 
        self.lgb = self.ens.lgb_model

    def predict_single_candle(self, df_history):
        df = df_history.copy()
        df = calculate_all_features_inference(df)
        df = df.fillna(method="ffill").fillna(0)
        X = df.iloc[[-1]]

        if self.cols:
            missing = set(self.cols) - set(X.columns)
            if missing:
                for c in missing: X[c] = 0
            X_final = X[self.cols]
            prob = self.ens.predict_proba(X_final)[0]
        else:
            prob = self.ens.predict_proba(X)[0]

        return {'raw_proba_up': prob, 'direction': "UP" if prob > 0.5 else "DOWN"}

# ==============================================================================
# 6. HELPERS
# ==============================================================================
def measure_time(func, *args):
    start = time.time()
    res = func(*args)
    duration = time.time() - start
    return res, duration

def log_orderbook_snapshot(direction, token_id, bids, asks):
    """Выводит топ-5 бидов и асков для отладки"""
    log(f"--- 🔎 DEBUG BOOK [{direction}] Token: {token_id} ---")
    
    # Берем топ-5, если есть
    top_bids = bids[:5] if bids else []
    top_asks = asks[:5] if asks else []
    
    bid_str = " | ".join([f"{p:.2f} ({s:.0f})" for p, s in top_bids])
    ask_str = " | ".join([f"{p:.2f} ({s:.0f})" for p, s in top_asks])
    
    print(f"   🟢 BIDS: {bid_str if bid_str else 'EMPTY'}")
    print(f"   🔴 ASKS: {ask_str if ask_str else 'EMPTY'}")
    print(f"--------------------------------------------------")

def get_calibrated_win_rate(confidence_prob):
    if confidence_prob < 0.5: confidence_prob = 1.0 - confidence_prob
    distance = confidence_prob - 0.50
    conf_pct = math.floor(distance * 100)
    
    if conf_pct >= 13: return 0.6250

    calibration_map = {
        0: 0.5022, 1: 0.5018, 2: 0.5095, 3: 0.5120, 4: 0.5227, 
        5: 0.5466, 6: 0.5468, 7: 0.5468, 8: 0.5553, 9: 0.5553, 
        10: 0.5703, 11: 0.6060, 12: 0.6060
    } 
    return calibration_map.get(conf_pct, 0.50)

def get_seconds_to_wait():
    now = datetime.now()
    if FAST_TEST_MODE:
        target = now.replace(second=56, microsecond=0)
        if target <= now: target += timedelta(minutes=1)
    else:
        targets = [14, 29, 44, 59]
        nxt = next((t for t in targets if now.minute < t or (now.minute == t and now.second < 55)), None)
        
        if nxt is not None:
            wait_minutes = nxt - now.minute
        else:
            wait_minutes = (14 + 60 - now.minute)
            
        target = (now + timedelta(minutes=wait_minutes)).replace(second=54, microsecond=0)
        if target <= now: target += timedelta(minutes=15)
            
    return max(0, (target - now).total_seconds())

def calculate_kelly_bet_usd(real_win_rate, market_price, bankroll):
    if market_price <= 0.01 or market_price >= 0.99: return 0.0
    b = (1.0 / market_price) - 1.0
    p = real_win_rate
    q = 1.0 - p
    f = (b * p - q) / b
    if f <= 0: return 0.0
    return round(bankroll * f * KELLY_FRACTION, 2)

def get_current_funding_binance():
    try:
        url = "https://fapi.binance.com/fapi/v1/premiumIndex"
        params = {"symbol": SYMBOL}
        r = http_session.get(url, params=params, timeout=5)
        if r.status_code == 200:
            data = r.json()
            return float(data['lastFundingRate'])
        else:
            return 0.0
    except Exception as e:
        return 0.0

def fetch_binance_klines_fast(symbol, interval, limit=100):
    """Быстрый запрос к Binance без оверхеда библиотеки"""
    base_url = "https://api.binance.com/api/v3/klines"
    params = {"symbol": symbol, "interval": interval, "limit": limit}
    try:
        resp = http_session.get(base_url, params=params, timeout=2)
        resp.raise_for_status()
        return resp.json()
    except Exception as e:
        return []

# ==============================================================================
# 7. MAIN LOOP (UPDATED WITH LIMIT ORDER LOGIC)
# ==============================================================================
def run_bot():
    print("="*50, flush=True)
    print(f"[START] BOT STARTED. REAL_TRADING_ENABLED = {REAL_TRADING_ENABLED}", flush=True)
    print("="*50, flush=True)
    
    try:
        poly = PolymarketClient(private_key=POLY_PRIVATE_KEY, proxy_address=POLY_PROXY_ADDRESS)
        model = BTCInferenceModel(MODEL_PATH_PATTERN)
        cb = CircuitBreaker(window=50, off_thresh=0.51, on_thresh=0.53) 
        redeemer = PolymarketRedeemer(POLY_PRIVATE_KEY, POLY_PROXY_ADDRESS) if REDEEM_AVAILABLE else None
        log(f"[INIT] System Ready. {cb.get_status()}")
    except Exception as e:
        log(f"Init Error: {e}"); traceback.print_exc(); return

    pending_trades = [] 
    completed_markets = set()
    current_bankroll = BANKROLL
    cached_market = None
    last_market_search = 0

    if not os.path.exists(PAPER_TRADE_FILE):
        with open(PAPER_TRADE_FILE, 'w', newline='', encoding='utf-8') as f:
            csv.writer(f).writerow(["Timestamp", "Title", "Direction", "Raw_Prob", "Calib_Prob", "Limit_Price", "Bet", "Result", "PnL", "Bankroll", "CB_Status"])

    executor = ThreadPoolExecutor(max_workers=8)
    log("[SYSTEM] ThreadPool Initialized.")

    while True:
        sec = get_seconds_to_wait()
        
        # --- ФАЗА ОТДЫХА / SETTLEMENT ---
        if sec > 20:
            if pending_trades:
                still_pending = []
                for trade in pending_trades:
                    # Инициализируем флаг исполнения, если его нет
                    if 'is_filled' not in trade:
                        trade['is_filled'] = False

                    elapsed = 0
                    if 'order_time' in trade:
                        elapsed = time.time() - trade['order_time']
                    
                    # 1. ПРОВЕРКА ИСПОЛНЕНИЯ (Если еще не помечен как filled)
                    if not trade['is_filled'] and elapsed > 5:
                        # Проверяем статус через API (если это Real Trading)
                        if REAL_TRADING_ENABLED:
                            # ВАЖНО: Убедитесь, что метод check_order_status добавлен в класс Client!
                            # Если нет, используйте poly.clob_client.get_order(id)['size_matched'] напрямую
                            try:
                                o_data = poly.clob_client.get_order(trade['order_id'])
                                filled_qty = float(o_data.get('size_matched', 0.0))
                                if filled_qty > 0:
                                    trade['is_filled'] = True
                                    log(f"✅ Order {trade['order_id'][:8]} MATCHED ({filled_qty:.0f} shares). Tracking PnL...")
                            except Exception:
                                pass # Ошибка сети, попробуем в след. цикле
                        else:
                            # В Paper Trading считаем, что исполнилось, если прошло 5 сек
                            trade['is_filled'] = True

                    # 2. ОТМЕНА ПО ТАЙМАУТУ (Только если НЕ исполнен)
                    if not trade['is_filled'] and elapsed > LIMIT_ORDER_TIMEOUT:
                        log(f"⏰ [TIMEOUT] Order {trade['order_id'][:8]}... expired & empty. Canceling...")
                        
                        if REAL_TRADING_ENABLED:
                            poly.cancel_order(trade['order_id'])
                        
                        # Возврат денег
                        current_bankroll += trade['bet']
                        log(f"↩️ Refunded {trade['bet']:.2f}$. Bankroll: {current_bankroll:.2f}")
                        continue # Удаляем из списка (не добавляем в still_pending)
                    
                    # 3. ПРОВЕРКА ИСХОДА РЫНКА
                    outcome = poly.get_market_outcome(trade['market_id'])
                    
                    if outcome:
                        # Если ордер не исполнился к моменту закрытия рынка - это возврат
                        if not trade['is_filled']:
                             current_bankroll += trade['bet']
                             log(f"⚠️ Market closed but order not filled. Refunded {trade['bet']:.2f}$.")
                        else:
                            # Ордер был исполнен, считаем PnL
                            is_win = (outcome == trade['direction'])
                            cb.update(is_win)
                            
                            revenue = trade['shares'] * 1.0 if is_win else 0.0
                            current_bankroll += revenue
                            pnl = revenue - trade['bet']
                            
                            log(f"[SETTLE] 💰 {trade['title']} | Result: {outcome} | PnL: {pnl:+.2f}$ | Bankroll: {current_bankroll:.2f}")
                            
                            completed_markets.add(trade['market_id'])
                            
                            with open(PAPER_TRADE_FILE, 'a', newline='', encoding='utf-8') as f:
                                csv.writer(f).writerow([datetime.now(), f"RESULT: {trade['title']}", trade['direction'], "", "", "", "", outcome, f"{pnl:.2f}", f"{current_bankroll:.2f}", cb.get_status()])
                            
                            if is_win and redeemer and REAL_TRADING_ENABLED:
                                log(f"[REDEEM] 🏦 Claiming winnings...")
                                try:
                                    redeemer.redeem_all() 
                                    log("[REDEEM] ✅ Claim request sent.")
                                except Exception as e:
                                    log(f"[REDEEM ERR] {e}")
                    else:
                        still_pending.append(trade)
                
                pending_trades = still_pending

            if time.time() - last_market_search > 300: 
                cached_market = None

            time.sleep(min(sec - 5, 10))
            continue

        # --- PRE-FETCH ---
        if not cached_market:
             cached_market = poly.get_closest_btc_market()
             if cached_market and cached_market['id'] in completed_markets:
                 cached_market = None 

             if cached_market: log(f"  -> Found: {cached_market['title']}")
             last_market_search = time.time()
        
        # --- SPIN LOCK ---
        while True:
            sec = get_seconds_to_wait()
            if sec <= 0.05: break 
            if sec > 40.0: break
            time.sleep(0.01)
            
        if sec > 40.0: continue

        # --- EXECUTION ---
        t_wake = time.time()
        log("⚡ WAKE UP")

        try:
            # ЗАПУСКАЕМ С ЗАМЕРОМ ВРЕМЕНИ
            future_btc = executor.submit(measure_time, fetch_binance_klines_fast, SYMBOL, TIMEFRAME, 100)
            future_eth = executor.submit(measure_time, fetch_binance_klines_fast, ETH_SYMBOL, TIMEFRAME, 100)
            future_fund = executor.submit(measure_time, get_current_funding_binance)
            
            future_poly = None
            if not cached_market: 
                future_poly = executor.submit(measure_time, poly.get_closest_btc_market)

            # ПОЛУЧАЕМ РЕЗУЛЬТАТЫ И ВРЕМЯ
            raw_btc, t_btc = future_btc.result()
            raw_eth, t_eth = future_eth.result()
            current_funding, t_fund = future_fund.result()
            
            t_poly = 0
            if future_poly: 
                fetched, t_poly = future_poly.result()
                if fetched and fetched['id'] not in completed_markets:
                    cached_market = fetched
                else:
                    cached_market = None
            
            # ВЫВОДИМ СТАТИСТИКУ ЗАДЕРЖЕК
            log(f"⏱️ [NET] BTC: {t_btc:.2f}s | ETH: {t_eth:.2f}s | FUND: {t_fund:.2f}s | POLY: {t_poly:.2f}s")

            if not raw_btc or not raw_eth:
                log("❌ [ERR] Failed to fetch candle data. Skip.")
                continue

            df = pd.DataFrame(raw_btc, columns=['Open time', 'Open', 'High', 'Low', 'Close', 'Volume', 'Close time', 'Quote asset volume', 'Number of trades', 'Taker buy base', 'Taker buy quote', 'Ignore'])
            df_eth = pd.DataFrame(raw_eth, columns=['Open time', 'Open', 'High', 'Low', 'Close', 'Volume', 'Close time', 'QAV', 'Trades', 'TakerBase', 'TakerQuote', 'Ignore'])
            df_eth = df_eth[['Open time', 'Close', 'Volume']].rename(columns={'Close': 'eth_close', 'Volume': 'eth_vol'})
            df['Open time'] = df['Open time'].astype(np.int64)
            df_eth['Open time'] = df_eth['Open time'].astype(np.int64)
            df = df.merge(df_eth, on='Open time', how='left')
            df['fundingRate'] = current_funding
            
            pred = model.predict_single_candle(df)
            direction = pred['direction']
            raw_prob = pred['raw_proba_up'] if direction == "UP" else (1.0 - pred['raw_proba_up'])
            
            real_win_rate = get_calibrated_win_rate(raw_prob)
            our_edge_price = math.floor((real_win_rate - REQUIRED_EDGE) * 100) / 100.0
            
            log(f"[MODEL] Dir: {direction} | Prob: {raw_prob:.3f} | EdgePrice: {our_edge_price:.2f} | {cb.get_status()}")

            market = cached_market
            
            if market:
                if market['id'] in completed_markets:
                    log(f"[SKIP] Market {market['title']} is already COMPLETED this session.")
                elif any(t['market_id'] == market['id'] for t in pending_trades):
                    log(f"[SKIP] Already in trade for {market['title']}")
                
                elif our_edge_price >= 0.05:
                    target_token = market['token_up'] if direction == "UP" else market['token_down']
                    
                    book = poly.get_orderbook(target_token)
                    bids = book['bids']
                    asks = book['asks']

                    log_orderbook_snapshot(direction, target_token, bids, asks)

                    # === SMART MAKER PRICING ===
                    final_limit_price = None
                    
                    if bids and asks:
                        best_bid = bids[0][0]
                        best_ask = asks[0][0]
                        spread = best_ask - best_bid
                        
                        target_price = None
                        
                        # Case 1: Tight Spread
                        if spread <= 0.011: 
                            target_price = best_bid
                            log_msg = f"🛡️ [BOOK] Tight Spread. Joining Bid @ {target_price:.2f}"
                        # Case 2: Wide Spread
                        else:
                            target_price = best_bid + 0.01
                            log_msg = f"🚀 [BOOK] Wide Spread. Beating Bid -> {target_price:.2f}"
                        
                        if target_price <= our_edge_price:
                            final_limit_price = target_price
                            log(log_msg)
                        else:
                            final_limit_price = our_edge_price
                            log(f"🎣 [FISHING] Market ({target_price:.2f}) > Edge ({our_edge_price:.2f}). Placing @ Edge.")

                    elif not bids: 
                         final_limit_price = our_edge_price
                         log(f"⚠️ [BOOK] Empty bids. Fishing @ {final_limit_price:.2f}")
                    
                    if final_limit_price:
                        final_limit_price = max(0.02, final_limit_price)

                    # === PLACING LOGIC ===
                    if final_limit_price and not cb.can_trade():
                         pass
                    elif final_limit_price:
                        bet_usd = calculate_kelly_bet_usd(real_win_rate, final_limit_price, current_bankroll)
                        shares = max(MIN_SHARES_SIZE, int(bet_usd / final_limit_price)) if bet_usd > 0 else 0
                        
                        if shares >= MIN_SHARES_SIZE:
                            if REAL_TRADING_ENABLED:
                                log(f"[EXEC] Placing LIMIT order {direction} {shares} shares @ {final_limit_price:.2f}...")
                                resp = poly.place_limit_order(target_token, final_limit_price, shares, side=BUY)
                                if resp and resp.get('orderID'):
                                    order_id = resp.get('orderID')
                                    log(f"  -> LIMIT ORDER PLACED! ID: {order_id}")
                                    
                                    cost = shares * final_limit_price
                                    current_bankroll -= cost
                                    log(f"💰 Bankroll update: {current_bankroll + cost:.2f} -> {current_bankroll:.2f} (Reserved: {cost:.2f})")

                                    new_trade = {
                                        "market_id": market['id'], "title": market['title'],
                                        "direction": direction, "bet": cost, "shares": shares,
                                        "order_id": order_id, "order_time": time.time(),
                                        "is_filled": False # Новый флаг
                                    }
                                    pending_trades.append(new_trade)
                                else:
                                    log("[ERR] Failed to place limit order")
                            else: 
                                log(f"[PAPER] Simulated LIMIT {direction} {shares} shares @ {final_limit_price}")
                        else: 
                            log("[SKIP] Share size too small")
                else:
                    log(f"[SKIP] Edge too low ({our_edge_price:.2f})")
            else: 
                log(f"[SKIP] No Valid Market Found")

        except Exception as e:
            log(f"Error: {e}"); traceback.print_exc()
        
        log(f"⚡ Cycle: {time.time() - t_wake:.3f}s")
        time.sleep(1)

if __name__ == "__main__":
    run_bot()
