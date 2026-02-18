import requests
from datetime import datetime, timezone

def get_market_history_fixed(slug: str):
    # 1. Получаем данные рынка через Gamma
    gamma_url = f"https://gamma-api.polymarket.com/markets?slug={slug}"
    market_data = requests.get(gamma_url).json()
    if not market_data:
        print("Рынок не найден")
        return
    
    market = market_data[0]
    
    # 2. Определяем время окончания рынка из его данных
    # Поле endDateIso или endDate хранит время завершения
    end_date_str = market.get("endDate") 
    # Парсим ISO время (например, '2026-02-03T08:30:00Z') в Unix timestamp
    end_dt = datetime.fromisoformat(end_date_str.replace('Z', '+00:00'))
    end_ts = int(end_dt.timestamp())
    
    # Берем окно: 30 минут ДО завершения рынка
    start_ts = end_ts - (30 * 60)

    # 3. Достаем ID токена
    clob_ids = eval(market["clobTokenIds"])
    outcomes = eval(market["outcomes"])
    token_map = dict(zip(outcomes, clob_ids))
    up_token_id = token_map["Up"]

    # 4. Запрос к CLOB API
    clob_url = "https://clob.polymarket.com/prices-history"
    params = {
        "market": up_token_id,
        "startTs": start_ts,
        "endTs": end_ts,
        "fidelity": 1
    }

    r = requests.get(clob_url, params=params)
    data = r.json()
    history = data.get("history", [])

    print(f"--- История для: {market['question']} ---")
    print(f"Период (UTC): {datetime.fromtimestamp(start_ts, tz=timezone.utc)} - {datetime.fromtimestamp(end_ts, tz=timezone.utc)}")
    
    if not history:
        print("Данные не найдены. Возможно, в этот период не было сделок.")
        return

    # Выводим точки
    for point in history:
        ts = datetime.fromtimestamp(point["t"])
        print(f"{ts.strftime('%H:%M:%S')} | Цена: {point['p']}")

if __name__ == "__main__":
    # Твой текущий slug (3:15AM-3:30AM ET)
    slug = "btc-updown-15m-1770106500"
    get_market_history_fixed(slug)
